"""Google Gemini API (free tier): the default script writer.

One ``generateContent`` call per script, over plain HTTPS with ``requests``:

``POST https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent``

The API key travels only in the ``x-goog-api-key`` header (never in the URL, so it
cannot end up in a log line), and it is scrubbed from every message this module logs
or raises. The body carries ``systemInstruction``, ``contents`` and a
``generationConfig`` with ``responseMimeType: application/json``, the script schema
as ``responseJsonSchema`` (reduced to the JSON Schema keywords Gemini supports, see
:func:`to_gemini_schema`), ``maxOutputTokens`` and ``thinkingConfig.thinkingLevel``.
No sampling parameters are sent (Gemini 3.6+ ignores them).

The configured models (``llm.gemini.models``) are tried in order; each has its own free
daily quota. Per model:

* HTTP 429 ``RESOURCE_EXHAUSTED``: a daily quota (``quotaId`` containing ``PerDay``)
  means the model is used up for today, ``limit: 0`` that it has no free quota for this
  key at all -> the next model (and the model is skipped for the rest of the run). A
  per-minute quota -> wait ``RetryInfo.retryDelay`` (capped) and ask the same model
  again, a bounded number of times.
* 408/500/502/503/504 and network errors -> exponential backoff, then the next model.
* 404 -> the next model (the id may have been retired).
* 400 ``API_KEY_INVALID``, 401, 403 -> stop at once (:class:`GeminiAuthError`).
* 400 ``FAILED_PRECONDITION`` (e.g. "User location is not supported") -> stop at once
  (:class:`GeminiLocationError`).
* Other 400 ``INVALID_ARGUMENT`` -> the next model, with Google's message.
* ``finishReason`` other than ``STOP``: ``MAX_TOKENS`` -> the next model; a safety block
  (``SAFETY``, ``RECITATION``, ``promptFeedback.blockReason``...) -> one more try with a
  note, then the next model.

A slow server error (one that took more than :data:`SLOW_FAILURE_SECONDS`) is not
retried on the same model. One request for a script, with every model and every retry,
gets at most :data:`GENERATE_DEADLINE_SECONDS`: each request's read timeout is cut to the
time that is left, and no new request or wait starts after that.

When no model can answer, one :class:`GeminiModelsFailed` lists the reason per model
(:class:`GeminiQuotaExhausted` when the daily free quotas are used up,
:class:`GeminiNoFreeQuota` when Google gives this key no free quota at all).

``GEMINI_API_KEY`` is cleaned of whitespace and invisible characters first (copy-paste
debris); a key with any other character that cannot be sent in a header is refused with
:class:`GeminiAuthError`, without the value.
"""
from __future__ import annotations

import logging
import re
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import requests

from .config import GeminiCfg
from .llm_base import LLMRequest, LLMRequestError, LLMResponse

log = logging.getLogger(__name__)

# --- API ---------------------------------------------------------------------------
API_ROOT = "https://generativelanguage.googleapis.com/v1beta"
KEY_HEADER = "x-goog-api-key"
KEY_PAGE_URL = "https://aistudio.google.com/apikey"
REQUEST_TIMEOUT = (10, 600)  # (connect, read) seconds; thinking on a long script takes minutes
LIST_TIMEOUT = (10, 30)
LIST_PAGE_SIZE = 1000  # the maximum the models.list method allows
LIST_MAX_PAGES = 5

# --- retries -------------------------------------------------------------------------
TRANSIENT_STATUSES = frozenset({408, 500, 502, 503, 504})
TRANSIENT_ATTEMPTS = 4  # tries per model for server and network errors
# A server or network error that took longer than this is not retried on the same model
# (it would likely take as long again): the next model is asked instead.
SLOW_FAILURE_SECONDS = 60.0
# Time budget of one script request across every model, retry and wait. The workflow
# job has 90 minutes for everything (voice, footage, render, upload).
GENERATE_DEADLINE_SECONDS = 25 * 60.0
# No new request is started (and no wait begun) with less time than this left.
MIN_REQUEST_SECONDS = 60.0
BACKOFF_BASE_SECONDS = 2.0  # 2, 4, 8, ... seconds between those tries
BACKOFF_MAX_SECONDS = 30.0
QUOTA_RETRIES = 2  # waits per model for a per-minute quota
QUOTA_DEFAULT_DELAY_SECONDS = 30.0  # when a rate-limit error names no delay
QUOTA_MAX_DELAY_SECONDS = 90.0  # longest single wait for a per-minute quota
QUOTA_EXTRA_DELAY_SECONDS = 1.0  # added to Google's suggested delay
QUOTA_TERMINAL_DELAY_SECONDS = 300.0  # a longer suggested delay means "not today": next model
BLOCK_RETRIES = 1  # re-asks with a note after a safety block, per model
MESSAGE_MAX_CHARS = 300  # Google's error messages are quoted up to this length

