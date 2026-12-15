"""Offline tests for the Gemini provider (ytauto.gemini) and its use by ScriptWriter.

Every HTTP call goes to a fake ``requests.Session`` (tests/gemini_fakes.py) that answers
with realistic generateContent / models.list bodies and real Gemini error bodies.
"""
from __future__ import annotations

import copy
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import requests
from gemini_fakes import (
    API_KEY_INVALID,
    GEMINI_KEY,
    GENERATE_URL,
    INTERNAL,
    LIMIT_ZERO,
    LOCATION,
    NOT_FOUND,
    OVERLOADED,
    PER_MINUTE,
    PERMISSION_DENIED,
    SCHEMA_REJECTED,
    THINKING_REJECTED,
    UNAUTHENTICATED,
    FakeSession,
    finished,
    make_response,
    model_list,
    per_day,
    prompt_blocked,
    success,
)

from ytauto import cli, gemini, llm, pipeline
from ytauto.config import Config, GeminiCfg, Secrets
from ytauto.llm import SCRIPT_SCHEMA, ScriptValidationError, ScriptWriter
from ytauto.models import VideoScript

MODELS = ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"]


# --------------------------------------------------------------------------- helpers
def scene_dicts(n: int, words: int) -> list[dict[str, Any]]:
    out = []
    for i in range(n):
        body = " ".join(f"w{i}x{j}" for j in range(words - 1))
        out.append({"narration": f"{body} end{i}.", "search_terms": ["ocean waves", "night sky"]})
    return out


def script_dict(fmt: str = "short", **overrides: Any) -> dict[str, Any]:
    if fmt == "short":
        base: dict[str, Any] = {
            "topic": "octopus intelligence",
            "title": "Octopuses Have Nine Brains",
            "description": "Octopuses are strange.\n\nHere is why.",
            "tags": ["octopus", "marine biology", "#Animal Facts", "ocean"],
            "thumbnail_text": "Nine Brains?",
            "scenes": scene_dicts(6, 18),
        }
    else:
        base = {
            "topic": "roman concrete",
            "title": "Why Roman Concrete Outlasted Empires",
            "description": "Roman concrete still stands.\n\nScientists think they know why.",
            "tags": ["roman empire", "ancient engineering", "concrete", "history"],
            "thumbnail_text": "2000 Years Strong",
            "scenes": scene_dicts(20, 55),
        }
    base.update(overrides)
    return base


def gemini_cfg(models: list[str] | None = None) -> Config:
    cfg = Config.model_validate({"llm": {"providers": ["gemini"], "gemini": {"models": models or MODELS}}})
    cfg.secrets = Secrets(gemini_api_key=GEMINI_KEY)
    return cfg


def ok(payload: dict[str, Any]) -> requests.Response:
    return make_response(200, payload)


def err(payload: dict[str, Any]) -> requests.Response:
    return make_response(payload["error"]["code"], payload)


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def make_writer(sleeps: list[float]) -> Callable[..., tuple[ScriptWriter, FakeSession]]:
    def factory(
        outcomes: list[requests.Response | BaseException], models: list[str] | None = None
    ) -> tuple[ScriptWriter, FakeSession]:
        session = FakeSession(outcomes)
        writer = ScriptWriter(gemini_cfg(models), session=session, sleep=sleeps.append)  # type: ignore[arg-type]
        return writer, session

    return factory


def user_text(call: dict[str, Any]) -> str:
    return str(call["json"]["contents"][0]["parts"][0]["text"])


def assert_no_key(*texts: str) -> None:
    for text in texts:
        assert GEMINI_KEY not in text
        assert GEMINI_KEY[:20] not in text


# --------------------------------------------------------------------------- schema conversion
def test_schema_conversion_drops_unsupported_keywords_at_every_level() -> None:
    schema: dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "script",
        "type": "object",
        "title": "Script",
        "minProperties": 1,
        "properties": {
            # Property *names* that look like keywords are kept.
            "pattern": {"type": "string", "pattern": "^a+$", "minLength": 1, "maxLength": 9},
            "const": {"const": "x", "description": "kept description"},
            "tags": {
                "type": "array",
                "items": {"type": "string", "maxLength": 30, "format": "hostname"},
                "minItems": 1,
                "maxItems": 15,
                "uniqueItems": True,
            },
            "choice": {"anyOf": [{"type": "string", "minLength": 2}, {"type": "integer", "minimum": 0, "multipleOf": 2}]},
            "pair": {"type": "array", "prefixItems": [{"type": "string", "default": "a"}, {"$ref": "#/$defs/n"}]},
            "map": {"type": "object", "additionalProperties": {"type": "string", "examples": ["x"]}},
            "kind": {"type": "string", "enum": ["a", "b"]},
        },
        "required": ["pattern"],
        "additionalProperties": False,
        "propertyOrdering": ["pattern", "const"],
        "$defs": {"n": {"type": "number", "exclusiveMinimum": 0, "maximum": 10}},
    }
    original = copy.deepcopy(schema)
    out = gemini.to_gemini_schema(schema)
    assert schema == original  # the input is not modified
    assert out == {
        "$id": "script",
        "type": "object",
        "title": "Script",
        "properties": {
            "pattern": {"type": "string"},
            "const": {"description": "kept description"},
            "tags": {"type": "array", "items": {"type": "string", "format": "hostname"}, "minItems": 1, "maxItems": 15},
            "choice": {"anyOf": [{"type": "string"}, {"type": "integer", "minimum": 0}]},
            "pair": {"type": "array", "prefixItems": [{"type": "string"}, {"$ref": "#/$defs/n"}]},
            "map": {"type": "object", "additionalProperties": {"type": "string"}},
            "kind": {"type": "string", "enum": ["a", "b"]},
        },
        "required": ["pattern"],
        "additionalProperties": False,
        "propertyOrdering": ["pattern", "const"],
        "$defs": {"n": {"type": "number", "maximum": 10}},
    }

    def keywords(node: Any, found: set[str]) -> set[str]:
        if isinstance(node, dict):
            for key, value in node.items():
                if key not in ("properties", "$defs"):
                    found.add(key)
                    keywords(value, found)
                else:
                    for sub in value.values():
                        keywords(sub, found)
        elif isinstance(node, list):
            for item in node:
                keywords(item, found)
        return found

    assert keywords(out, set()) <= gemini.SUPPORTED_SCHEMA_KEYWORDS


