"""Video script generation with Claude.

One streamed Messages API call picks a fresh topic *and* writes the whole script as
JSON constrained by a hand-written JSON schema (structured outputs). The parsed
result is then validated and repaired in Python so it always satisfies YouTube's
hard limits and the format's scene/length constraints before it reaches TTS.

Error model (all subclasses of :class:`ScriptError`):

* :class:`MissingApiKeyError` - ``ANTHROPIC_API_KEY`` is not set and the SDK finds no other
  credentials (such as an ``ant auth login`` profile).
* :class:`ScriptRefused` - Claude (and the server-side fallback model) declined. When the
  fallback could not run because the fallback model was rate limited or overloaded
  (``stop_details.recommended_model`` is set), the request is first retried once directly
  on that model.
* :class:`ScriptTruncated` - output hit ``max_tokens`` / the context window.
* :class:`LLMRequestError` - API or network failure that survived the retries.
* :class:`ScriptValidationError` - no usable script after the allowed attempts.
"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from collections.abc import Callable, Iterable, Sequence
from typing import Any

import anthropic
from anthropic.types.beta import BetaMessage
from pydantic import ValidationError

from .config import Config, FormatCfg
from .models import Format, Scene, VideoScript

log = logging.getLogger(__name__)

# --- API settings -----------------------------------------------------------------
FALLBACK_BETA = "server-side-fallback-2026-07-01"
SDK_MAX_RETRIES = 3  # SDK-level retries (with backoff) for failures before the stream opens
REQUEST_TIMEOUT = anthropic.Timeout(600.0, connect=10.0)
NETWORK_ATTEMPTS = 3  # our own attempts for transient failures, incl. a stream dropped midway
BACKOFF_BASE_SECONDS = 5.0
BACKOFF_MAX_SECONDS = 60.0
# Pause before retrying a refusal on stop_details.recommended_model (the server-side
# fallback could not run because that model was rate limited or overloaded).
REFUSAL_RETRY_DELAY_SECONDS = 10.0

# --- script constraints -------------------------------------------------------------
MAX_ATTEMPTS = 3  # total generation attempts when the output fails validation
YOUTUBE_TITLE_MAX = 100  # YouTube hard limit
SHORTS_HASHTAG = "#Shorts"
DESCRIPTION_MAX = 4500  # YouTube hard limit is 5000 bytes; leave room for appended hashtags/credits
TAGS_MAX_TOTAL = 450  # YouTube hard limit is 500 (quotes around multi-word tags and commas count)
TAG_MAX_CHARS = 30  # very long tags are useless for search and risky with YouTube's tag validation
MAX_SEARCH_TERMS = 4
SEARCH_TERM_MAX_CHARS = 60
THUMBNAIL_MAX_WORDS = 5
SHORT_WORDS_PER_SECOND = 2.4  # conservative TTS speaking rate used to cap Shorts narration
SPOKEN_WORDS_PER_MINUTE = 150  # only used to describe the target length to the model
MAX_AVOID_ITEMS = 150
AVOID_ITEM_MAX_CHARS = 200

_STOP_OK = frozenset({"end_turn", "stop_sequence"})
_TRANSIENT_ERROR_TYPES = frozenset({"overloaded_error", "api_error", "rate_limit_error", "timeout_error"})
_SHORTS_RE = re.compile(r"(?<!\w)#shorts(?!\w)", re.IGNORECASE)
_TRAILING_JUNK = " \t\n,;:-–—|/&([{"
_TERM_STRIP = " \t\n.,;:!?\"'`()[]{}"


# --- errors ---------------------------------------------------------------------------
class ScriptError(RuntimeError):
    """Base class for every failure of :class:`ScriptWriter`."""


class MissingApiKeyError(ScriptError):
    """No Anthropic credentials: ``ANTHROPIC_API_KEY`` is unset and the SDK found none either."""


class ScriptRefused(ScriptError):
    """Claude declined the request (``stop_reason == "refusal"``)."""

    def __init__(self, message: str, *, category: str | None = None, explanation: str | None = None) -> None:
        super().__init__(message)
        self.category = category
        self.explanation = explanation


class ScriptTruncated(ScriptError):
    """The response was cut off (``max_tokens`` or context window) before the JSON was complete."""


class LLMRequestError(ScriptError):
    """The Claude API request failed (authentication, bad request, network, overload...)."""


class ScriptValidationError(ScriptError):
    """Claude did not produce a usable script within the allowed attempts."""


class _ScriptProblem(Exception):
    """A defect in one generated script that a fresh attempt may fix."""

    def __init__(self, kind: str, message: str, note: str, *, max_retries: int = MAX_ATTEMPTS - 1) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.note = note  # added to the next attempt's prompt
        self.max_retries = max_retries


# --- structured-output schema ----------------------------------------------------------
# Hand-written to match models.VideoScript / models.Scene exactly. Only keywords that
# structured outputs support reliably (type, properties, required, items,
# additionalProperties, description); length/count limits are enforced in Python.
SCENE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "narration": {
            "type": "string",
            "description": "Exact words the narrator speaks in this scene: 1-3 sentences of plain spoken prose.",
        },
        "search_terms": {
            "type": "array",
            "items": {"type": "string"},
            "description": "2-4 short, concrete English stock-footage search queries (e.g. 'ocean waves aerial').",
        },
    },
    "required": ["narration", "search_terms"],
    "additionalProperties": False,
}

SCRIPT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "topic": {"type": "string", "description": "Short internal topic label, used to avoid repeats."},
        "title": {"type": "string", "description": "YouTube title, max 90 characters, truthful, no '<' or '>'."},
        "description": {
            "type": "string",
            "description": "YouTube description, 2-4 short paragraphs, no links, no hashtags, no '<' or '>'.",
        },
        "tags": {
            "type": "array",
            "items": {"type": "string"},
            "description": "8-15 lowercase YouTube tags without '#'.",
        },
        "thumbnail_text": {"type": "string", "description": "2-5 punchy words for the thumbnail."},
        "scenes": {"type": "array", "items": SCENE_SCHEMA, "description": "The narration split into scenes."},
    },
    "required": ["topic", "title", "description", "tags", "thumbnail_text", "scenes"],
    "additionalProperties": False,
}


# --- text helpers ------------------------------------------------------------------------
def count_words(text: str) -> int:
    """Number of whitespace-separated words in ``text``."""
    return len(text.split())


def max_short_words(fcfg: FormatCfg) -> int | None:
    """Hard cap on total narration words for a format with ``max_seconds`` (Shorts)."""
    if fcfg.max_seconds is None:
        return None
    return int(fcfg.max_seconds * SHORT_WORDS_PER_SECOND + 1e-9)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _no_angle_brackets(text: str) -> str:
    # YouTube rejects '<' and '>' in titles and descriptions.
    return text.replace("<", "‹").replace(">", "›")


def _truncate_on_word(text: str, limit: int) -> str:
    """Shorten ``text`` to at most ``limit`` characters, cutting at a word boundary."""
    if len(text) <= limit:
        return text
    window = text[: limit + 1]  # one extra char tells us whether the cut falls between words
    cut = max(window.rfind(" "), window.rfind("\n"))
    shortened = text[:cut] if cut >= limit // 2 else text[:limit]
    shortened = shortened.rstrip(_TRAILING_JUNK)
    return shortened or text[:limit].rstrip()


def _fit_title(title: str, fmt: Format) -> str:
    """Clean a title and make it fit YouTube's limit; Shorts get ``#Shorts`` appended if absent.

    Returns ``""`` if nothing usable is left.
    """
    cleaned = _one_line(_no_angle_brackets(title))
    core = _one_line(_SHORTS_RE.sub(" ", cleaned))
    if not core:
        return ""
    if fmt == "short":
        if _SHORTS_RE.search(cleaned) and len(cleaned) <= YOUTUBE_TITLE_MAX:
            return cleaned
        room = YOUTUBE_TITLE_MAX - len(SHORTS_HASHTAG) - 1
        return f"{_truncate_on_word(core, room)} {SHORTS_HASHTAG}"
    # A long video must not carry #Shorts.
    return _truncate_on_word(core, YOUTUBE_TITLE_MAX)


def _clean_tags(tags: Iterable[str]) -> list[str]:
    """Dedupe, strip '#', lowercase and keep the total within :data:`TAGS_MAX_TOTAL`.

    The budget counts characters the way YouTube does: multi-word tags are
    wrapped in quotes and tags are comma-separated.
    """
    out: list[str] = []
    seen: set[str] = set()
    total = 0
    for raw in tags:
        tag = raw.replace("#", " ")
        for ch in ',<>"':
            tag = tag.replace(ch, " ")
        tag = _one_line(tag).lower()
        if not tag or len(tag) > TAG_MAX_CHARS or tag in seen:
            continue
        cost = len(tag) + (2 if " " in tag else 0) + (1 if out else 0)
        if total + cost > TAGS_MAX_TOTAL:
            continue
        seen.add(tag)
        out.append(tag)
        total += cost
    return out


def _clean_description(text: str, fallback: str) -> str:
    text = _no_angle_brackets(text.replace("\r\n", "\n").replace("\r", "\n"))
    text = "\n".join(_one_line(line) for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        text = fallback
    return _truncate_on_word(text, DESCRIPTION_MAX)


def _clean_narration(text: str) -> str:
    # Strip markdown emphasis/code markers that TTS would read out or choke on.
    return _one_line(text.replace("*", " ").replace("`", " "))


def _clean_terms(terms: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in terms:
        term = _one_line(raw.replace("#", " ")).strip(_TERM_STRIP).lower()
        if not term or len(term) > SEARCH_TERM_MAX_CHARS or term in seen:
            continue
        seen.add(term)
        out.append(term)
        if len(out) == MAX_SEARCH_TERMS:
            break
    return out


def _interleave_terms(a: Sequence[str], b: Sequence[str]) -> list[str]:
    mixed: list[str] = []
    for i in range(max(len(a), len(b))):
        if i < len(a):
            mixed.append(a[i])
        if i < len(b):
            mixed.append(b[i])
    return _clean_terms(mixed)


def _merge_scenes(scenes: list[Scene], max_scenes: int) -> list[Scene]:
    """Merge adjacent scenes until at most ``max_scenes`` remain.

    Always merges the adjacent pair with the fewest combined words, which keeps
    scene lengths balanced.
    """
    merged = list(scenes)
    while len(merged) > max(1, max_scenes):
        i = min(
            range(len(merged) - 1),
            key=lambda k: count_words(merged[k].narration) + count_words(merged[k + 1].narration),
        )
        a, b = merged[i], merged[i + 1]
        merged[i : i + 2] = [
            Scene(
                narration=f"{a.narration} {b.narration}",
                search_terms=_interleave_terms(a.search_terms, b.search_terms),
            )
        ]
    return merged


def _clean_avoid(avoid: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in avoid:
        if not isinstance(item, str):
            continue
        text = _one_line(item)[:AVOID_ITEM_MAX_CHARS]
        key = text.casefold()
        if not text or key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) == MAX_AVOID_ITEMS:
            break
    return out


# --- response parsing ----------------------------------------------------------------------
def _strip_code_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _json_candidates(message: BetaMessage) -> list[str]:
    """Texts that may hold the JSON answer, most likely first.

    Normally there is exactly one text block. After a mid-stream server-side
    fallback, ``content`` holds the declined model's partial text, a ``fallback``
    block and the fallback model's text, which may either restart the answer or
    continue the partial one - so both readings are tried.
    """
    blocks = list(message.content)
    texts = [b.text for b in blocks if b.type == "text"]
    fallback_positions = [i for i, b in enumerate(blocks) if b.type == "fallback"]
    candidates: list[str] = []
    if fallback_positions:
        after = [b.text for b in blocks[fallback_positions[-1] + 1 :] if b.type == "text"]
        if after:
            candidates += [after[0], "".join(after)]
    if texts:
        candidates += [texts[0], "".join(texts)]
    unique: list[str] = []
    for c in candidates:
        if c not in unique:
            unique.append(c)
    return unique


class ScriptWriter:
    """Writes a :class:`VideoScript` for one video with Claude.

    ``client`` and ``sleep`` can be injected (tests, custom transports); by default
    a client is built from ``cfg.secrets.anthropic_api_key`` or, if that is unset, from
    the credentials the Anthropic SDK resolves itself (e.g. ``ant auth login``).
    """

    def __init__(
        self,
        cfg: Config,
        *,
        client: anthropic.Anthropic | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self._sleep = sleep
        if client is None:
            client = _build_client(cfg.secrets.anthropic_api_key)
        self._client = client

    # ------------------------------------------------------------------ public API
    def write(self, fmt: Format, avoid: Sequence[str] = (), *, notes: Sequence[str] = ()) -> VideoScript:
        """Pick a fresh topic (not in ``avoid``) and write a complete, validated script.

        ``notes`` are extra instructions about a previously rejected attempt (for example
        "the narration ran too long when spoken; use at most 100 words"); they are listed
        in the user prompt from the first request on.

        Raises a :class:`ScriptError` subclass on failure.
        """
        if fmt not in ("long", "short"):
            raise ValueError(f"unknown format: {fmt!r} (expected 'long' or 'short')")
        fcfg = self.cfg.fmt(fmt)
        system = self._system_prompt(fmt, fcfg)
        avoid_list = _clean_avoid(avoid)
        notes_list: list[str] = []
        for note in notes:
            text = _one_line(note) if isinstance(note, str) else ""
            if text and text not in notes_list:
                notes_list.append(text)
        retries: dict[str, int] = {}

        for attempt in range(1, MAX_ATTEMPTS + 1):
            user = self._user_prompt(fmt, avoid_list, notes_list)
            log.info("Requesting %s script from %s (attempt %d/%d).", fmt, self.cfg.llm.model, attempt, MAX_ATTEMPTS)
            message = self._request(system, user)
            try:
                script = self._repair(self._parse(message), fmt, fcfg)
            except _ScriptProblem as problem:
                used = retries.get(problem.kind, 0)
                log.warning("Attempt %d produced an unusable %s script: %s", attempt, fmt, problem.message)
                if attempt >= MAX_ATTEMPTS or used >= problem.max_retries:
                    raise ScriptValidationError(
                        f"Claude did not produce a usable {fmt} script after {attempt} attempt(s): {problem.message}"
                    ) from problem
                retries[problem.kind] = used + 1
                if problem.note not in notes_list:
                    notes_list.append(problem.note)
                continue
            log.info(
                "Script ready: topic=%r, title=%r, %d scenes, %d words.",
                script.topic,
                script.title,
                len(script.scenes),
                sum(count_words(s.narration) for s in script.scenes),
            )
            return script
        raise AssertionError("unreachable: the attempt loop always returns or raises")

    # ------------------------------------------------------------------ prompts
    def _system_prompt(self, fmt: Format, fcfg: FormatCfg) -> str:
        ch = self.cfg.channel
        avg_scenes = max(1.0, (fcfg.min_scenes + fcfg.max_scenes) / 2)
        words_per_scene = max(1, round(fcfg.target_words / avg_scenes))

        if fmt == "long":
            minutes = max(1, round(fcfg.target_words / SPOKEN_WORDS_PER_MINUTE))
            format_rules = f"""\