# --- thinking --------------------------------------------------------------------------
# Upper-case enum values, exactly as the official google-genai SDK (3.9.0) serializes
# types.ThinkingLevel ("low" -> "LOW").
THINKING_LOW = "LOW"
THINKING_MEDIUM = "MEDIUM"
# Models that get "MEDIUM" thinking for long scripts; every other case uses "LOW".
MEDIUM_THINKING_MODELS = frozenset({"gemini-4-hydrogen"})

# --- schema ----------------------------------------------------------------------------
# The JSON Schema keywords GenerationConfig.responseJsonSchema supports (Gemini API docs).
SUPPORTED_SCHEMA_KEYWORDS = frozenset(
    {
        "$id", "$defs", "$ref", "$anchor", "type", "format", "title", "description", "enum",
        "items", "prefixItems", "minItems", "maxItems", "minimum", "maximum", "anyOf", "oneOf",
        "properties", "additionalProperties", "required", "propertyOrdering",
    }
)
_SCHEMA_MAPS = frozenset({"properties", "$defs"})  # name -> subschema
_SCHEMA_LISTS = frozenset({"prefixItems", "anyOf", "oneOf"})  # list of subschemas
_SCHEMA_NODES = frozenset({"items", "additionalProperties"})  # one subschema (or a bool)

# --- error details ------------------------------------------------------------------------
_TYPE_ERROR_INFO = "type.googleapis.com/google.rpc.ErrorInfo"
_TYPE_QUOTA_FAILURE = "type.googleapis.com/google.rpc.QuotaFailure"
_TYPE_RETRY_INFO = "type.googleapis.com/google.rpc.RetryInfo"
_KEY_REASONS = frozenset({"API_KEY_INVALID", "API_KEY_EXPIRED"})
_LIMIT_ZERO_RE = re.compile(r"limit:\s*0(?!\d|\.\d)")  # the same test gemini-cli uses
_RETRY_IN_RE = re.compile(r"Please retry in ([0-9.]+)(ms|s)\b")
_DURATION_RE = re.compile(r"\s*([0-9]+(?:\.[0-9]+)?)\s*(ms|s)\s*")
_SPENDING_CAP_RE = re.compile(r"\b(?:spending|spend)\s+cap\b", re.IGNORECASE)
_CAPACITY_RE = re.compile(r"exhausted your capacity|capacity exceeded|MODEL_CAPACITY_EXHAUSTED", re.IGNORECASE)
_KEY_HELP = (
    f"Create a new free key at {KEY_PAGE_URL} and update the GEMINI_API_KEY secret "
    "(the setup wizard - KURULUM.bat, KURULUM.command or bash kurulum.sh - can do it). "
    "Do not enable billing: the free tier is enough."
)
REDACTED = "[REDACTED]"

