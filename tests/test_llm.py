"""Offline tests for ytauto.llm with the Claude provider (Claude is always mocked).

The Gemini provider has its own tests in test_gemini.py.
"""
from __future__ import annotations

import inspect
import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import pytest
from anthropic.resources.beta.messages import Messages as BetaMessages
from anthropic.types.beta import BetaMessage

from ytauto import llm
from ytauto.config import Config, Secrets
from ytauto.llm import (
    SCRIPT_SCHEMA,
    LLMRequestError,
    MissingApiKeyError,
    ScriptRefused,
    ScriptTruncated,
    ScriptValidationError,
    ScriptWriter,
)
from ytauto.models import Scene, VideoScript

API_URL = "https://api.anthropic.test/v1/messages"


# --------------------------------------------------------------------------- helpers
def make_cfg() -> Config:
    # Claude is opt-in (paid): listed after Gemini. No GEMINI_API_KEY: Claude writes.
    cfg = Config.model_validate({"llm": {"providers": ["gemini", "anthropic"]}})
    cfg.secrets = Secrets(anthropic_api_key="sk-test-key")
    return cfg


def claude_client(writer: ScriptWriter) -> anthropic.Anthropic:
    provider = writer.provider("anthropic")
    assert isinstance(provider, llm.AnthropicProvider)
    return provider.client


def scene_dicts(n: int, words: int, terms: list[str] | None = None) -> list[dict[str, Any]]:
    out = []
    for i in range(n):
        body = " ".join(f"w{i}x{j}" for j in range(words - 1))
        out.append({"narration": f"{body} end{i}.", "search_terms": list(terms or ["ocean waves", "night sky"])})
    return out


def script_dict(fmt: str = "short", **overrides: Any) -> dict[str, Any]:
    if fmt == "short":
        base: dict[str, Any] = {
            "topic": "octopus intelligence",
            "title": "Octopuses Have Nine Brains",
            "description": "Octopuses are strange.\n\nHere is why.",
            "tags": ["octopus", "marine biology", "animal facts", "ocean"],
            "thumbnail_text": "Nine Brains?",
            "scenes": scene_dicts(6, 18),  # 108 words: under the 139-word cap
        }
    else:
        base = {
            "topic": "roman concrete",
            "title": "Why Roman Concrete Outlasted Empires",
            "description": "Roman concrete still stands.\n\nScientists think they know why.",
            "tags": ["roman empire", "ancient engineering", "concrete", "history"],
            "thumbnail_text": "2000 Years Strong",
            "scenes": scene_dicts(20, 55),  # 1100 words
        }
    base.update(overrides)
    return base


def make_message(
    content: list[dict[str, Any]] | dict[str, Any] | str,
    *,
    stop_reason: str = "end_turn",
    stop_details: dict[str, Any] | None = None,
    model: str = "claude-opus-5-5",
) -> BetaMessage:
    if isinstance(content, dict):
        blocks = [
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "text", "text": json.dumps(content)},
        ]
    elif isinstance(content, str):
        blocks = [{"type": "text", "text": content}]
    else:
        blocks = content
    return BetaMessage.model_validate(
        {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": blocks,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "stop_details": stop_details,
            "usage": {"input_tokens": 100, "output_tokens": 200},
        }
    )