FORMAT: long-form YouTube video (16:9).
- Total narration: about {fcfg.target_words} words (roughly {minutes} minutes spoken), split into \
{fcfg.min_scenes}-{fcfg.max_scenes} scenes (about {words_per_scene} words per scene on average).
- Hook: the first 15 seconds (the first two or three sentences) must grab attention with a surprising, \
true claim or a sharp question. Start directly with the hook: no greeting, no channel introduction, \
and never say "in this video" or "welcome back".
- Keep viewers watching with open loops: raise intriguing questions early and pay them off later. \
Build toward a satisfying payoff near the end, then close with one brief, natural final line."""
        else:
            limit = max_short_words(fcfg)
            seconds = f"{fcfg.max_seconds:.0f}" if fcfg.max_seconds is not None else "60"
            hard_cap = f" and NEVER more than {limit} words" if limit is not None else ""
            format_rules = f"""\
FORMAT: YouTube Short (vertical, must stay under {seconds} seconds when spoken).
- Total narration: about {fcfg.target_words} words{hard_cap}, split into \
{fcfg.min_scenes}-{fcfg.max_scenes} scenes (about {words_per_scene} words per scene on average).
- The very first sentence is the hook: a surprising, specific, true statement or question. \
No greeting, no introduction, never "in this video".
- One idea, told fast; every sentence must earn its place.
- Loopable ending: the last sentence should lead naturally back into the first sentence so the \
video can loop seamlessly.
- Do not put #Shorts in the title; it is added automatically."""

        return f"""\
You are the head writer of a faceless YouTube channel. Every video is narrated by a text-to-speech \
voice over stock footage; there is no on-screen presenter.

CHANNEL
- Niche: {ch.niche}
- Audience: {ch.audience}
- Narration style: {ch.style}
- Language: write the narration, title, description, tags and thumbnail text in the language with \
code "{ch.language}". Search terms are always in English.

YOUR TASK
Choose ONE specific, fresh topic within the niche that suits this format, then write the complete \
video. Prefer topics with a genuinely surprising angle and strong visual potential for stock footage. \
The topic must not repeat, or closely resemble, any recently covered topic the user lists.

{format_rules}

ACCURACY (critical)
- Use only well-established, verifiable facts. Never invent statistics, dates, quotes, names, studies \
or anecdotes.
- When something is uncertain, disputed or only estimated, say so plainly ("scientists think", \
"estimates range from", "historians still debate").
- No clickbait lies: the narration must honestly deliver what the title and thumbnail promise.
- No medical, legal or financial advice; nothing hateful, graphic or sexual.

NARRATION (read aloud by text-to-speech)
- Each scene's narration is 1-3 sentences of plain spoken prose.
- No markdown, emojis, hashtags, URLs, stage directions, speaker labels or scene numbers.
- Write the way people speak: short sentences, concrete images, active voice. Spell out symbols and \
unusual abbreviations so they are read correctly.

SEARCH TERMS (used to find stock footage on sites like Pexels)
- 2-4 per scene, in English, each 1-3 words.
- Concrete, filmable visual nouns that generic stock footage libraries really have, e.g. \
"ocean waves aerial", "desert sand dunes", "old library books", "microscope laboratory", \
"night sky stars".
- Never people's names, celebrities, brands, logos, specific artworks, text, words, numbers, \
labelled maps, charts, or abstract ideas such as "history", "mystery" or "fact".
- Match what the scene's narration is about; when the subject itself cannot be filmed, choose an \
evocative related scene.

METADATA
- topic: a short internal label (3-8 words) naming the specific subject.
- title: at most 90 characters; curiosity-driven but truthful; no emojis; never "<" or ">".
- description: 2-4 short paragraphs summarising what the viewer will learn; no links, no hashtags, \
never "<" or ">".
- tags: 8-15 lowercase tags without "#", each under 30 characters, mixing broad and specific terms.
- thumbnail_text: 2-5 punchy words that complement, not repeat, the title.

Return only the JSON object described by the output schema."""

    def _user_prompt(self, fmt: Format, avoid: Sequence[str], notes: Sequence[str]) -> str:
        kind = "long-form video" if fmt == "long" else "YouTube Short"
        parts = [f"Write the next {kind} for the channel."]
        if avoid:
            listed = "\n".join(f"- {item}" for item in avoid)
            parts.append(
                "Recently covered topics and titles. Do not repeat any of them or pick a near-duplicate "
                f"angle:\n{listed}"
            )
        else:
            parts.append("No videos have been published yet, so any topic in the niche is available.")
        if notes:
            listed = "\n".join(f"- {n}" for n in notes)
            parts.append(f"Important: a previous attempt was rejected. Avoid these problems:\n{listed}")
        return "\n\n".join(parts)

    # ------------------------------------------------------------------ API call
    def _request(self, system: str, user: str) -> BetaMessage:
        """Stream one request (with server-side fallback) and return the final message.

        Transient failures are retried (:meth:`_send`). A refusal that names a
        ``stop_details.recommended_model`` is temporary: the fallback model was rate limited
        or overloaded, so the server could not run the fallback. After a pause the same
        request is sent once directly to that model (without ``fallbacks``). If that retry
        fails with an API error, the original refusal is returned (and reported by
        :meth:`_parse`).
        """
        llm = self.cfg.llm
        params: dict[str, Any] = {
            "model": llm.model,
            "max_tokens": llm.max_tokens,
            "betas": [FALLBACK_BETA],
            "fallbacks": "default",
            "thinking": {"type": "adaptive"},
            "output_config": {
                "effort": llm.effort,
                "format": {"type": "json_schema", "schema": SCRIPT_SCHEMA},
            },
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        message = self._send(params)
        recommended = _recommended_model(message)
        if recommended is None:
            return message

        delay = REFUSAL_RETRY_DELAY_SECONDS * random.uniform(0.8, 1.2)
        log.warning(
            "%s declined the request and the server-side fallback model %s was unavailable (rate limited "
            "or overloaded); retrying directly on %s in %.0fs.",
            message.model,
            recommended,
            recommended,
            delay,
        )
        self._sleep(delay)
        direct = {key: value for key, value in params.items() if key not in ("betas", "fallbacks")}
        direct["model"] = recommended
        try:
            return self._send(direct)
        except LLMRequestError as exc:
            log.error("The direct retry on %s failed: %s", recommended, exc)
            return message

    def _send(self, params: dict[str, Any]) -> BetaMessage:
        """Stream one request and return the final message, retrying transient failures."""
        for attempt in range(1, NETWORK_ATTEMPTS + 1):
            try:
                with self._client.beta.messages.stream(**params) as stream:
                    message = stream.get_final_message()
            except anthropic.APIError as exc:
                if _is_transient(exc) and attempt < NETWORK_ATTEMPTS:
                    delay = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * 3 ** (attempt - 1))
                    delay *= random.uniform(0.8, 1.2)
                    log.warning(
                        "Claude request failed (%s); retrying in %.0fs (attempt %d/%d).",
                        _describe_error(exc),
                        delay,
                        attempt,
                        NETWORK_ATTEMPTS,
                    )
                    self._sleep(delay)
                    continue
                raise LLMRequestError(self._error_message(exc, str(params["model"]))) from exc
            except anthropic.AnthropicError as exc:  # e.g. credential problems raised by the SDK
                raise LLMRequestError(f"Claude request failed: {exc}") from exc
            _log_usage(message)
            return message
        raise AssertionError("unreachable: the retry loop always returns or raises")

    def _error_message(self, exc: anthropic.APIError, model: str) -> str:
        detail = _describe_error(exc)
        if isinstance(exc, anthropic.AuthenticationError):
            return f"Claude rejected the API key ({detail}). Check the ANTHROPIC_API_KEY secret."
        if isinstance(exc, anthropic.PermissionDeniedError):
            return f"The API key is not allowed to use model {model!r} or this feature ({detail})."
        if isinstance(exc, anthropic.NotFoundError):
            return f"Model {model!r} was not found ({detail}). Check llm.model in config.yaml."
        if isinstance(exc, anthropic.BadRequestError):
            return f"Claude rejected the request as invalid ({detail})."
        if isinstance(exc, anthropic.APIConnectionError):
            return f"Could not reach the Claude API after {NETWORK_ATTEMPTS} attempts ({detail})."
        if _is_transient(exc):
            return f"Claude API kept failing after {NETWORK_ATTEMPTS} attempts ({detail})."
        return f"Claude request failed ({detail})."

    # ------------------------------------------------------------------ parsing
    def _parse(self, message: BetaMessage) -> VideoScript:
        stop = message.stop_reason
        if stop == "refusal":
            details = message.stop_details
            category = details.category if details is not None else None
            explanation = details.explanation if details is not None else None
            text = f"Claude ({message.model}) declined to write the script (category: {category or 'unspecified'})"
            if explanation:
                text += f": {explanation}"
            if details is not None and details.recommended_model:
                # _request already retried on that model; the retry failed with an API error.
                text += (
                    f". The server-side fallback model {details.recommended_model} was unavailable (rate "
                    "limited or overloaded) and a direct retry on it failed too; run again later"
                )
            else:
                text += ". Server-side fallback was requested, but no fallback model produced an answer"
            raise ScriptRefused(text + ".", category=category, explanation=explanation)
        if stop == "max_tokens":
            raise ScriptTruncated(
                f"Claude hit max_tokens={self.cfg.llm.max_tokens} before finishing the script "
                f"(output_tokens={message.usage.output_tokens}). Increase llm.max_tokens or lower "
                "llm.effort in config.yaml."
            )
        if stop == "model_context_window_exceeded":
            raise ScriptTruncated("The request exceeded the model's context window before the script was finished.")
        if stop not in _STOP_OK:
            raise _ScriptProblem(
                "stop_reason",
                f"unexpected stop_reason {stop!r}",
                "Answer in a single response containing only the JSON object.",
            )

        candidates = _json_candidates(message)
        if not candidates:
            raise _ScriptProblem(
                "invalid_json",
                "the response contained no text block",
                "Return the JSON object as your answer.",
            )
        data: Any = None
        error = "no candidate text"
        for text in candidates:
            try:
                data = json.loads(_strip_code_fence(text))
                break
            except json.JSONDecodeError as exc:
                error = str(exc)
        else:
            raise _ScriptProblem(
                "invalid_json",
                f"the response is not valid JSON ({error})",
                "Return exactly one complete, valid JSON object that matches the output schema.",
            )
        if not isinstance(data, dict):
            raise _ScriptProblem(
                "invalid_json",
                f"expected a JSON object, got {type(data).__name__}",
                "Return exactly one JSON object (not a list or string) that matches the output schema.",
            )
        try:
            return VideoScript.model_validate(data)
        except ValidationError as exc:
            summary = "; ".join(
                f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}" for err in exc.errors()[:5]
            )
            raise _ScriptProblem(
                "schema",
                f"the JSON does not match the script schema ({summary})",
                f"The JSON must match the output schema exactly (problems last time: {summary}).",
            ) from exc

    # ------------------------------------------------------------------ repair
    def _repair(self, script: VideoScript, fmt: Format, fcfg: FormatCfg) -> VideoScript:
        """Enforce YouTube limits and the format's constraints; raise _ScriptProblem if unfixable."""
        title = _fit_title(script.title, fmt)
        if not title:
            raise _ScriptProblem("title", "the title is empty", "The title must not be empty.")

        topic = _one_line(script.topic) or _one_line(_SHORTS_RE.sub(" ", title))
        topic = _truncate_on_word(topic, AVOID_ITEM_MAX_CHARS)

        description = _clean_description(script.description, fallback=_one_line(_SHORTS_RE.sub(" ", title)))
        tags = _clean_tags(script.tags)
        if not tags:
            log.warning("No usable tags in the generated script; uploading without tags.")

        thumb_words = _one_line(_no_angle_brackets(script.thumbnail_text)).split()
        if not thumb_words:
            thumb_words = _one_line(_SHORTS_RE.sub(" ", title)).split()
        if len(thumb_words) > THUMBNAIL_MAX_WORDS:
            log.info("Thumbnail text has %d words; keeping the first %d.", len(thumb_words), THUMBNAIL_MAX_WORDS)
            thumb_words = thumb_words[:THUMBNAIL_MAX_WORDS]
        thumbnail_text = " ".join(thumb_words).rstrip(_TRAILING_JUNK) or " ".join(thumb_words)

        scenes = self._repair_scenes(script.scenes, fcfg)

        total_words = sum(count_words(s.narration) for s in scenes)
        limit = max_short_words(fcfg) if fmt == "short" else None
        if limit is not None and total_words > limit:
            raise _ScriptProblem(
                "too_long",
                f"the narration has {total_words} words; a {fmt} allows at most {limit}",
                f"The previous script was {total_words} words, too long for the time limit. Keep the total "
                f"narration near {fcfg.target_words} words and never above {limit} words.",
                max_retries=1,
            )
        if fmt == "long" and not 0.6 * fcfg.target_words <= total_words <= 1.6 * fcfg.target_words:
            log.warning(
                "Long script has %d narration words (target %d); continuing.", total_words, fcfg.target_words
            )

        return VideoScript(
            topic=topic,
            title=title,
            description=description,
            tags=tags,
            thumbnail_text=thumbnail_text,
            scenes=scenes,
        )

    def _repair_scenes(self, raw_scenes: Sequence[Scene], fcfg: FormatCfg) -> list[Scene]:
        cleaned: list[tuple[str, list[str]]] = []
        for scene in raw_scenes:
            narration = _clean_narration(scene.narration)
            if narration:
                cleaned.append((narration, _clean_terms(scene.search_terms)))

        if cleaned and not any(terms for _, terms in cleaned):
            raise _ScriptProblem(
                "search_terms",
                "no scene has usable search_terms",
                "Every scene needs 2-4 concrete English stock-footage search terms.",
            )
        scenes: list[Scene] = []
        for i, (narration, terms) in enumerate(cleaned):
            if not terms:
                # Borrow from the nearest scene that has terms (previous first, then next).
                order = list(range(i - 1, -1, -1)) + list(range(i + 1, len(cleaned)))
                terms = next(list(cleaned[j][1]) for j in order if cleaned[j][1])
                log.info("Scene %d had no usable search terms; borrowed %s.", i + 1, terms)
            scenes.append(Scene(narration=narration, search_terms=terms))

        if len(scenes) > fcfg.max_scenes:
            log.info("Merging %d scenes down to the maximum of %d.", len(scenes), fcfg.max_scenes)
            scenes = _merge_scenes(scenes, fcfg.max_scenes)
        if len(scenes) < fcfg.min_scenes:
            raise _ScriptProblem(
                "too_few_scenes",
                f"the script has {len(scenes)} non-empty scenes; at least {fcfg.min_scenes} are required",
                f"Split the narration into {fcfg.min_scenes}-{fcfg.max_scenes} scenes of 1-3 sentences each "
                f"(the previous attempt had only {len(scenes)}).",
                max_retries=1,
            )
        return scenes