# --- finish reasons -------------------------------------------------------------------------
_TRUNCATION_REASONS = frozenset({"MAX_TOKENS", "CONTINUATION"})
_SAFETY_REASONS = frozenset(
    {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT"}
)


# --- errors ---------------------------------------------------------------------------------
class GeminiError(LLMRequestError):
    """A failure of the Gemini API (the message never contains the key)."""

    user_facing = True


class GeminiAuthError(GeminiError):
    """Google rejected GEMINI_API_KEY (invalid, expired, missing permission), or the key
    has characters no key can have: no model can work."""

    blocks_paid_fallback = True


class GeminiLocationError(GeminiError):
    """``FAILED_PRECONDITION``: Google does not serve this request (e.g. from this location)."""

    blocks_paid_fallback = True


class GeminiModelsFailed(GeminiError):
    """Every configured model failed; ``reasons`` maps each model to why."""

    def __init__(self, message: str, reasons: Mapping[str, str]) -> None:
        super().__init__(message)
        self.reasons = dict(reasons)


class GeminiQuotaExhausted(GeminiModelsFailed):
    """Every configured model's free quota is used up (for today): try again after the reset."""


class GeminiNoFreeQuota(GeminiModelsFailed):
    """Google gives this key no free quota for any configured model (``limit: 0``).

    It does not reset: the key's Google project (or account, or region) has no free tier
    for these models. A key in a new AI Studio project or another Google account may.
    """

    blocks_paid_fallback = True


class _ModelFailure(Exception):
    """One model cannot answer this request; the provider moves on to the next model.

    ``kind``: quota | no_quota | rate_limited | not_found | truncated | blocked | transient |
    timeout | rejected | deadline. ``for_run``: skip the model for the rest of the run
    (used-up daily quota, no free quota, unknown model). ``deadline``: the time budget of
    the request is used up, so no further model is tried either.
    """

    def __init__(self, kind: str, reason: str, *, for_run: bool = False) -> None:
        super().__init__(reason)
        self.kind = kind
        self.reason = reason
        self.for_run = for_run


@dataclass
class _ApiError:
    """A parsed Google API error response (``{"error": {...}}``)."""

    http_status: int
    status: str = ""  # e.g. "RESOURCE_EXHAUSTED"
    message: str = ""
    reasons: set[str] = field(default_factory=set)  # ErrorInfo.reason values
    quota_ids: list[str] = field(default_factory=list)  # QuotaFailure violations' quotaId
    retry_delay: float | None = None  # seconds, from RetryInfo or "Please retry in ..."

    def describe(self) -> str:
        head = f"HTTP {self.http_status}" + (f" {self.status}" if self.status else "")
        return f"{head}: {_shorten(self.message)}" if self.message else head


# --- schema conversion ------------------------------------------------------------------------
def to_gemini_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of ``schema`` with only the keywords ``responseJsonSchema`` supports.

    Unsupported keywords (``minLength``, ``maxLength``, ``pattern``, ``const``,
    ``$schema``...) are dropped at every level; lengths are enforced client-side.
    """
    return _convert_node(schema)


def _convert_node(node: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key not in SUPPORTED_SCHEMA_KEYWORDS:
            continue
        if key in _SCHEMA_MAPS and isinstance(value, Mapping):
            out[key] = {name: _convert_any(sub) for name, sub in value.items()}
        elif key in _SCHEMA_LISTS and isinstance(value, list):
            out[key] = [_convert_any(sub) for sub in value]
        elif key in _SCHEMA_NODES:
            out[key] = _convert_any(value)
        elif isinstance(value, list):
            out[key] = list(value)
        else:
            out[key] = value
    return out


def _convert_any(value: Any) -> Any:
    return _convert_node(value) if isinstance(value, Mapping) else value


# --- helpers ---------------------------------------------------------------------------------
def thinking_level(model: str, fmt: str) -> str:
    """``MEDIUM`` for long scripts on Gemini 4 Hydrogen, otherwise ``LOW``."""
    return THINKING_MEDIUM if fmt == "long" and model in MEDIUM_THINKING_MODELS else THINKING_LOW


def parse_duration(text: str) -> float | None:
    """Seconds in a protobuf Duration string such as ``"56s"``, ``"1.5s"`` or ``"900ms"``."""
    match = _DURATION_RE.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        return None
    value = float(match.group(1))
    return value / 1000 if match.group(2) == "ms" else value


def _shorten(text: str, limit: int = MESSAGE_MAX_CHARS) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _parse_error(response: requests.Response) -> _ApiError:
    """Read Google's error body; tolerate HTML or empty bodies (proxies, load balancers)."""
    error = _ApiError(http_status=response.status_code)
    try:
        payload: Any = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        payload = payload[0]  # some Google endpoints wrap the error in a list
    body = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(body, dict):
        error.message = " ".join((response.text or response.reason or "").split())
        return error
    error.status = str(body.get("status") or "")
    error.message = str(body.get("message") or "")  # full text: "limit: 0" can come late
    details = body.get("details")
    for detail in details if isinstance(details, list) else []:
        if not isinstance(detail, dict):
            continue
        kind = detail.get("@type")
        if kind == _TYPE_ERROR_INFO and isinstance(detail.get("reason"), str):
            error.reasons.add(detail["reason"])
        elif kind == _TYPE_QUOTA_FAILURE:
            violations = detail.get("violations")
            for violation in violations if isinstance(violations, list) else []:
                if isinstance(violation, dict) and isinstance(violation.get("quotaId"), str):
                    error.quota_ids.append(violation["quotaId"])
        elif kind == _TYPE_RETRY_INFO:
            delay = parse_duration(detail.get("retryDelay", ""))
            if delay is not None:
                error.retry_delay = delay
    if error.retry_delay is None:
        match = _RETRY_IN_RE.search(str(body.get("message") or ""))
        if match:
            value = float(match.group(1))
            error.retry_delay = value / 1000 if match.group(2) == "ms" else value
    return error


def _is_key_error(error: _ApiError) -> bool:
    if error.http_status in (401, 403):
        return True
    return error.http_status == 400 and (
        bool(error.reasons & _KEY_REASONS) or "api key not valid" in error.message.lower()
    )


def _key_error(error: _ApiError, redact: Callable[[str], str]) -> GeminiAuthError:
    return GeminiAuthError(
        f"Google rejected the Gemini API key ({redact(error.describe())}). The GEMINI_API_KEY secret is "
        f"wrong, expired or not allowed to use the Gemini API. {_KEY_HELP}"
    )


def _location_error(error: _ApiError, redact: Callable[[str], str]) -> GeminiLocationError:
    return GeminiLocationError(
        f"Google refused the Gemini request ({redact(error.describe())}). This usually means the Gemini "
        "API is not offered from the place the request came from (the GitHub runner's location); the "
        "next scheduled run, possibly on another runner, tries again. Do not enable billing to get "
        "around it."
    )


def clean_api_key(raw: str | None) -> str:
    """``raw`` without whitespace and invisible (control, format) characters anywhere.

    A key pasted together with a line break, a space or a zero-width character still
    works. Returns ``""`` when nothing is left.

    Raises:
        GeminiAuthError: something other than printable ASCII is left (e.g. an accented
            letter): no key looks like that, and it could not be sent in a header. The
            message never contains the value.
    """
    key = "".join(
        ch for ch in (raw or "") if not ch.isspace() and not unicodedata.category(ch).startswith("C")
    )
    if any(not "!" <= ch <= "~" for ch in key):
        raise GeminiAuthError(
            "The GEMINI_API_KEY secret contains characters that cannot be part of a key (for example a "
            "letter or symbol copied together with it). Copy the key again, paste only the key and update "
            f"the secret. {_KEY_HELP}"
        )
    return key


def _invalid_header_error() -> GeminiAuthError:
    # requests/http.client put the header value (the key) into their messages: never use them.
    return GeminiAuthError(
        "The GEMINI_API_KEY secret could not be sent to Google (it contains characters a key cannot "
        f"have). Copy the key again and update the secret. {_KEY_HELP}"
    )


# --- provider -------------------------------------------------------------------------------
class GeminiProvider:
    """Writes scripts with the Gemini API; see the module docstring for the retry rules.

    ``session``, ``sleep`` and ``clock`` (a monotonic clock in seconds) can be injected
    (tests). Models that are used up for the day or do not exist are remembered, so later
    requests of the same run skip them.

    Raises:
        ValueError: no key.
        GeminiAuthError: the key has characters no key can have (see :func:`clean_api_key`).
    """

    name = "gemini"
    label = "Gemini"
    paid = False

    def __init__(
        self,
        api_key: str,
        cfg: GeminiCfg,
        *,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        key = clean_api_key(api_key)
        if not key:
            raise ValueError("GeminiProvider needs an API key")
        self._key = key
        self.cfg = cfg
        self._session = session if session is not None else requests.Session()
        self._sleep = sleep
        self._clock = clock
        self._unavailable: dict[str, _ModelFailure] = {}  # model -> why it is skipped this run
        self._fatal: GeminiError | None = None  # key or location problem: no request can work

    # ------------------------------------------------------------------ public API
    def describe(self) -> str:
        return f"{self.label} ({', '.join(self.cfg.models)})"

    def generate(self, request: LLMRequest) -> LLMResponse:
        """Ask the configured models in order until one answers ``request``.

        Raises:
            GeminiAuthError: the key was rejected.
            GeminiLocationError: Google refused to serve the request (``FAILED_PRECONDITION``).
            GeminiQuotaExhausted: every model's free quota is used up.
            GeminiModelsFailed: no model could answer, for mixed reasons.
        """
        if self._fatal is not None:
            raise self._fatal
        failures: dict[str, _ModelFailure] = {}
        models = list(self.cfg.models)
        deadline = self._clock() + GENERATE_DEADLINE_SECONDS
        for position, model in enumerate(models):
            skipped = self._unavailable.get(model)
            if skipped is not None:
                log.info("Gemini: skipping %s for the rest of this run (%s)", model, skipped.reason)
                failures[model] = skipped
                continue
            try:
                return self._generate_with(model, request, deadline)
            except _ModelFailure as failure:
                failures[model] = failure
                if failure.for_run:
                    self._unavailable[model] = failure
                if failure.kind == "deadline":
                    log.warning("Gemini model %s could not write the script: %s", model, failure.reason)
                    break
                following = [m for m in models[position + 1:] if m not in self._unavailable]
                log.warning(
                    "Gemini model %s could not write the script: %s%s", model, failure.reason,
                    f"; trying {following[0]}" if following else "",
                )
            except GeminiError as exc:
                self._fatal = exc
                log.error("%s", exc)
                raise
        raise self._all_failed(failures)

    # ------------------------------------------------------------------ one model
    def _generate_with(self, model: str, request: LLMRequest, deadline: float) -> LLMResponse:
        url = f"{API_ROOT}/models/{model}:generateContent"
        thinking: str | None = thinking_level(model, request.fmt)
        schema = to_gemini_schema(request.schema)
        notes: list[str] = []
        transient = quota_waits = blocks = 0
        while True:
            body = self._body(request, schema, notes, thinking)
            read_timeout = min(REQUEST_TIMEOUT[1], self._time_left(deadline))
            log.info(
                "Gemini: requesting the %s script from %s (thinking level %s)",
                request.fmt, model, thinking or "default",
            )
            started = self._clock()
            try:
                response = self._session.post(
                    url, headers=self._headers(), json=body, timeout=(REQUEST_TIMEOUT[0], read_timeout)
                )
            except requests.exceptions.ReadTimeout:
                if read_timeout < REQUEST_TIMEOUT[1]:
                    raise self._out_of_time() from None
                raise _ModelFailure("timeout", f"no answer within {read_timeout:.0f} seconds") from None
            except (requests.exceptions.InvalidHeader, UnicodeError):
                raise _invalid_header_error() from None
            except requests.RequestException as exc:
                transient += 1
                problem = f"could not reach the Gemini API ({type(exc).__name__}: {self._redact(str(exc))})"
                self._backoff_or_fail(model, transient, problem, started, deadline)
                continue

            if response.status_code == 200:
                try:
                    data = response.json()
                    if not isinstance(data, dict):
                        raise ValueError("not a JSON object")
                except ValueError as exc:
                    transient += 1
                    self._backoff_or_fail(model, transient, f"unreadable response ({exc})", started, deadline)
                    continue
                outcome = self._read_answer(model, data)
                if isinstance(outcome, LLMResponse):
                    return outcome
                kind, finish, note = outcome
                if kind == "truncated":
                    raise _ModelFailure(
                        "truncated",
                        f"the answer was cut off (finishReason {finish}; maxOutputTokens="
                        f"{self.cfg.max_output_tokens}, thinking tokens count too)",
                    )
                if blocks < BLOCK_RETRIES:
                    blocks += 1
                    log.warning("Gemini %s: the answer was blocked (%s); asking again with a note", model, finish)
                    if note not in notes:
                        notes.append(note)
                    continue
                raise _ModelFailure("blocked", f"the answer was blocked ({finish}) {blocks + 1} times")

            error = _parse_error(response)
            if _is_key_error(error):
                raise _key_error(error, self._redact)
            if error.http_status == 400 and error.status == "FAILED_PRECONDITION":
                raise _location_error(error, self._redact)
            if error.http_status == 429:
                delay = self._quota_delay(model, error, quota_waits)
                quota_waits += 1
                self._check_wait(delay, deadline)
                log.warning(
                    "Gemini %s: per-minute rate limit (%s); waiting %.0fs before asking again",
                    model, self._redact(_shorten(error.message)) or "429", delay,
                )
                self._sleep(delay)
                continue
            if error.http_status == 404:
                raise _ModelFailure(
                    "not_found",
                    f"model not found ({self._redact(error.describe())}); the model id may be retired: "
                    "check llm.gemini.models in config.yaml",
                    for_run=True,
                )
            if error.http_status in TRANSIENT_STATUSES:
                transient += 1
                self._backoff_or_fail(
                    model, transient, f"server error ({self._redact(error.describe())})", started, deadline
                )
                continue
            if (
                error.http_status == 400
                and thinking is not None
                and "thinking" in error.message.lower()
            ):
                log.warning(
                    "Gemini %s rejected the thinking level %s (%s); asking again without it",
                    model, thinking, self._redact(_shorten(error.message)),
                )
                thinking = None
                continue
            raise _ModelFailure("rejected", f"request rejected ({self._redact(error.describe())})")

    def _body(
        self, request: LLMRequest, schema: dict[str, Any], notes: Sequence[str], thinking: str | None
    ) -> dict[str, Any]:
        generation: dict[str, Any] = {
            "responseMimeType": "application/json",
            "responseJsonSchema": schema,
            "maxOutputTokens": self.cfg.max_output_tokens,
        }
        if thinking is not None:
            generation["thinkingConfig"] = {"thinkingLevel": thinking}
        return {
            "systemInstruction": {"parts": [{"text": request.system}]},
            "contents": [{"role": "user", "parts": [{"text": request.user(list(notes))}]}],
            "generationConfig": generation,
        }

    def _headers(self) -> dict[str, str]:
        return {KEY_HEADER: self._key, "Content-Type": "application/json"}

    def _read_answer(self, model: str, data: Mapping[str, Any]) -> LLMResponse | tuple[str, str, str]:
        """The answer, or ``(kind, finish reason, note)`` when the model did not finish normally."""
        usage = data.get("usageMetadata")
        usage = usage if isinstance(usage, Mapping) else {}
        version = data.get("modelVersion") or model
        candidates = data.get("candidates")
        candidate = candidates[0] if isinstance(candidates, list) and candidates else None
        finish = str(candidate.get("finishReason") or "none") if isinstance(candidate, Mapping) else "none"
        log.info(
            "Gemini response: model=%s modelVersion=%s finishReason=%s prompt_tokens=%s "
            "candidates_tokens=%s thoughts_tokens=%s total_tokens=%s",
            model, version, finish, usage.get("promptTokenCount"), usage.get("candidatesTokenCount"),
            usage.get("thoughtsTokenCount"), usage.get("totalTokenCount"),
        )
        if not isinstance(candidate, Mapping):
            feedback = data.get("promptFeedback")
            reason = feedback.get("blockReason") if isinstance(feedback, Mapping) else None
            block = f"blockReason {reason}" if reason else "no candidates"
            return "blocked", block, _block_note(str(reason or "OTHER"))
        if finish == "STOP":
            content = candidate.get("content")
            parts = content.get("parts") if isinstance(content, Mapping) else None
            text = "".join(
                part["text"] for part in (parts if isinstance(parts, list) else [])
                if isinstance(part, Mapping) and not part.get("thought") and isinstance(part.get("text"), str)
            )
            return LLMResponse(texts=[text], provider=self.label, model=str(version))
        if finish in _TRUNCATION_REASONS:
            return "truncated", finish, ""
        message = candidate.get("finishMessage")
        if isinstance(message, str) and message.strip():
            log.warning("Gemini %s finishMessage: %s", model, self._redact(_shorten(message)))
        return "blocked", f"finishReason {finish}", _block_note(finish)

    def _quota_delay(self, model: str, error: _ApiError, waits: int) -> float:
        """Seconds to wait before asking ``model`` again; raises when the model is done for now."""
        text = self._redact(error.describe())
        if _LIMIT_ZERO_RE.search(error.message.lower()):
            raise _ModelFailure("no_quota", f"no free quota for this model (limit: 0; {text})", for_run=True)
        if any("PerDay" in qid or "Daily" in qid for qid in error.quota_ids):
            daily = ", ".join(qid for qid in error.quota_ids if "PerDay" in qid or "Daily" in qid)
            raise _ModelFailure("quota", f"free daily quota used up ({daily})", for_run=True)
        if _SPENDING_CAP_RE.search(error.message) or _CAPACITY_RE.search(error.message) or (
            error.reasons & {"MODEL_CAPACITY_EXHAUSTED", "MODEL_CAPACITY_EXCEEDED"}
        ):
            raise _ModelFailure("rejected", f"quota or capacity exhausted ({text})")
        delay = error.retry_delay if error.retry_delay is not None else QUOTA_DEFAULT_DELAY_SECONDS
        if delay > QUOTA_TERMINAL_DELAY_SECONDS:
            raise _ModelFailure("quota", f"quota exhausted; Google asks to wait {delay:.0f}s ({text})")
        if waits >= QUOTA_RETRIES:
            raise _ModelFailure("rate_limited", f"still rate limited after {waits} waits ({text})")
        return min(delay, QUOTA_MAX_DELAY_SECONDS) + QUOTA_EXTRA_DELAY_SECONDS

    def _backoff_or_fail(self, model: str, attempt: int, problem: str, started: float, deadline: float) -> None:
        """Wait before the next try of ``model``, or raise when it gets no more tries.

        ``started``: when the failed request was sent. A failure that took longer than
        :data:`SLOW_FAILURE_SECONDS` is not retried: the next model is asked instead.
        """
        took = self._clock() - started
        if took > SLOW_FAILURE_SECONDS:
            raise _ModelFailure("transient", f"{problem} after {took:.0f}s; not retried on this model")
        if attempt >= TRANSIENT_ATTEMPTS:
            raise _ModelFailure("transient", f"{problem}, {attempt} tries")
        delay = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (attempt - 1))
        self._check_wait(delay, deadline)
        log.warning(
            "Gemini %s: %s; retrying in %.0fs (try %d/%d)", model, problem, delay, attempt + 1, TRANSIENT_ATTEMPTS
        )
        self._sleep(delay)

    def _time_left(self, deadline: float) -> float:
        """Seconds left for a new request; raises when it is too little to start one."""
        left = deadline - self._clock()
        if left < MIN_REQUEST_SECONDS:
            raise self._out_of_time()
        return left

    def _check_wait(self, delay: float, deadline: float) -> None:
        """Raise when waiting ``delay`` seconds would leave too little time for the next request."""
        if deadline - self._clock() - delay < MIN_REQUEST_SECONDS:
            raise self._out_of_time()

    @staticmethod
    def _out_of_time() -> _ModelFailure:
        return _ModelFailure(
            "deadline", f"the time limit of {GENERATE_DEADLINE_SECONDS / 60:.0f} minutes for writing the script was reached"
        )

    def _all_failed(self, failures: Mapping[str, _ModelFailure]) -> GeminiModelsFailed:
        listed = "; ".join(f"{model}: {failure.reason}" for model, failure in failures.items())
        reasons = {m: f.reason for m, f in failures.items()}
        kinds = {f.kind for f in failures.values()}
        if kinds == {"no_quota"}:
            log.error(
                "Gemini: Google gives this key no free quota for any configured model ('limit: 0': %s). "
                "Waiting does not help; the key needs a new Google project.",
                ", ".join(failures),
            )
            return GeminiNoFreeQuota(
                "Google gives this Gemini key no free quota for any configured model ('limit: 0': " + listed
                + "). This is not the daily quota: waiting will not help. The key's Google project (or "
                "account) gets no free Gemini use. Create a new key in a NEW project at "
                f"{KEY_PAGE_URL} (or with another Google account) and update the GEMINI_API_KEY secret "
                "(the setup wizard - KURULUM.bat, KURULUM.command or bash kurulum.sh - can do it). "
                "Do not enable billing.",
                reasons,
            )
        if kinds and kinds <= {"quota", "no_quota"}:
            log.error(
                "Gemini: the free quota of every configured model is used up (%s). This run stops here; "
                "the next scheduled run tries again (the daily quota resets at midnight Pacific time).",
                ", ".join(failures),
            )
            no_quota = [m for m, f in failures.items() if f.kind == "no_quota"]
            note = (
                f" Google gives {', '.join(no_quota)} no free quota at all ('limit: 0'); you can remove "
                "it from llm.gemini.models in config.yaml." if no_quota else ""
            )
            return GeminiQuotaExhausted(
                "Gemini's free daily quota is used up for every configured model (" + listed + "). "
                "Nothing is broken: the quota resets at midnight Pacific time and the next scheduled run "
                "tries again. Do not enable billing." + note,
                reasons,
            )
        if "deadline" in kinds:
            return GeminiModelsFailed(
                f"Gemini did not finish the script within {GENERATE_DEADLINE_SECONDS / 60:.0f} minutes ({listed}). "
                "Google's servers were probably slow or overloaded; the next scheduled run tries again.",
                reasons,
            )
        return GeminiModelsFailed(f"No Gemini model could write the script ({listed}).", reasons)

    def _redact(self, text: str) -> str:
        return redact(text, self._key)


def _block_note(reason: str) -> str:
    if reason == "RECITATION":
        return (
            "The previous answer was stopped because it repeated existing text too closely. Write "
            "everything in your own words."
        )
    if reason in _SAFETY_REASONS or reason in ("OTHER", "none"):
        return (
            "The previous answer was blocked by the safety filter. Choose a clearly harmless, "
            "family-friendly topic and wording."
        )
    return f"The previous answer ended unexpectedly ({reason}). Answer with the complete JSON object only."


_SECRET_PIECES_RE = re.compile(r"[\s\x00-\x1f\x7f]+")
_MIN_PIECE_CHARS = 4  # shorter pieces of a split secret are not worth hiding (and match too much)


def redact(text: str, *secrets: str) -> str:
    """``text`` with every non-empty secret replaced by ``[REDACTED]``.

    Also replaced: the secret as ``repr()`` writes it (``\\n`` for a line break) and, for a
    secret with line breaks or other whitespace in it, each of its pieces.
    """
    forms: set[str] = set()
    for secret in (s for s in secrets if s):
        forms.add(secret)
        forms.add(repr(secret)[1:-1])
        forms.update(p for p in _SECRET_PIECES_RE.split(secret) if len(p) >= _MIN_PIECE_CHARS)
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, REDACTED)
    return text


