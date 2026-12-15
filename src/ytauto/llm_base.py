"""Types shared by the script writer (:mod:`ytauto.llm`) and its LLM providers.

A provider (Gemini in :mod:`ytauto.gemini`, Claude in :mod:`ytauto.llm`) turns one
:class:`LLMRequest` into the raw text of an answer (:class:`LLMResponse`). Everything
else - prompts, JSON parsing, validation, repairs and retries with notes - lives in
:class:`ytauto.llm.ScriptWriter` and is the same for every provider.

Error model (all subclasses of :class:`ScriptError`):

* :class:`MissingApiKeyError` - no provider in ``llm.providers`` has a key.
* :class:`ScriptRefused` - the model declined (Claude ``refusal``; Gemini safety block).
* :class:`ScriptTruncated` - the answer was cut off before the JSON was complete.
* :class:`LLMRequestError` - API or network failure that survived the retries
  (Gemini's own subclasses are in :mod:`ytauto.gemini`).
* :class:`ScriptValidationError` - no usable script after the allowed attempts.

An error with ``blocks_paid_fallback`` (e.g. Gemini rejected the key) is never handed to
a paid provider: the user has to fix it.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from .models import Format

MAX_ATTEMPTS = 3  # total generation attempts when the output fails validation


# --- errors ---------------------------------------------------------------------------
class ScriptError(RuntimeError):
    """Base class for every failure of :class:`ytauto.llm.ScriptWriter`."""

    # True when the message alone tells the user what happened and what to do; the
    # pipeline then logs it without a traceback.
    user_facing: bool = False
    # True for failures that need the user's attention and will not go away by themselves
    # (a rejected key, no free quota at all, Google refusing the region). A paid provider
    # never stands in for them: it would quietly bill every video until someone noticed.
    blocks_paid_fallback: bool = False


class MissingApiKeyError(ScriptError):
    """No provider listed in ``llm.providers`` has credentials."""

    user_facing = True


class ScriptRefused(ScriptError):
    """The model declined the request (Claude ``refusal``, Gemini safety block)."""

    def __init__(self, message: str, *, category: str | None = None, explanation: str | None = None) -> None:
        super().__init__(message)
        self.category = category
        self.explanation = explanation


class ScriptTruncated(ScriptError):
    """The response was cut off (token limit or context window) before the JSON was complete."""


class LLMRequestError(ScriptError):
    """The LLM API request failed (authentication, bad request, network, overload, quota...)."""


class ScriptValidationError(ScriptError):
    """The model did not produce a usable script within the allowed attempts."""


class LLMProvidersFailed(LLMRequestError):
    """Every configured provider failed; ``errors`` holds each provider's error, in order."""

    def __init__(self, message: str, errors: Sequence[tuple[str, ScriptError]]) -> None:
        super().__init__(message)
        self.errors = list(errors)
        self.user_facing = bool(self.errors) and all(error.user_facing for _, error in self.errors)


class ScriptProblem(Exception):
    """A defect in one generated script that a fresh attempt may fix.

    ``note`` is added to the next attempt's prompt. Providers raise it too, for answers
    that ended in an unexpected way.
    """

    def __init__(self, kind: str, message: str, note: str, *, max_retries: int = MAX_ATTEMPTS - 1) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.note = note
        self.max_retries = max_retries


# --- request / response ----------------------------------------------------------------
@dataclass(frozen=True)
class LLMRequest:
    """One script request, independent of the provider.

    ``user`` builds the user prompt; its argument lists extra notes a provider wants to
    add when it asks again on its own (for example after a safety block).
    """

    fmt: Format
    system: str
    user: Callable[[Sequence[str]], str]
    schema: dict[str, Any]


@dataclass(frozen=True)
class LLMResponse:
    """The raw answer: texts that may hold the JSON, most likely first."""

    texts: list[str]
    provider: str  # display name, e.g. "Gemini"
    model: str  # the model that answered


class LLMProvider(Protocol):
    """What :class:`ytauto.llm.ScriptWriter` needs from a provider."""

    name: str  # config name: "gemini" | "anthropic"
    label: str  # display name: "Gemini" | "Claude"
    paid: bool  # whether answers cost money (Claude) or not (Gemini's free tier)

    def describe(self) -> str:
        """Short description for logs, e.g. ``"Gemini (gemini-4-hydrogen, gemini-3.8-flash)"``."""
        ...

    def generate(self, request: LLMRequest) -> LLMResponse:
        """Answer ``request`` or raise a :class:`ScriptError` (or :class:`ScriptProblem`)."""
        ...