# --- module helpers ------------------------------------------------------------------------
_NO_CREDENTIALS_HELP = (
    "No Anthropic credentials found. Set ANTHROPIC_API_KEY (create a key at "
    "https://console.anthropic.com; on GitHub Actions add it as a repository secret), or, "
    "for local runs only, sign in once with `ant auth login`."
)


def _sdk_has_credentials(client: anthropic.Anthropic) -> bool:
    return client.api_key is not None or client.auth_token is not None or client.credentials is not None


def _build_client(api_key: str | None) -> anthropic.Anthropic:
    """Client for ``api_key``; without one, whatever credentials the SDK resolves itself.

    Without a key the SDK looks for ``ANTHROPIC_AUTH_TOKEN``, an ``ant auth login``
    profile and workload identity federation (handy for local runs). No request is made.

    Raises:
        MissingApiKeyError: no key was given and the SDK found no credentials either.
    """
    if api_key:
        return anthropic.Anthropic(api_key=api_key, max_retries=SDK_MAX_RETRIES, timeout=REQUEST_TIMEOUT)
    try:
        client = anthropic.Anthropic(max_retries=SDK_MAX_RETRIES, timeout=REQUEST_TIMEOUT)
    except Exception as exc:  # e.g. ANTHROPIC_PROFILE names a profile that does not exist
        raise MissingApiKeyError(f"{_NO_CREDENTIALS_HELP} (The Anthropic SDK reported: {exc})") from exc
    if not _sdk_has_credentials(client):
        client.close()
        raise MissingApiKeyError(_NO_CREDENTIALS_HELP)
    log.info("ANTHROPIC_API_KEY is not set; using the credentials found by the Anthropic SDK (e.g. `ant auth login`).")
    return client