def test_script_schema_survives_conversion_unchanged() -> None:
    assert gemini.to_gemini_schema(SCRIPT_SCHEMA) == SCRIPT_SCHEMA


@pytest.mark.parametrize(
    ("text", "seconds"), [("56s", 56.0), ("1.5s", 1.5), ("0.539477544s", 0.539477544), ("900ms", 0.9), ("x", None), ("", None)]
)
def test_parse_duration(text: str, seconds: float | None) -> None:
    assert gemini.parse_duration(text) == (pytest.approx(seconds) if seconds is not None else None)


def test_thinking_levels_use_the_sdk_enum_casing() -> None:
    assert gemini.thinking_level("gemini-4-hydrogen", "long") == "MEDIUM"
    assert gemini.thinking_level("gemini-4-hydrogen", "short") == "LOW"
    assert gemini.thinking_level("gemini-3.8-flash", "long") == "LOW"
    assert gemini.thinking_level("gemini-3.5-flash-lite", "short") == "LOW"


# --------------------------------------------------------------------------- success
def test_success_long_request_shape_and_result(
    make_writer: Any, sleeps: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="ytauto")
    writer, session = make_writer([ok(success(script_dict("long", title="Roman Concrete #Shorts Secrets")))])
    script = writer.write("long", avoid=["Why Bees Dance"])

    assert isinstance(script, VideoScript)
    assert script.title == "Roman Concrete Secrets"  # same repairs as with Claude
    assert len(script.scenes) == 20
    assert sleeps == []
    [call] = session.calls
    assert call["method"] == "POST"
    assert call["url"] == GENERATE_URL.format(model="gemini-4-hydrogen")
    assert "key" not in call["url"] and "params" not in call  # the key is never in the URL
    assert call["headers"] == {"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"}
    assert call["timeout"] == (10, 600)

    body = call["json"]
    assert set(body) == {"systemInstruction", "contents", "generationConfig"}
    system = body["systemInstruction"]["parts"][0]["text"]
    assert writer.cfg.channel.niche in system and "first 15 seconds" in system
    assert body["contents"][0]["role"] == "user" and len(body["contents"]) == 1
    assert "- Why Bees Dance" in user_text(call)
    assert body["generationConfig"] == {
        "responseMimeType": "application/json",
        "responseJsonSchema": gemini.to_gemini_schema(SCRIPT_SCHEMA),
        "maxOutputTokens": 32768,
        "thinkingConfig": {"thinkingLevel": "MEDIUM"},
    }
    serialized = json.dumps(body)
    for banned in ("temperature", "topP", "topK", "thinkingBudget", "responseSchema\"", "minLength", "maxLength"):
        assert banned not in serialized

    # modelVersion and token usage are logged; the thought part is not part of the answer.
    assert "modelVersion=gemini-4-hydrogen" in caplog.text
    assert "prompt_tokens=1412" in caplog.text and "thoughts_tokens=1100" in caplog.text
    assert "candidates_tokens=3608" in caplog.text
    assert "Choosing a topic" not in script.model_dump_json()


def test_short_uses_low_thinking_and_other_models_always_low(make_writer: Any) -> None:
    writer, session = make_writer([ok(success(script_dict("short")))])
    assert writer.write("short").title == "Octopuses Have Nine Brains #Shorts"
    assert session.calls[0]["json"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "LOW"}

    writer, session = make_writer([ok(success(script_dict("long")))], models=["gemini-3.8-flash"])
    writer.write("long")
    assert session.calls[0]["json"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "LOW"}


def test_max_output_tokens_comes_from_the_config(make_writer: Any) -> None:
    session = FakeSession([ok(success(script_dict("short")))])
    cfg = gemini_cfg()
    cfg.llm.gemini.max_output_tokens = 12000
    ScriptWriter(cfg, session=session, sleep=lambda s: None).write("short")  # type: ignore[arg-type]
    assert session.calls[0]["json"]["generationConfig"]["maxOutputTokens"] == 12000