# --- setup check (ytauto check) ------------------------------------------------------------
@dataclass(frozen=True)
class ModelCheck:
    """Which configured models the key can use for ``generateContent``."""

    available: list[str]  # configured models that are offered, in config order
    missing: list[str]  # configured models that are not offered (retired, misspelt)
    offered: list[str]  # every model offered with generateContent (for suggestions)


def list_models(api_key: str, *, session: requests.Session | None = None) -> list[dict[str, Any]]:
    """Every model the key can see (``GET v1beta/models``). Uses no generation quota.

    Raises:
        GeminiAuthError: the key was rejected, or it has characters no key can have.
        GeminiLocationError: ``FAILED_PRECONDITION``.
        GeminiError: any other failure (network, server, unexpected answer).
    """
    key = clean_api_key(api_key)
    if not key:
        raise GeminiAuthError(f"GEMINI_API_KEY is empty. {_KEY_HELP}")
    http = session if session is not None else requests.Session()
    models: list[dict[str, Any]] = []
    token: str | None = None
    for _ in range(LIST_MAX_PAGES):
        params: dict[str, Any] = {"pageSize": LIST_PAGE_SIZE}
        if token:
            params["pageToken"] = token
        try:
            response = http.get(
                f"{API_ROOT}/models", params=params, headers={KEY_HEADER: key}, timeout=LIST_TIMEOUT
            )
        except (requests.exceptions.InvalidHeader, UnicodeError):
            raise _invalid_header_error() from None
        except requests.RequestException as exc:
            raise GeminiError(
                f"could not reach the Gemini API ({type(exc).__name__}: {redact(str(exc), key)})"
            ) from None
        if response.status_code != 200:
            error = _parse_error(response)
            if _is_key_error(error):
                raise _key_error(error, lambda text: redact(text, key))
            if error.http_status == 400 and error.status == "FAILED_PRECONDITION":
                raise _location_error(error, lambda text: redact(text, key))
            raise GeminiError(f"listing the Gemini models failed ({redact(error.describe(), key)})")
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise GeminiError("listing the Gemini models returned an unreadable answer")
        page = data.get("models")
        models.extend(m for m in (page if isinstance(page, list) else []) if isinstance(m, dict))
        token = data.get("nextPageToken") if isinstance(data.get("nextPageToken"), str) else None
        if not token:
            break
    return models


def check_models(
    api_key: str, models: Iterable[str], *, session: requests.Session | None = None
) -> ModelCheck:
    """Which of ``models`` exist for this key and support ``generateContent``.

    Raises the errors of :func:`list_models`.
    """
    offered: list[str] = []
    for entry in list_models(api_key, session=session):
        name = entry.get("name")
        methods = entry.get("supportedGenerationMethods")
        if isinstance(name, str) and isinstance(methods, list) and "generateContent" in methods:
            offered.append(name.removeprefix("models/"))
    wanted = list(dict.fromkeys(models))
    return ModelCheck(
        available=[m for m in wanted if m in offered],
        missing=[m for m in wanted if m not in offered],
        offered=offered,
    )


__all__ = [
    "API_ROOT",
    "GeminiAuthError",
    "GeminiError",
    "GeminiLocationError",
    "GeminiModelsFailed",
    "GeminiNoFreeQuota",
    "GeminiProvider",
    "GeminiQuotaExhausted",
    "KEY_PAGE_URL",
    "ModelCheck",
    "check_models",
    "clean_api_key",
    "list_models",
    "parse_duration",
    "thinking_level",
    "to_gemini_schema",
]