class FakeStream:
    """Stands in for both BetaMessageStreamManager and BetaMessageStream."""

    def __init__(self, outcome: BetaMessage | BaseException) -> None:
        self.outcome = outcome

    def __enter__(self) -> FakeStream:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def get_final_message(self) -> BetaMessage:
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class StreamRecorder:
    def __init__(self, outcomes: list[BetaMessage | BaseException]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> FakeStream:
        self.calls.append(kwargs)
        if not self.outcomes:
            raise AssertionError("more requests than expected")
        return FakeStream(self.outcomes.pop(0))

    def user_prompt(self, i: int) -> str:
        return self.calls[i]["messages"][0]["content"]


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def make_writer(
    monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> Callable[[list[BetaMessage | BaseException]], tuple[ScriptWriter, StreamRecorder]]:
    def factory(outcomes: list[BetaMessage | BaseException]) -> tuple[ScriptWriter, StreamRecorder]:
        writer = ScriptWriter(make_cfg(), sleep=sleeps.append)
        recorder = StreamRecorder(outcomes)
        monkeypatch.setattr(claude_client(writer).beta.messages, "stream", recorder)
        return writer, recorder

    return factory


def status_error(cls: type[anthropic.APIStatusError], status: int, err_type: str) -> anthropic.APIStatusError:
    request = httpx2.Request("POST", API_URL)
    response = httpx2.Response(status, request=request, headers={"request-id": "req_123"})
    body = {"type": "error", "error": {"type": err_type, "message": "boom"}}
    return cls("boom", response=response, body=body)


# ------------------------------------------------------------------------ construction
_SDK_CREDENTIAL_ENV = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_IDENTITY_TOKEN",
    "ANTHROPIC_IDENTITY_TOKEN_FILE", "ANTHROPIC_FEDERATION_RULE_ID", "ANTHROPIC_ORGANIZATION_ID",
)


@pytest.fixture
def no_sdk_credentials(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """Hide every credential source the Anthropic SDK could find (env vars, `ant` profiles)."""
    for name in _SDK_CREDENTIAL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path / "empty-anthropic-config"))


def test_missing_api_key_raises_clear_error(no_sdk_credentials: None) -> None:
    cfg = Config()
    cfg.secrets = Secrets(anthropic_api_key=None)
    with pytest.raises(MissingApiKeyError, match="Set GEMINI_API_KEY: a free key") as info:
        ScriptWriter(cfg)
    message = str(info.value)
    assert "https://aistudio.google.com/apikey" in message
    assert "KURULUM.bat, KURULUM.command or bash kurulum.sh" in message
    assert "ANTHROPIC" not in message  # the default config does not use Claude
    assert info.value.user_facing
    with pytest.raises(MissingApiKeyError) as info:
        ScriptWriter(make_cfg().model_copy(update={"secrets": Secrets()}))
    assert "ANTHROPIC_API_KEY (Claude) is optional and paid" in str(info.value)
    assert "ant auth login" in str(info.value)
    assert llm.describe_credentials(cfg) is None


def test_default_config_never_uses_claude_even_with_its_key(no_sdk_credentials: None) -> None:
    # Installs from before Gemini still have the (paid) ANTHROPIC_API_KEY secret.
    cfg = Config()
    cfg.secrets = Secrets(anthropic_api_key="sk-old-key")
    with pytest.raises(MissingApiKeyError):
        ScriptWriter(cfg)
    cfg.secrets = Secrets(gemini_api_key="AIza-free-key", anthropic_api_key="sk-old-key")
    assert [p.name for p in ScriptWriter(cfg).providers] == ["gemini"]


def test_missing_api_key_when_gemini_is_not_listed(no_sdk_credentials: None) -> None:
    cfg = Config.model_validate({"llm": {"providers": ["anthropic"]}})
    cfg.secrets = Secrets(gemini_api_key="AIza-unused-because-not-listed")
    with pytest.raises(MissingApiKeyError, match="add 'gemini' to llm.providers"):
        ScriptWriter(cfg)


def test_without_key_sdk_resolved_credentials_are_used(
    no_sdk_credentials: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "local-oauth-token")
    cfg = make_cfg()
    cfg.secrets = Secrets(anthropic_api_key=None)
    writer = ScriptWriter(cfg)
    client = claude_client(writer)
    assert client.api_key is None
    assert client.auth_token == "local-oauth-token"
    assert client.max_retries == llm.SDK_MAX_RETRIES
    assert llm.describe_credentials(cfg) == "ANTHROPIC_AUTH_TOKEN"


def test_describe_credentials_prefers_configured_key() -> None:
    assert llm.describe_credentials(make_cfg()) == "ANTHROPIC_API_KEY"


