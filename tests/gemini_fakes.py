"""Offline stand-ins for the Gemini REST API: a fake ``requests.Session`` and real error bodies.

The error bodies are copied from real Gemini API answers (live checks on 2026-12-15 for
the invalid and missing key, gemini-cli's test fixtures for 404/429/503) unless marked
"illustrative" (shape per Google's API error model, exact text unverified).
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from http import HTTPStatus
from typing import Any

import requests

GEMINI_KEY = "AQ.Ab8RN6-fake-gemini-key-0123456789abcdefABCDEF"
GENERATE_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
LIST_URL = "https://generativelanguage.googleapis.com/v1beta/models"


def make_response(status: int, payload: Any = None, *, text: str | None = None, url: str = "") -> requests.Response:
    """A real :class:`requests.Response` with a JSON (or raw text) body."""
    response = requests.Response()
    response.status_code = status
    response.reason = HTTPStatus(status).phrase if status in HTTPStatus._value2member_map_ else ""
    body = text if text is not None else ("" if payload is None else json.dumps(payload))
    response._content = body.encode("utf-8")
    response.headers["Content-Type"] = "application/json; charset=UTF-8" if text is None else "text/html"
    response.encoding = "utf-8"
    response.url = url
    return response


class FakeSession:
    """Records every request and answers with queued responses (or raises queued exceptions)."""

    def __init__(self, outcomes: list[requests.Response | BaseException] | None = None) -> None:
        self.outcomes = list(outcomes or [])
        self.calls: list[dict[str, Any]] = []

    def _next(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        self.calls.append({"method": method, "url": url, **kwargs})
        if not self.outcomes:
            raise AssertionError(f"unexpected extra request: {method} {url}")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        outcome.url = url
        return outcome

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        return self._next("POST", url, **kwargs)

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        return self._next("GET", url, **kwargs)

    def models(self) -> list[str]:
        """The model of every generateContent call, in order."""
        out = []
        for call in self.calls:
            if call["method"] == "POST":
                out.append(call["url"].rsplit("/", 1)[1].removesuffix(":generateContent"))
        return out


# --------------------------------------------------------------------------- answers
def success(
    script: Mapping[str, Any] | str,
    *,
    model_version: str = "gemini-4-hydrogen",
    finish: str = "STOP",
    thought: bool = True,
) -> dict[str, Any]:
    """A generateContent answer: an (optional) thought part, then the JSON text part."""
    text = script if isinstance(script, str) else json.dumps(script)
    parts: list[dict[str, Any]] = []
    if thought:
        parts.append({"text": "**Choosing a topic**\nI should pick something visual and fresh.", "thought": True})
    parts.append({"text": text, "thoughtSignature": "CiQBVKhc7l3Jq0Zb1R2...opaque"})
    return {
        "candidates": [
            {"content": {"role": "model", "parts": parts}, "finishReason": finish, "index": 0}
        ],
        "usageMetadata": {
            "promptTokenCount": 1412,
            "candidatesTokenCount": 3608,
            "totalTokenCount": 6120,
            "thoughtsTokenCount": 1100,
            "promptTokensDetails": [{"modality": "TEXT", "tokenCount": 1412}],
        },
        "modelVersion": model_version,
        "responseId": "3cJ2aZbOK8Wj1MkPgL6x0Qo",
    }


def finished(finish: str, *, text: str = "", message: str | None = None) -> dict[str, Any]:
    """An answer that stopped with ``finish`` (MAX_TOKENS, SAFETY, RECITATION...)."""
    candidate: dict[str, Any] = {"finishReason": finish, "index": 0}
    if text:
        candidate["content"] = {"role": "model", "parts": [{"text": text}]}
    if message:
        candidate["finishMessage"] = message
    if finish == "SAFETY":
        candidate["safetyRatings"] = [
            {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "probability": "HIGH", "blocked": True}
        ]
    return {
        "candidates": [candidate],
        "usageMetadata": {"promptTokenCount": 1412, "candidatesTokenCount": 32768, "totalTokenCount": 34180},
        "modelVersion": "gemini-4-hydrogen",
        "responseId": "blocked-or-truncated",
    }


def prompt_blocked(reason: str = "PROHIBITED_CONTENT") -> dict[str, Any]:
    """No candidates: the prompt itself was blocked."""
    return {
        "promptFeedback": {"blockReason": reason},
        "usageMetadata": {"promptTokenCount": 1412, "totalTokenCount": 1412},
        "modelVersion": "gemini-4-hydrogen",
        "responseId": "prompt-blocked",
    }


# --------------------------------------------------------------------------- errors
# 400, live check 2026-12-15 with a fake key.
API_KEY_INVALID = {
    "error": {
        "code": 400,
        "message": "API key not valid. Please pass a valid API key.",
        "status": "INVALID_ARGUMENT",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "API_KEY_INVALID",
                "domain": "googleapis.com",
                "metadata": {"service": "generativelanguage.googleapis.com"},
            },
            {
                "@type": "type.googleapis.com/google.rpc.LocalizedMessage",
                "locale": "en-US",
                "message": "API key not valid. Please pass a valid API key.",
            },
        ],
    }
}

# 403, live check 2026-12-15 without a key.
PERMISSION_DENIED = {
    "error": {
        "code": 403,
        "message": "Permission denied on the service.",
        "status": "PERMISSION_DENIED",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "ACCESS_DENIED",
                "domain": "googleapis.com",
                "metadata": {"service": "generativelanguage.googleapis.com"},
            }
        ],
    }
}

# 401, illustrative (reported by users for keys sent the wrong way).
UNAUTHENTICATED = {
    "error": {
        "code": 401,
        "message": "Request had invalid authentication credentials. Expected OAuth 2 access token, login "
        "cookie or other valid authentication credential.",
        "status": "UNAUTHENTICATED",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "ACCESS_TOKEN_TYPE_UNSUPPORTED",
                "metadata": {"service": "generativelanguage.googleapis.com"},
            }
        ],
    }
}

# 404, gemini-cli googleQuotaErrors.test.ts.
NOT_FOUND = {
    "error": {
        "code": 404,
        "message": "models/NOT_FOUND is not found for API version v1beta, or is not supported for "
        "generateContent. Call ListModels to see the list of available models and their supported methods.",
        "status": "NOT_FOUND",
    }
}

# 429 per-minute quota, gemini-cli googleQuotaErrors.test.ts.
PER_MINUTE = {
    "error": {
        "code": 429,
        "message": "You exceeded your current quota, please check your plan and billing details. For more "
        "information on this error, head to: https://ai.google.dev/gemini-api/docs/rate-limits.\n* Quota "
        "exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: "
        "2\nPlease retry in 56.185908122s.",
        "status": "RESOURCE_EXHAUSTED",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [
                    {
                        "quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                        "quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier",
                        "quotaDimensions": {"location": "global", "model": "gemini-4-hydrogen"},
                        "quotaValue": "2",
                    }
                ],
            },
            {
                "@type": "type.googleapis.com/google.rpc.Help",
                "links": [
                    {
                        "description": "Learn more about Gemini API quotas",
                        "url": "https://ai.google.dev/gemini-api/docs/rate-limits",
                    }
                ],
            },
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "56s"},
        ],
    }
}


def per_day(model: str) -> dict[str, Any]:
    """429 daily quota: same shape as PER_MINUTE with a PerDay quotaId (and a short RetryInfo)."""
    return {
        "error": {
            "code": 429,
            "message": "You exceeded your current quota, please check your plan and billing details. For more "
            "information on this error, head to: https://ai.google.dev/gemini-api/docs/rate-limits.\n* Quota "
            "exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, "
            f"limit: 20, model: {model}\nPlease retry in 39.120512s.",
            "status": "RESOURCE_EXHAUSTED",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                    "violations": [
                        {
                            "quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                            "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                            "quotaDimensions": {"location": "global", "model": model},
                            "quotaValue": "20",
                        }
                    ],
                },
                {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "39s"},
            ],
        }
    }


# 429 "limit: 0" (the model has no free quota), gemini-cli googleQuotaErrors.test.ts.
LIMIT_ZERO = {
    "error": {
        "code": 429,
        "message": "You exceeded your current quota, please check your plan and billing details. For more "
        "information on this error, head to: https://ai.google.dev/gemini-api/docs/rate-limits. To monitor "
        "your current usage, head to: https://ai.dev/usage?tab=rate-limit. \n* Quota exceeded for metric: "
        "generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 0\nPlease retry in "
        "59.906331105s.",
        "status": "RESOURCE_EXHAUSTED",
    }
}

# 503, gemini-cli loggers.test.ts.
OVERLOADED = {"error": {"code": 503, "message": "The model is overloaded. Please try again later.", "status": "UNAVAILABLE"}}

# 500, illustrative.
INTERNAL = {
    "error": {
        "code": 500,
        "message": "An internal error has occurred. Please retry or report in "
        "https://developers.generativeai.google/guide/troubleshooting",
        "status": "INTERNAL",
    }
}

# 400 FAILED_PRECONDITION, illustrative (message as quoted in Google's forum threads).
LOCATION = {
    "error": {"code": 400, "message": "User location is not supported for the API use.", "status": "FAILED_PRECONDITION"}
}

# 400 INVALID_ARGUMENT for a rejected schema, illustrative.
SCHEMA_REJECTED = {
    "error": {
        "code": 400,
        "message": "Invalid JSON payload received. Unknown name \"minLength\" at "
        "'generation_config.response_json_schema.properties[0].value': Cannot find field.",
        "status": "INVALID_ARGUMENT",
    }
}

# 400 INVALID_ARGUMENT for an unsupported thinking level, illustrative.
THINKING_REJECTED = {
    "error": {
        "code": 400,
        "message": "Thinking level MEDIUM is not supported for this model.",
        "status": "INVALID_ARGUMENT",
    }
}


def model_entry(name: str, methods: list[str] | None = None) -> dict[str, Any]:
    """One models.list entry, shaped like the live output in Google's cookbook."""
    return {
        "name": f"models/{name}",
        "version": "001",
        "displayName": name,
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "supportedGenerationMethods": methods or ["generateContent", "countTokens", "batchGenerateContent"],
        "temperature": 1,
        "topP": 0.95,
        "topK": 64,
        "maxTemperature": 2,
        "thinking": True,
    }


def model_list(*names: str, embed: list[str] | None = None) -> dict[str, Any]:
    models = [model_entry(name) for name in names]
    models += [model_entry(name, ["embedContent", "countTextTokens"]) for name in embed or []]
    return {"models": models}