def test_gemini_and_claude_paths_give_the_same_validated_script(
    make_writer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = script_dict("short", title="  Octopus   <brains> ", tags=["#Octopus", "octopus", "Ocean Life"])
    data["scenes"].append({"narration": "   ", "search_terms": ["sky"]})

    writer, _ = make_writer([ok(success(data))])
    from_gemini = writer.write("short", avoid=["old"])

    cfg = Config.model_validate({"llm": {"providers": ["anthropic"]}})
    cfg.secrets = Secrets(anthropic_api_key="sk-test-key")
    claude = ScriptWriter(cfg)
    provider = claude.provider("anthropic")
    assert isinstance(provider, llm.AnthropicProvider)
    from anthropic.types.beta import BetaMessage

    message = BetaMessage.model_validate(
        {
            "id": "msg_test", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": json.dumps(data)}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    )

    class Stream:
        def __enter__(self) -> Stream:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def get_final_message(self) -> BetaMessage:
            return message

    monkeypatch.setattr(provider.client.beta.messages, "stream", lambda **kwargs: Stream())
    from_claude = claude.write("short", avoid=["old"])
    assert from_gemini == from_claude
    assert from_gemini.title == "Octopus ‹brains› #Shorts"
    assert from_gemini.tags == ["octopus", "ocean life"]
    assert len(from_gemini.scenes) == 6


def test_json_in_a_code_fence_and_invalid_json_retried_with_a_note(make_writer: Any) -> None:
    writer, session = make_writer(
        [ok(success("not json at all")), ok(success("```json\n" + json.dumps(script_dict("short")) + "\n```"))]
    )
    assert writer.write("short").topic == "octopus intelligence"
    assert session.models() == ["gemini-4-hydrogen", "gemini-4-hydrogen"]  # same model, new attempt
    assert "valid JSON object" in user_text(session.calls[1])


def test_validation_failures_give_up_after_three_attempts(make_writer: Any) -> None:
    bad = ok(success(script_dict("short", scenes=scene_dicts(2, 20))))
    writer, session = make_writer([bad, copy.deepcopy(bad)])
    with pytest.raises(ScriptValidationError, match="Gemini did not produce a usable short script"):
        writer.write("short")
    assert len(session.calls) == 2


# --------------------------------------------------------------------------- finish reasons
def test_max_tokens_moves_on_to_the_next_model(make_writer: Any, caplog: pytest.LogCaptureFixture) -> None:
    writer, session = make_writer(
        [ok(finished("MAX_TOKENS", text='{"topic": "unfinis')), ok(success(script_dict("short")))]
    )
    assert writer.write("short").topic == "octopus intelligence"
    assert session.models() == ["gemini-4-hydrogen", "gemini-3.8-flash"]
    assert "cut off (finishReason MAX_TOKENS; maxOutputTokens=32768" in caplog.text
    # Truncation is about this request: the next request starts with the first model again.
    session.outcomes.append(ok(success(script_dict("short"))))
    writer.write("short")
    assert session.models()[-1] == "gemini-4-hydrogen"


@pytest.mark.parametrize(
    ("blocked", "note"),
    [
        (finished("SAFETY"), "blocked by the safety filter"),
        (prompt_blocked("PROHIBITED_CONTENT"), "blocked by the safety filter"),
        (finished("RECITATION"), "in your own words"),
        (finished("OTHER", message="Unexpected stop."), "blocked by the safety filter"),
        (finished("MALFORMED_RESPONSE"), "ended unexpectedly (MALFORMED_RESPONSE)"),
    ],
)
def test_blocked_answer_is_asked_again_with_a_note(make_writer: Any, blocked: dict[str, Any], note: str) -> None:
    writer, session = make_writer([ok(blocked), ok(success(script_dict("short")))])
    assert writer.write("short").topic == "octopus intelligence"
    assert session.models() == ["gemini-4-hydrogen", "gemini-4-hydrogen"]
    assert note not in user_text(session.calls[0])
    assert note in user_text(session.calls[1])
    assert "previous attempt was rejected" in user_text(session.calls[1])


def test_blocked_twice_moves_on_then_every_model_fails(make_writer: Any) -> None:
    outcomes = [ok(finished("SAFETY")), ok(prompt_blocked("SAFETY"))] * 3
    writer, session = make_writer(outcomes)
    with pytest.raises(gemini.GeminiModelsFailed) as info:
        writer.write("short")
    assert not isinstance(info.value, gemini.GeminiQuotaExhausted)
    assert session.models() == [MODELS[0]] * 2 + [MODELS[1]] * 2 + [MODELS[2]] * 2
    message = str(info.value)
    for model in MODELS:
        assert f"{model}: the answer was blocked" in message
    assert info.value.user_facing


# --------------------------------------------------------------------------- quota
def test_daily_quota_falls_through_all_models_then_fails_cleanly(
    make_writer: Any, sleeps: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    writer, session = make_writer([err(per_day(m)) for m in MODELS])
    with pytest.raises(gemini.GeminiQuotaExhausted) as info:
        writer.write("long")
    assert session.models() == MODELS
    assert sleeps == []  # PerDay wins over the short RetryInfo: no waiting
    message = str(info.value)
    assert message.startswith("Gemini's free daily quota is used up for every configured model")
    assert "GenerateRequestsPerDayPerProjectPerModel-FreeTier" in message
    assert "next scheduled run" in message and "Do not enable billing" in message
    assert set(info.value.reasons) == set(MODELS)
    assert info.value.__cause__ is None and info.value.user_facing
    assert "the free quota of every configured model is used up" in caplog.text
    # The used-up models are remembered: a second request in the same run sends nothing.
    with pytest.raises(gemini.GeminiQuotaExhausted):
        writer.write("short")
    assert len(session.calls) == 3


def test_daily_quota_on_first_model_uses_the_next_one(make_writer: Any) -> None:
    writer, session = make_writer(
        [err(per_day(MODELS[0])), ok(success(script_dict("short"), model_version="gemini-3.8-flash"))]
    )
    assert writer.write("short").topic == "octopus intelligence"
    session.outcomes.append(ok(success(script_dict("short"), model_version="gemini-3.8-flash")))
    writer.write("short")
    assert session.models() == [MODELS[0], MODELS[1], MODELS[1]]  # the used-up model is skipped


def test_limit_zero_means_no_free_quota_for_that_model(make_writer: Any, sleeps: list[float]) -> None:
    writer, session = make_writer([err(LIMIT_ZERO), ok(success(script_dict("short")))])
    writer.write("short")
    assert session.models() == MODELS[:2]
    assert sleeps == []


def test_per_minute_quota_waits_for_retry_delay_and_retries_same_model(
    make_writer: Any, sleeps: list[float]
) -> None:
    writer, session = make_writer([err(PER_MINUTE), ok(success(script_dict("short")))])
    writer.write("short")
    assert session.models() == [MODELS[0], MODELS[0]]
    assert sleeps == [57.0]  # RetryInfo "56s" + 1 s


@pytest.mark.parametrize(("delay", "expected"), [("1.5s", 2.5), ("120s", 91.0)])
def test_per_minute_delay_is_parsed_and_capped(
    make_writer: Any, sleeps: list[float], delay: str, expected: float
) -> None:
    body = copy.deepcopy(PER_MINUTE)
    body["error"]["details"][2]["retryDelay"] = delay
    writer, _ = make_writer([err(body), ok(success(script_dict("short")))])
    writer.write("short")
    assert sleeps == [pytest.approx(expected)]


def test_per_minute_quota_is_bounded_then_next_model(make_writer: Any, sleeps: list[float]) -> None:
    writer, session = make_writer([err(PER_MINUTE)] * 3 + [ok(success(script_dict("short")))])
    writer.write("short")
    assert session.models() == [MODELS[0]] * 3 + [MODELS[1]]
    assert sleeps == [57.0] * gemini.QUOTA_RETRIES


def test_rate_limit_without_details_uses_the_message_delay(make_writer: Any, sleeps: list[float]) -> None:
    body = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Resource exhausted. Please retry in 12s."}}
    writer, _ = make_writer([err(body), ok(success(script_dict("short")))])
    writer.write("short")
    assert sleeps == [13.0]


# --------------------------------------------------------------------------- server and network errors
def test_server_errors_back_off_then_succeed(make_writer: Any, sleeps: list[float]) -> None:
    writer, session = make_writer([err(OVERLOADED), err(INTERNAL), ok(success(script_dict("short")))])
    writer.write("short")
    assert session.models() == [MODELS[0]] * 3
    assert sleeps == [2.0, 4.0]


def test_server_errors_exhausted_move_to_next_model(make_writer: Any, sleeps: list[float]) -> None:
    html_502 = make_response(502, text="<html><body>502 Bad Gateway</body></html>")
    outcomes: list[Any] = [err(OVERLOADED), html_502, requests.ConnectionError("connection reset by peer"), err(INTERNAL)]
    writer, session = make_writer([*outcomes, ok(success(script_dict("short")))])
    writer.write("short")
    assert session.models() == [MODELS[0]] * 4 + [MODELS[1]]
    assert sleeps == [2.0, 4.0, 8.0]


def test_read_timeout_moves_on_at_once(make_writer: Any, sleeps: list[float]) -> None:
    writer, session = make_writer([requests.ReadTimeout("read timed out"), ok(success(script_dict("short")))])
    writer.write("short")
    assert session.models() == MODELS[:2]
    assert sleeps == []


def test_not_found_moves_on_and_mentions_retired_model(make_writer: Any, caplog: pytest.LogCaptureFixture) -> None:
    writer, session = make_writer([err(NOT_FOUND), ok(success(script_dict("short")))])
    writer.write("short")
    assert session.models() == MODELS[:2]
    assert "may be retired" in caplog.text and "llm.gemini.models" in caplog.text
    session.outcomes.append(ok(success(script_dict("short"))))
    writer.write("short")
    assert session.models()[-1] == MODELS[1]  # the unknown model is not asked again


def test_other_invalid_argument_includes_googles_message(make_writer: Any) -> None:
    writer, session = make_writer([err(SCHEMA_REJECTED)] * 3)
    with pytest.raises(gemini.GeminiModelsFailed) as info:
        writer.write("short")
    assert session.models() == MODELS
    assert 'Unknown name "minLength"' in str(info.value)
    assert "HTTP 400 INVALID_ARGUMENT" in str(info.value)


def test_rejected_thinking_level_is_retried_without_it(make_writer: Any) -> None:
    writer, session = make_writer([err(THINKING_REJECTED), ok(success(script_dict("long")))])
    writer.write("long")
    assert session.models() == [MODELS[0], MODELS[0]]
    assert session.calls[0]["json"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "MEDIUM"}
    assert "thinkingConfig" not in session.calls[1]["json"]["generationConfig"]


# --------------------------------------------------------------------------- fatal errors
@pytest.mark.parametrize("body", [API_KEY_INVALID, PERMISSION_DENIED, UNAUTHENTICATED])
def test_key_problems_stop_at_once_with_the_fix(make_writer: Any, sleeps: list[float], body: dict[str, Any]) -> None:
    writer, session = make_writer([err(body)])
    with pytest.raises(gemini.GeminiAuthError) as info:
        writer.write("short")
    assert len(session.calls) == 1 and sleeps == []
    message = str(info.value)
    assert "Google rejected the Gemini API key" in message
    assert "https://aistudio.google.com/apikey" in message and "GEMINI_API_KEY" in message
    assert "Do not enable billing" in message
    assert body["error"]["message"][:30] in message
    with pytest.raises(gemini.GeminiAuthError):
        writer.write("short")
    assert len(session.calls) == 1  # no further requests once the key is known to be bad


def test_failed_precondition_stops_at_once(make_writer: Any) -> None:
    writer, session = make_writer([err(LOCATION)])
    with pytest.raises(gemini.GeminiLocationError, match="User location is not supported") as info:
        writer.write("short")
    assert len(session.calls) == 1
    assert "Do not enable billing" in str(info.value)


# --------------------------------------------------------------------------- secrets
def test_the_key_never_appears_in_logs_or_errors(make_writer: Any, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    leaky = requests.ConnectionError(f"proxy said: bad header x-goog-api-key={GEMINI_KEY}")
    echo = {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": f"Bad value {GEMINI_KEY} in request"}}
    outcomes: list[Any] = [
        leaky, err(OVERLOADED), err(OVERLOADED), err(OVERLOADED),  # model 1: transient x4
        err(echo),  # model 2: invalid argument that echoes the key
        err(API_KEY_INVALID),  # model 3: key rejected
    ]
    writer, _ = make_writer(outcomes)
    with pytest.raises(gemini.GeminiAuthError) as info:
        writer.write("short")
    exc = info.value
    assert_no_key(str(exc), repr(exc), "".join(getattr(exc, "__notes__", [])), caplog.text)
    assert "[REDACTED]" in caplog.text


def test_all_models_failed_message_has_no_key(make_writer: Any) -> None:
    echo = {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": f"key {GEMINI_KEY} looks odd"}}
    writer, _ = make_writer([err(echo)] * 3)
    with pytest.raises(gemini.GeminiModelsFailed) as info:
        writer.write("short")
    assert_no_key(str(info.value))
    assert "[REDACTED]" in str(info.value)


def test_provider_requires_a_key() -> None:
    with pytest.raises(ValueError):
        gemini.GeminiProvider("  ", GeminiCfg())


# --------------------------------------------------------------------------- providers
def test_providers_are_used_only_with_a_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path / "none"))
    cfg = Config()
    cfg.secrets = Secrets(gemini_api_key=GEMINI_KEY)
    assert [p.name for p in ScriptWriter(cfg).providers] == ["gemini"]
    cfg.secrets = Secrets(gemini_api_key=GEMINI_KEY, anthropic_api_key="sk-test")
    assert [p.name for p in ScriptWriter(cfg).providers] == ["gemini"]  # paid Claude is opt-in
    cfg = Config.model_validate({"llm": {"providers": ["gemini", "anthropic"]}})
    cfg.secrets = Secrets(gemini_api_key=GEMINI_KEY, anthropic_api_key="sk-test")
    assert [p.name for p in ScriptWriter(cfg).providers] == ["gemini", "anthropic"]
    cfg = Config.model_validate({"llm": {"providers": ["anthropic", "gemini"]}})
    cfg.secrets = Secrets(gemini_api_key=GEMINI_KEY, anthropic_api_key="sk-test")
    assert [p.label for p in ScriptWriter(cfg).providers] == ["Claude", "Gemini"]


class FakeProvider:
    def __init__(self, name: str, label: str, outcome: Any) -> None:
        self.name, self.label, self.outcome, self.calls = name, label, outcome, 0
        self.paid = name == "anthropic"

    def describe(self) -> str:
        return self.label

    def generate(self, request: llm.LLMRequest) -> llm.LLMResponse:
        self.calls += 1
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return llm.LLMResponse(texts=[json.dumps(self.outcome)], provider=self.label, model="m")


def test_falls_back_to_the_next_provider(caplog: pytest.LogCaptureFixture) -> None:
    first = FakeProvider("gemini", "Gemini", gemini.GeminiQuotaExhausted("quota used up", {}))
    second = FakeProvider("anthropic", "Claude", script_dict("short"))
    writer = ScriptWriter(Config(), providers=[first, second])
    assert writer.write("short").topic == "octopus intelligence"
    assert (first.calls, second.calls) == (1, 1)
    assert "Gemini could not write the script (GeminiQuotaExhausted: quota used up); falling back to Claude" in caplog.text


def test_every_provider_failing_lists_each_error() -> None:
    first = FakeProvider("gemini", "Gemini", gemini.GeminiQuotaExhausted("quota used up", {}))
    second = FakeProvider("anthropic", "Claude", llm.LLMRequestError("Claude rejected the API key"))
    writer = ScriptWriter(Config(), providers=[first, second])
    with pytest.raises(llm.LLMProvidersFailed) as info:
        writer.write("short")
    message = str(info.value)
    assert "Gemini: GeminiQuotaExhausted: quota used up" in message
    assert "Claude: LLMRequestError: Claude rejected the API key" in message
    assert not info.value.user_facing  # the Claude error is not one of the self-explaining ones


# --------------------------------------------------------------------------- models.list (ytauto check)
def test_check_models_lists_with_the_header_and_follows_pages() -> None:
    page1 = model_list("gemini-4-hydrogen", "gemma-4-31b-it", embed=["gemini-embedding-001"])
    page1["nextPageToken"] = "token-2"
    session = FakeSession([ok(page1), ok(model_list("gemini-3.5-flash-lite"))])
    found = gemini.check_models(GEMINI_KEY, MODELS, session=session)  # type: ignore[arg-type]
    assert found.available == ["gemini-4-hydrogen", "gemini-3.5-flash-lite"]
    assert found.missing == ["gemini-3.8-flash"]
    assert "gemini-embedding-001" not in found.offered  # no generateContent
    first, second = session.calls
    assert first["url"] == "https://generativelanguage.googleapis.com/v1beta/models"
    assert first["params"] == {"pageSize": 1000}
    assert second["params"] == {"pageSize": 1000, "pageToken": "token-2"}
    assert first["headers"] == {"x-goog-api-key": GEMINI_KEY}


@pytest.mark.parametrize(
    ("outcome", "error"),
    [
        (err(API_KEY_INVALID), gemini.GeminiAuthError),
        (err(PERMISSION_DENIED), gemini.GeminiAuthError),
        (err(LOCATION), gemini.GeminiLocationError),
        (err(OVERLOADED), gemini.GeminiError),
        (requests.ConnectionError(f"failed for {GEMINI_KEY}"), gemini.GeminiError),
    ],
)
def test_check_models_errors(outcome: Any, error: type[Exception]) -> None:
    with pytest.raises(error) as info:
        gemini.check_models(GEMINI_KEY, MODELS, session=FakeSession([outcome]))  # type: ignore[arg-type]
    assert_no_key(str(info.value))


# --------------------------------------------------------------------------- pipeline and CLI
def test_quota_exhausted_run_fails_cleanly_without_traceback(
    cfg: Config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="ytauto")
    session = FakeSession([err(per_day(m)) for m in MODELS])
    monkeypatch.setattr(gemini.requests, "Session", lambda: session)
    cfg.llm = Config.model_validate({"llm": {"providers": ["gemini"]}}).llm
    cfg.secrets = Secrets(gemini_api_key=GEMINI_KEY)
    with pytest.raises(gemini.GeminiQuotaExhausted):
        pipeline.run("short", cfg, dry_run=True)
    failed = [r for r in caplog.records if r.getMessage().startswith("Run ") and " failed after " in r.getMessage()]
    assert len(failed) == 1 and not failed[0].exc_info
    assert "Traceback" not in caplog.text
    assert_no_key(caplog.text)


def test_cli_run_reports_the_used_up_quota_in_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path / "none"))
    monkeypatch.setenv("GEMINI_API_KEY", GEMINI_KEY)
    session = FakeSession([err(per_day(m)) for m in MODELS])
    monkeypatch.setattr(gemini.requests, "Session", lambda: session)
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: out\nhistory_path: data/history.json\n", encoding="utf-8")
    assert cli.main(["run", "--format", "short", "--dry-run", "--config", str(config)]) == cli.EXIT_FAILURE
    err_text = capsys.readouterr().err
    assert "ERROR: the short run failed: GeminiQuotaExhausted: Gemini's free daily quota is used up" in err_text
    assert "Traceback" not in err_text
    assert_no_key(err_text)


# --------------------------------------------------------------------------- paid fallback (opt-in)
def gemini_then_claude(outcomes: list[Any], claude: FakeProvider) -> tuple[ScriptWriter, FakeSession]:
    """Claude listed after Gemini (the user opted into the paid fallback)."""
    session = FakeSession(outcomes)
    provider = gemini.GeminiProvider(GEMINI_KEY, GeminiCfg(models=MODELS), session=session, sleep=lambda s: None)  # type: ignore[arg-type]
    return ScriptWriter(gemini_cfg(), providers=[provider, claude]), session


@pytest.mark.parametrize(
    ("outcomes", "error"),
    [
        ([err(API_KEY_INVALID)], gemini.GeminiAuthError),
        ([err(LOCATION)], gemini.GeminiLocationError),
        ([err(LIMIT_ZERO)] * 3, gemini.GeminiNoFreeQuota),
    ],
)
def test_paid_claude_never_covers_a_gemini_problem_that_needs_fixing(
    outcomes: list[Any], error: type[Exception], caplog: pytest.LogCaptureFixture
) -> None:
    claude = FakeProvider("anthropic", "Claude", script_dict("short"))
    writer, _ = gemini_then_claude(outcomes, claude)
    for _ in range(3):  # three scheduled runs: none of them is billed
        with pytest.raises(error):
            writer.write("short")
    assert claude.calls == 0
    assert writer.answers == [] and writer.paid_answers == 0
    assert "Not falling back to Claude, which is paid" in caplog.text
    assert "falling back to Claude." not in caplog.text


def test_opted_in_claude_still_covers_a_used_up_daily_quota_and_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    claude = FakeProvider("anthropic", "Claude", script_dict("short"))
    writer, _ = gemini_then_claude([err(per_day(m)) for m in MODELS], claude)
    writer.write("short")
    assert claude.calls == 1
    assert writer.answers == [llm.ScriptAnswer(provider="Claude", model="m", paid=True)]
    assert writer.answers[-1].describe() == "Claude (m), PAID"
    assert "falling back to Claude." in caplog.text
    assert "This answer was written by Claude (m), PAID: it costs money" in caplog.text
    # scripts/kurulum.py finds a paid test run by this line in run.log (PAID_SCRIPT_LOG_MARKER).
    assert "Script ready (Claude, m)" in caplog.text


def test_free_answers_are_recorded(make_writer: Any) -> None:
    writer, _ = make_writer([ok(success(script_dict("short"), model_version="gemini-4-hydrogen-001"))])
    writer.write("short")
    assert writer.answers == [llm.ScriptAnswer(provider="Gemini", model="gemini-4-hydrogen-001", paid=False)]
    assert writer.answers[0].describe() == "Gemini (gemini-4-hydrogen-001), free"


# --------------------------------------------------------------------------- the key itself
@pytest.mark.parametrize(
    "pasted",
    [
        f"{GEMINI_KEY[:20]}\n{GEMINI_KEY[20:]}",  # a line break in the middle (multi-line secret box)
        f" {GEMINI_KEY}\r\n",
        f"{GEMINI_KEY[:10]}​{GEMINI_KEY[10:]}",  # zero-width space (kept by str.strip)
        f"﻿{GEMINI_KEY}\t",
    ],
)
def test_whitespace_and_invisible_characters_are_removed_from_the_key(pasted: str) -> None:
    session = FakeSession([ok(success(script_dict("short")))])
    provider = gemini.GeminiProvider(pasted, GeminiCfg(models=MODELS), session=session)  # type: ignore[arg-type]
    writer = ScriptWriter(gemini_cfg(), providers=[provider])
    writer.write("short")
    assert session.calls[0]["headers"]["x-goog-api-key"] == GEMINI_KEY
    listing = FakeSession([ok(model_list(*MODELS))])
    gemini.check_models(pasted, MODELS, session=listing)  # type: ignore[arg-type]
    assert listing.calls[0]["headers"] == {"x-goog-api-key": GEMINI_KEY}


def test_secrets_from_env_remove_line_breaks_and_invisible_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", f"{GEMINI_KEY[:20]}\n{GEMINI_KEY[20:]}​\n")
    monkeypatch.setenv("PEXELS_API_KEY", "​\n")
    secrets = Secrets.from_env()
    assert secrets.gemini_api_key == GEMINI_KEY
    assert secrets.pexels_api_key is None  # nothing visible left: unset


@pytest.mark.parametrize("bad", ["é", "§", "–", "\U0001f511"])
def test_a_key_with_impossible_characters_fails_cleanly_without_the_value(
    bad: str, caplog: pytest.LogCaptureFixture
) -> None:
    key = f"{GEMINI_KEY[:12]}{bad}{GEMINI_KEY[12:]}"
    with pytest.raises(gemini.GeminiAuthError) as info:
        gemini.GeminiProvider(key, GeminiCfg())
    message = str(info.value)
    assert "contains characters that cannot be part of a key" in message
    assert GEMINI_KEY[:12] not in message and GEMINI_KEY[12:] not in message
    with pytest.raises(gemini.GeminiAuthError):
        gemini.list_models(key, session=FakeSession([]))  # type: ignore[arg-type]
    cfg = gemini_cfg()
    cfg.secrets = Secrets(gemini_api_key=key)
    with pytest.raises(gemini.GeminiAuthError):
        ScriptWriter(cfg)  # before any request: no traceback-only UnicodeEncodeError
    assert info.value.user_facing and info.value.blocks_paid_fallback


def test_a_header_error_never_shows_the_key(make_writer: Any, caplog: pytest.LogCaptureFixture) -> None:
    # requests quotes the header value (the key, with \n escaped) in InvalidHeader's message.
    leaked = requests.exceptions.InvalidHeader(
        "Invalid leading whitespace, reserved character(s), or return character(s) in header value: "
        + repr(f"{GEMINI_KEY[:20]}\n{GEMINI_KEY[20:]}")
    )
    writer, session = make_writer([leaked])
    with pytest.raises(gemini.GeminiAuthError) as info:
        writer.write("short")
    assert len(session.calls) == 1  # not retried 4 times on 3 models
    assert_no_key(str(info.value), caplog.text)
    assert GEMINI_KEY[20:] not in str(info.value) + caplog.text
    with pytest.raises(gemini.GeminiAuthError) as listing:
        gemini.list_models(GEMINI_KEY, session=FakeSession([leaked]))  # type: ignore[arg-type]
    assert GEMINI_KEY[20:] not in str(listing.value)


def test_redact_hides_the_repr_and_the_lines_of_a_secret() -> None:
    secret = "AIzaSyFAKEfirstpart\nsecondpartXYZ0123456789"
    text = f"value: {secret!r} / raw: {secret} / line: secondpartXYZ0123456789"
    hidden = gemini.redact(text, secret)
    assert "AIzaSyFAKEfirstpart" not in hidden and "secondpartXYZ0123456789" not in hidden
    assert hidden.count("[REDACTED]") >= 3
    # A zero-width space is not whitespace: only the repr() form ('\\u200b') hides it.
    invisible = "AIzaSyFAKEbefore\u200bafterZERO0123456789"
    shown = gemini.redact(f"InvalidHeader('x-goog-api-key', {invisible!r})", invisible)
    assert "AIzaSyFAKEbefore" not in shown and "afterZERO0123456789" not in shown
    assert "[REDACTED]" in shown


# --------------------------------------------------------------------------- time limit
class SlowWorld:
    """A fake clock: every request takes ``seconds``; sleeping advances the clock too."""

    def __init__(self, seconds: float, answer: Callable[[], requests.Response]) -> None:
        self.now = 0.0
        self.seconds = seconds
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        self.calls.append({"url": url, **kwargs})
        read_timeout = kwargs["timeout"][1]
        if self.seconds >= read_timeout:
            self.now += read_timeout
            raise requests.ReadTimeout("read timed out")
        self.now += self.seconds
        return self.answer()

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def clock(self) -> float:
        return self.now


def slow_writer(world: SlowWorld) -> ScriptWriter:
    provider = gemini.GeminiProvider(
        GEMINI_KEY, GeminiCfg(models=MODELS), session=world, sleep=world.sleep, clock=world.clock  # type: ignore[arg-type]
    )
    return ScriptWriter(gemini_cfg(), providers=[provider])


DEADLINE_504 = {"error": {"code": 504, "message": "Deadline expired before operation could complete.", "status": "DEADLINE_EXCEEDED"}}


def test_slow_server_errors_are_not_retried_on_the_same_model() -> None:
    world = SlowWorld(590, lambda: err(DEADLINE_504))
    with pytest.raises(gemini.GeminiModelsFailed) as info:
        slow_writer(world).write("long")
    # One try per model instead of 4 x 3 tries of ~10 minutes each (about 2 hours).
    assert [c["url"].rsplit("/", 1)[1] for c in world.calls] == [f"{m}:generateContent" for m in MODELS]
    assert world.now <= gemini.GENERATE_DEADLINE_SECONDS  # the third model only gets what is left
    assert "not retried on this model" in str(info.value)


def test_one_script_request_never_takes_longer_than_the_deadline() -> None:
    # Every request waits until its read timeout runs out.
    world = SlowWorld(10_000, lambda: ok(success(script_dict("long"))))
    with pytest.raises(gemini.GeminiModelsFailed) as info:
        slow_writer(world).write("long")
    assert world.now <= gemini.GENERATE_DEADLINE_SECONDS
    assert world.calls[0]["timeout"] == (10, 600)
    assert world.calls[-1]["timeout"][1] < 600  # the last request only gets the time that is left
    assert f"did not finish the script within {gemini.GENERATE_DEADLINE_SECONDS / 60:.0f} minutes" in str(info.value)
    assert info.value.user_facing


def test_waits_stop_at_the_deadline() -> None:
    # Fast 503s that never end: backoff and next models, but never past the deadline.
    clock = SlowWorld(200, lambda: err(OVERLOADED))
    with pytest.raises(gemini.GeminiModelsFailed):
        slow_writer(clock).write("long")
    assert clock.now <= gemini.GENERATE_DEADLINE_SECONDS


def test_a_slow_but_successful_answer_is_fine() -> None:
    world = SlowWorld(480, lambda: ok(success(script_dict("long"))))
    assert slow_writer(world).write("long").topic == "roman concrete"
    assert len(world.calls) == 1


# --------------------------------------------------------------------------- no free quota at all
def test_limit_zero_on_every_model_says_waiting_will_not_help(
    make_writer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    writer, session = make_writer([err(LIMIT_ZERO)] * 3)
    with pytest.raises(gemini.GeminiNoFreeQuota) as info:
        writer.write("short")
    assert session.models() == MODELS
    message = str(info.value)
    assert not isinstance(info.value, gemini.GeminiQuotaExhausted)
    assert "waiting will not help" in message and "NEW project" in message
    assert "resets at midnight" not in message and "Nothing is broken" not in message
    assert "Do not enable billing" in message and gemini.KEY_PAGE_URL in message
    assert info.value.user_facing and info.value.blocks_paid_fallback
    assert "Waiting does not help" in caplog.text


def test_daily_quota_with_some_limit_zero_models_still_resets(make_writer: Any) -> None:
    writer, _ = make_writer([err(per_day(MODELS[0])), err(LIMIT_ZERO), err(per_day(MODELS[2]))])
    with pytest.raises(gemini.GeminiQuotaExhausted) as info:
        writer.write("short")
    message = str(info.value)
    assert "resets at midnight Pacific time" in message
    assert f"Google gives {MODELS[1]} no free quota at all ('limit: 0')" in message
    assert not info.value.blocks_paid_fallback