def test_notes_are_sent_from_the_first_request(make_writer: Any) -> None:
    writer, rec = make_writer([make_message(script_dict("short"))])
    note = "The previous script ran 63 seconds when spoken.\nUse at most 100 words."
    writer.write("short", avoid=["old topic"], notes=[note, note, "  "])
    prompt = rec.user_prompt(0)
    assert "previous attempt was rejected" in prompt
    assert prompt.count("- The previous script ran 63 seconds when spoken. Use at most 100 words.") == 1
    assert "- old topic" in prompt


def test_client_built_from_config_key() -> None:
    writer = ScriptWriter(make_cfg())
    assert [p.name for p in writer.providers] == ["anthropic"]  # no Gemini key: Claude only
    client = claude_client(writer)
    assert isinstance(client, anthropic.Anthropic)
    assert client.api_key == "sk-test-key"
    assert client.max_retries == llm.SDK_MAX_RETRIES


def test_unknown_format_rejected(make_writer: Any) -> None:
    writer, _ = make_writer([])
    with pytest.raises(ValueError, match="unknown format"):
        writer.write("medium", avoid=[])  # type: ignore[arg-type]


# ------------------------------------------------------------------------ schema
def test_schema_matches_models_exactly() -> None:
    assert set(SCRIPT_SCHEMA["properties"]) == set(VideoScript.model_fields)
    assert set(SCRIPT_SCHEMA["required"]) == set(VideoScript.model_fields)
    assert SCRIPT_SCHEMA["additionalProperties"] is False
    scene = SCRIPT_SCHEMA["properties"]["scenes"]["items"]
    assert set(scene["properties"]) == set(Scene.model_fields)
    assert set(scene["required"]) == set(Scene.model_fields)
    assert scene["additionalProperties"] is False

    forbidden = {"minItems", "maxItems", "minLength", "maxLength", "pattern", "minimum", "maximum"}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            assert not forbidden & set(node), node
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(SCRIPT_SCHEMA)


def test_stream_kwargs_match_installed_sdk_signature(make_writer: Any) -> None:
    writer, rec = make_writer([make_message(script_dict("short"))])
    writer.write("short", avoid=[])
    # Raises TypeError if any keyword is not accepted by the installed SDK's beta stream().
    inspect.signature(BetaMessages.stream).bind(None, **rec.calls[0])


# ------------------------------------------------------------------------ success paths
def test_success_short_and_request_parameters(make_writer: Any) -> None:
    writer, rec = make_writer([make_message(script_dict("short"))])
    script = writer.write("short", avoid=["Why Bees Dance", "honeybee communication"])

    assert isinstance(script, VideoScript)
    assert script.title == "Octopuses Have Nine Brains #Shorts"
    assert len(script.scenes) == 6
    assert len(rec.calls) == 1

    call = rec.calls[0]
    cfg = writer.cfg
    assert call["model"] == cfg.llm.anthropic.model == "claude-opus-5-5"
    assert call["max_tokens"] == cfg.llm.anthropic.max_tokens
    assert call["betas"] == ["server-side-fallback-2026-07-01"]
    assert call["fallbacks"] == "default"
    assert call["thinking"] == {"type": "adaptive"}
    assert call["output_config"] == {
        "effort": cfg.llm.anthropic.effort,
        "format": {"type": "json_schema", "schema": SCRIPT_SCHEMA},
    }
    for banned in ("temperature", "top_p", "top_k", "output_format", "tool_choice"):
        assert banned not in call
    assert call["messages"][0]["role"] == "user"
    assert len(call["messages"]) == 1  # no assistant prefill

    system = call["system"]
    assert cfg.channel.niche in system and cfg.channel.audience in system
    assert "139 words" in system  # int(58 * 2.4)
    assert "Loopable" in system
    user = rec.user_prompt(0)
    assert "- Why Bees Dance" in user and "- honeybee communication" in user


def test_success_long(make_writer: Any) -> None:
    writer, rec = make_writer([make_message(script_dict("long", title="Roman Concrete #Shorts Secrets"))])
    script = writer.write("long", avoid=[])
    assert len(script.scenes) == 20
    assert "#shorts" not in script.title.lower()  # never on a long video
    assert script.title == "Roman Concrete Secrets"
    system = rec.calls[0]["system"]
    assert "first 15 seconds" in system and '"in this video"' in system
    assert "No videos have been published yet" in rec.user_prompt(0)