def describe_credentials(cfg: Config) -> str | None:
    """Where :class:`ScriptWriter` would take its Claude credentials from, or ``None``.

    Makes no network request, so it cannot tell whether the credentials are still valid.
    """
    if cfg.secrets.anthropic_api_key:
        return "ANTHROPIC_API_KEY"
    try:
        client = _build_client(None)
    except MissingApiKeyError:
        return None
    try:
        if client.api_key is not None:
            return "ANTHROPIC_API_KEY (read by the Anthropic SDK)"
        if client.auth_token is not None:
            return "ANTHROPIC_AUTH_TOKEN"
        return "Anthropic SDK profile (`ant auth login`) or workload identity federation"
    finally:
        client.close()


def _recommended_model(message: BetaMessage) -> str | None:
    """``stop_details.recommended_model`` of a refusal, or ``None``.

    The API sets it only when the server-side fallback could not be attempted because
    the fallback model was rate limited or overloaded, so a direct retry may succeed.
    """
    if message.stop_reason != "refusal" or message.stop_details is None:
        return None
    model = message.stop_details.recommended_model
    if not isinstance(model, str) or not model.strip():
        return None
    return model.strip()


def _is_transient(exc: anthropic.APIError) -> bool:
    """Whether a failed request is worth retrying (network, timeout, overload, rate limit, 5xx)."""
    if isinstance(exc, anthropic.APIConnectionError):  # includes APITimeoutError
        return True
    if isinstance(exc, anthropic.APIStatusError):
        if exc.status_code in (408, 409, 429) or exc.status_code >= 500:
            return True
        # An error event in the middle of a stream arrives with the HTTP 200 of the stream itself.
        return getattr(exc, "type", None) in _TRANSIENT_ERROR_TYPES
    return False


def _describe_error(exc: anthropic.APIError) -> str:
    parts = [type(exc).__name__]
    status = getattr(exc, "status_code", None)
    if status is not None:
        parts.append(f"HTTP {status}")
    request_id = getattr(exc, "request_id", None)
    if request_id:
        parts.append(f"request_id={request_id}")
    message = getattr(exc, "message", None) or str(exc)
    return f"{', '.join(parts)}: {message}"


def _log_usage(message: BetaMessage) -> None:
    usage = message.usage
    iterations = usage.iterations or []
    if any(getattr(entry, "type", None) == "fallback_message" for entry in iterations) or any(
        b.type == "fallback" for b in message.content
    ):
        log.warning("Claude declined part of the request; the server-side fallback model %s answered.", message.model)
    log.info(
        "Claude response: model=%s stop_reason=%s input_tokens=%s output_tokens=%s",
        message.model,
        message.stop_reason,
        usage.input_tokens,
        usage.output_tokens,
    )