def test_json_in_code_fence_is_accepted(make_writer: Any) -> None:
    fenced = "```json\n" + json.dumps(script_dict("short")) + "\n```"
    writer, _ = make_writer([make_message(fenced)])
    assert writer.write("short", avoid=[]).topic == "octopus intelligence"


@pytest.mark.parametrize("restart", [True, False])
def test_mid_stream_server_side_fallback_content(make_writer: Any, restart: bool) -> None:
    full = json.dumps(script_dict("short"))
    partial, rest = full[:40], full[40:]
    blocks: list[dict[str, Any]] = [
        {"type": "text", "text": partial},
        {
            "type": "fallback",
            "from": {"model": "claude-opus-5-5"},
            "to": {"model": "claude-opus-4-8"},
            "trigger": {"type": "refusal", "category": "cyber"},
        },
        {"type": "text", "text": full if restart else rest},
    ]
    writer, _ = make_writer([make_message(blocks, model="claude-opus-4-8")])
    assert writer.write("short", avoid=[]).title.endswith("#Shorts")


# ------------------------------------------------------------------------ stop reasons
def test_refusal_raises_without_retry(make_writer: Any) -> None:
    msg = make_message(
        [],
        stop_reason="refusal",
        stop_details={"type": "refusal", "category": "general_harms", "explanation": "Declined."},
    )
    writer, rec = make_writer([msg])
    with pytest.raises(ScriptRefused, match="general_harms") as info:
        writer.write("short", avoid=[])
    assert info.value.category == "general_harms"
    assert info.value.explanation == "Declined."
    assert len(rec.calls) == 1


def refusal_with_recommendation(model: str = "claude-opus-4-8") -> BetaMessage:
    return make_message(
        [],
        stop_reason="refusal",
        stop_details={"type": "refusal", "category": "cyber", "explanation": None, "recommended_model": model},
    )


def test_refusal_with_recommended_model_is_retried_directly_on_it(make_writer: Any, sleeps: list[float]) -> None:
    writer, rec = make_writer(
        [refusal_with_recommendation(), make_message(script_dict("short"), model="claude-opus-4-8")]
    )
    script = writer.write("short", avoid=[])
    assert script.title.endswith("#Shorts")
    assert len(rec.calls) == 2
    first, second = rec.calls
    assert first["model"] == "claude-opus-5-5" and first["fallbacks"] == "default"
    assert second["model"] == "claude-opus-4-8"
    assert "fallbacks" not in second and "betas" not in second
    # Everything that shapes the answer is unchanged.
    for key in ("system", "messages", "thinking", "output_config", "max_tokens"):
        assert second[key] == first[key]
    assert len(sleeps) == 1
    assert 0.8 * llm.REFUSAL_RETRY_DELAY_SECONDS <= sleeps[0] <= 1.2 * llm.REFUSAL_RETRY_DELAY_SECONDS


def test_refusal_direct_retry_that_fails_reports_the_refusal(make_writer: Any) -> None:
    writer, rec = make_writer(
        [refusal_with_recommendation(), status_error(anthropic.NotFoundError, 404, "not_found_error")]
    )
    with pytest.raises(ScriptRefused, match="claude-opus-4-8 was unavailable") as info:
        writer.write("short", avoid=[])
    assert info.value.category == "cyber"
    assert len(rec.calls) == 2


def test_refusal_direct_retry_that_also_refuses(make_writer: Any) -> None:
    declined_again = make_message(
        [], stop_reason="refusal", stop_details={"type": "refusal", "category": "cyber"}, model="claude-opus-4-8"
    )
    writer, rec = make_writer([refusal_with_recommendation(), declined_again])
    with pytest.raises(ScriptRefused, match=r"claude-opus-4-8\) declined"):
        writer.write("short", avoid=[])
    assert len(rec.calls) == 2  # no endless retrying


def test_refusal_without_details(make_writer: Any) -> None:
    writer, _ = make_writer([make_message([], stop_reason="refusal")])
    with pytest.raises(ScriptRefused, match="unspecified"):
        writer.write("long", avoid=[])


def test_max_tokens_raises_without_retry(make_writer: Any) -> None:
    writer, rec = make_writer([make_message('{"topic": "unfinished', stop_reason="max_tokens")])
    with pytest.raises(ScriptTruncated, match="max_tokens"):
        writer.write("long", avoid=[])
    assert len(rec.calls) == 1


# ------------------------------------------------------------------------ repairs
def test_short_title_gets_shorts_and_stays_within_100_chars(make_writer: Any) -> None:
    long_title = "The Astonishing Hidden World of Deep Ocean Creatures That Scientists Still Cannot Fully Explain Today"
    assert len(long_title) > 92
    writer, _ = make_writer([make_message(script_dict("short", title=long_title))])
    title = writer.write("short", avoid=[]).title
    assert len(title) <= 100
    assert title.endswith(" #Shorts")
    base = title[: -len(" #Shorts")]
    assert long_title.startswith(base)
    assert long_title[len(base)] == " "  # cut on a word boundary


def test_short_title_with_existing_shorts_tag_is_kept(make_writer: Any) -> None:
    writer, _ = make_writer([make_message(script_dict("short", title="Nine Brains, One Octopus #shorts"))])
    assert writer.write("short", avoid=[]).title == "Nine Brains, One Octopus #shorts"


def test_long_title_truncated_on_word_boundary() -> None:
    title = ("word " * 40).strip()
    fitted = llm._fit_title(title, "long")
    assert len(fitted) <= 100
    assert fitted.split() == ["word"] * len(fitted.split())
    assert llm._fit_title("Short <b>title</b>", "long") == "Short ‹b›title‹/b›"
    assert llm._fit_title("   ", "short") == ""


def test_tags_are_cleaned_deduped_and_budgeted(make_writer: Any) -> None:
    tags = ["#Octopus", "octopus", "  Marine   Biology ", "#marine biology", "a,b", "<script>"]
    tags += [f"tag number {i:02d}" for i in range(60)]
    tags += ["x" * 31]
    writer, _ = make_writer([make_message(script_dict("short", tags=tags))])
    out = writer.write("short", avoid=[]).tags

    assert out[:4] == ["octopus", "marine biology", "a b", "script"]
    assert len(out) == len(set(out))
    assert all("#" not in t and t == t.lower() and len(t) <= llm.TAG_MAX_CHARS for t in out)
    assert sum(len(t) for t in out) <= 450
    youtube_cost = sum(len(t) + (2 if " " in t else 0) for t in out) + len(out) - 1
    assert youtube_cost <= llm.TAGS_MAX_TOTAL
    assert "x" * 31 not in out


def test_description_has_no_angle_brackets_and_is_capped(make_writer: Any) -> None:
    desc = "Heat <3 and a -> b.\r\n\r\n\r\n\r\nSecond paragraph.  " + " lorem" * 1200
    writer, _ = make_writer([make_message(script_dict("short", description=desc))])
    out = writer.write("short", avoid=[]).description
    assert "<" not in out and ">" not in out
    assert len(out) <= llm.DESCRIPTION_MAX
    assert "\n\n\n" not in out and "\r" not in out
    assert out.startswith("Heat ‹3 and a -› b.\n\nSecond paragraph.")
    assert out.endswith("lorem")


def test_thumbnail_text_and_strings_are_stripped(make_writer: Any) -> None:
    data = script_dict("short", topic="  octopus   minds ", thumbnail_text=" Nine   brains in one weird animal  ")
    data["scenes"][0]["narration"] = "  **Octopuses**   are   smart.  "
    data["scenes"][0]["search_terms"] = [" Octopus Underwater. ", "octopus underwater", "#coral reef", ""]
    writer, _ = make_writer([make_message(data)])
    script = writer.write("short", avoid=[])
    assert script.topic == "octopus minds"
    assert script.thumbnail_text == "Nine brains in one weird"
    assert script.scenes[0].narration == "Octopuses are smart."
    assert script.scenes[0].search_terms == ["octopus underwater", "coral reef"]


def test_scene_without_search_terms_borrows_from_neighbour(make_writer: Any) -> None:
    data = script_dict("short")
    data["scenes"][0]["search_terms"] = ["coral reef"]
    data["scenes"][1]["search_terms"] = ["  ", "#"]
    writer, _ = make_writer([make_message(data)])
    script = writer.write("short", avoid=[])
    assert script.scenes[1].search_terms == ["coral reef"]


def test_too_many_scenes_are_merged(make_writer: Any) -> None:
    data = script_dict("short", scenes=scene_dicts(12, 10))  # max_scenes for short is 8
    writer, rec = make_writer([make_message(data)])
    script = writer.write("short", avoid=[])
    assert len(script.scenes) == 8
    assert len(rec.calls) == 1
    original = " ".join(s["narration"] for s in data["scenes"])
    assert " ".join(s.narration for s in script.scenes) == original
    assert all(1 <= len(s.search_terms) <= llm.MAX_SEARCH_TERMS for s in script.scenes)


def test_empty_scenes_are_dropped(make_writer: Any) -> None:
    data = script_dict("short")
    data["scenes"].insert(2, {"narration": "   ", "search_terms": ["sky"]})
    writer, _ = make_writer([make_message(data)])
    assert len(writer.write("short", avoid=[]).scenes) == 6


# ------------------------------------------------------------------------ retries on bad output
def test_too_few_scenes_retried_once_then_succeeds(make_writer: Any) -> None:
    bad = script_dict("short", scenes=scene_dicts(2, 20))
    writer, rec = make_writer([make_message(bad), make_message(script_dict("short"))])
    script = writer.write("short", avoid=["something old"])
    assert len(script.scenes) == 6
    assert len(rec.calls) == 2
    assert "previous attempt was rejected" not in rec.user_prompt(0)
    second = rec.user_prompt(1)
    assert "previous attempt was rejected" in second and "4-8 scenes" in second
    assert "- something old" in second  # still a fresh, complete request
    assert len(rec.calls[1]["messages"]) == 1


def test_too_few_scenes_twice_raises(make_writer: Any) -> None:
    bad = make_message(script_dict("short", scenes=scene_dicts(2, 20)))
    writer, rec = make_writer([bad, bad, bad])
    with pytest.raises(ScriptValidationError, match="at least 4"):
        writer.write("short", avoid=[])
    assert len(rec.calls) == 2


def test_short_too_long_retried_with_shorter_request(make_writer: Any) -> None:
    too_long = script_dict("short", scenes=scene_dicts(6, 30))  # 180 words > 139
    writer, rec = make_writer([make_message(too_long), make_message(script_dict("short"))])
    script = writer.write("short", avoid=[])
    assert sum(len(s.narration.split()) for s in script.scenes) <= 139
    assert len(rec.calls) == 2
    assert "never above 139 words" in rec.user_prompt(1)


def test_short_too_long_twice_raises(make_writer: Any) -> None:
    too_long = make_message(script_dict("short", scenes=scene_dicts(6, 30)))
    writer, rec = make_writer([too_long, too_long])
    with pytest.raises(ScriptValidationError, match="at most 139"):
        writer.write("short", avoid=[])
    assert len(rec.calls) == 2


def test_invalid_output_gives_up_after_three_attempts(make_writer: Any) -> None:
    writer, rec = make_writer([make_message("not json"), make_message("[1, 2]"), make_message('{"topic": "x"}')])
    with pytest.raises(ScriptValidationError, match="after 3 attempt"):
        writer.write("long", avoid=[])
    assert len(rec.calls) == 3
    assert "valid JSON object" in rec.user_prompt(1)
    assert "not a list" in rec.user_prompt(2)


def test_empty_title_is_retried(make_writer: Any) -> None:
    writer, rec = make_writer([make_message(script_dict("short", title="  #Shorts ")), make_message(script_dict("short"))])
    assert writer.write("short", avoid=[]).title == "Octopuses Have Nine Brains #Shorts"
    assert len(rec.calls) == 2


# ------------------------------------------------------------------------ network errors
def test_transient_errors_are_retried_with_backoff(make_writer: Any, sleeps: list[float]) -> None:
    conn = anthropic.APIConnectionError(request=httpx2.Request("POST", API_URL))
    overloaded_mid_stream = status_error(anthropic.APIStatusError, 200, "overloaded_error")
    writer, rec = make_writer([conn, overloaded_mid_stream, make_message(script_dict("short"))])
    assert writer.write("short", avoid=[]).topic == "octopus intelligence"
    assert len(rec.calls) == 3
    assert len(sleeps) == 2 and 0 < sleeps[0] < sleeps[1] <= llm.BACKOFF_MAX_SECONDS * 1.2


def test_transient_errors_exhausted_raise_llm_request_error(make_writer: Any, sleeps: list[float]) -> None:
    err = status_error(anthropic.InternalServerError, 529, "overloaded_error")
    writer, rec = make_writer([err, err, err])
    with pytest.raises(LLMRequestError, match="after 3 attempts") as info:
        writer.write("short", avoid=[])
    assert isinstance(info.value.__cause__, anthropic.InternalServerError)
    assert len(rec.calls) == llm.NETWORK_ATTEMPTS
    assert len(sleeps) == llm.NETWORK_ATTEMPTS - 1


@pytest.mark.parametrize(
    ("cls", "status", "err_type", "pattern"),
    [
        (anthropic.AuthenticationError, 401, "authentication_error", "ANTHROPIC_API_KEY"),
        (anthropic.NotFoundError, 404, "not_found_error", "llm.anthropic.model"),
        (anthropic.BadRequestError, 400, "invalid_request_error", "invalid"),
    ],
)
def test_permanent_errors_are_not_retried(
    make_writer: Any, sleeps: list[float], cls: type[anthropic.APIStatusError], status: int, err_type: str, pattern: str
) -> None:
    writer, rec = make_writer([status_error(cls, status, err_type)])
    with pytest.raises(LLMRequestError, match=pattern) as info:
        writer.write("short", avoid=[])
    assert "req_123" in str(info.value)
    assert len(rec.calls) == 1
    assert sleeps == []


# ------------------------------------------------------------------------ real SDK, mocked HTTP
def _sse(events: list[dict[str, Any]]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def test_end_to_end_through_real_sdk_stream() -> None:
    """Drives the installed SDK's real beta streaming code over a mocked HTTP transport."""
    payload = json.dumps(script_dict("short"))
    captured: dict[str, Any] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured["url"] = str(request.url)
        captured["beta"] = request.headers.get("anthropic-beta")
        captured["body"] = json.loads(request.content)
        events: list[dict[str, Any]] = [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 900, "output_tokens": 1},
                },
            },
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": payload[:50]}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": payload[50:]}},
            {"type": "content_block_stop", "index": 1},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 700}},
            {"type": "message_stop"},
        ]
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=_sse(events))

    client = anthropic.Anthropic(
        api_key="sk-test-key",
        base_url="https://api.anthropic.test",
        max_retries=0,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)),
    )
    cfg = make_cfg()
    script = ScriptWriter(cfg, client=client).write("short", avoid=["old topic"])

    assert script.title == "Octopuses Have Nine Brains #Shorts"
    assert captured["url"] == API_URL
    assert captured["beta"] == "server-side-fallback-2026-07-01"
    body = captured["body"]
    assert body["stream"] is True
    assert body["model"] == cfg.llm.anthropic.model
    assert body["max_tokens"] == cfg.llm.anthropic.max_tokens
    assert body["fallbacks"] == "default"
    assert body["thinking"] == {"type": "adaptive"}
    assert body["output_config"] == {
        "effort": cfg.llm.anthropic.effort,
        "format": {"type": "json_schema", "schema": SCRIPT_SCHEMA},
    }
    assert "betas" not in body  # sent as a header, not in the body
    for banned in ("temperature", "top_p", "top_k", "output_format"):
        assert banned not in body
