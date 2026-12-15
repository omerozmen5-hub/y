"""Configuration: non-secret settings from config.yaml, secrets from environment."""
from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

StockProvider = Literal["pixabay", "pexels"]
# Environment variable that holds each stock footage provider's API key.
STOCK_KEY_ENV: dict[StockProvider, str] = {"pixabay": "PIXABAY_API_KEY", "pexels": "PEXELS_API_KEY"}

LlmProvider = Literal["gemini", "anthropic"]
# Environment variable that holds each script-writing provider's API key.
LLM_KEY_ENV: dict[LlmProvider, str] = {"gemini": "GEMINI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}
# Gemini models tried in this order; each one has its own free daily quota.
DEFAULT_GEMINI_MODELS: tuple[str, ...] = ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite")
# A Gemini model id as it appears in the request path (".../models/{id}:generateContent").
_GEMINI_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# Keys of the old flat ``llm`` section (Claude only), now read as ``llm.anthropic``.
_LEGACY_LLM_KEYS = ("model", "effort", "max_tokens")
# Non-streaming generateContent calls return at most this many tokens on Gemini 4
# (Google's cookbook); a larger maxOutputTokens cannot make an answer longer.
MAX_GEMINI_OUTPUT_TOKENS = 32768


class ChannelCfg(BaseModel):
    niche: str = "fascinating science and history facts"
    audience: str = "curious adults"
    style: str = "engaging documentary narrator, clear and conversational"
    language: str = "en"
    category_id: str = "27"  # 27 = Education
    privacy_status: Literal["public", "private", "unlisted"] = "public"
    default_hashtags: list[str] = Field(default_factory=lambda: ["#facts", "#education"])


def _as_name_list(value: Any) -> Any:
    """Accept a single name and any letter case: ``Gemini`` -> ``["gemini"]``."""
    if isinstance(value, str):
        value = [value]
    if isinstance(value, (list, tuple)):
        return [item.strip().lower() if isinstance(item, str) else item for item in value]
    return value


class GeminiCfg(BaseModel):
    """Google Gemini API (free tier): the default script writer."""

    # Tried in order; a model whose free daily quota is used up (or that no longer
    # exists) is skipped for the rest of the run.
    models: list[str] = Field(default_factory=lambda: list(DEFAULT_GEMINI_MODELS), min_length=1)
    # Upper bound for one response; thinking tokens count towards it. 32768 is also the
    # most Gemini 4 returns to a non-streaming request (the kind ytauto makes).
    max_output_tokens: int = Field(default=32768, ge=1024, le=MAX_GEMINI_OUTPUT_TOKENS)

    @field_validator("models", mode="before")
    @classmethod
    def _normalize_models(cls, value: Any) -> Any:
        """Accept a single id, strip blanks and a ``models/`` prefix: ``" models/x "`` -> ``["x"]``."""
        if isinstance(value, str):
            value = [value]
        if isinstance(value, (list, tuple)):
            out: list[Any] = []
            for item in value:
                if isinstance(item, str):
                    item = item.strip()
                    if item.startswith("models/"):
                        item = item[len("models/"):]
                out.append(item)
            return out
        return value

    @field_validator("models")
    @classmethod
    def _check_models(cls, value: list[str]) -> list[str]:
        for model in value:
            if not _GEMINI_MODEL_RE.fullmatch(model):
                raise ValueError(f"{model!r} is not a Gemini model id (example: 'gemini-3.8-flash')")
        return list(dict.fromkeys(value))


class AnthropicCfg(BaseModel):
    """Anthropic Claude API: optional and paid; used only when ``anthropic`` is listed in
    ``llm.providers`` and its key is set."""

    model: str = "claude-opus-5-5"
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    max_tokens: int = 32000


def _default_llm_providers() -> list[LlmProvider]:
    # Free only. Claude (paid) is opt-in: an install from before Gemini still has its
    # ANTHROPIC_API_KEY secret, and a default fallback would quietly bill those users.
    return ["gemini"]


class LlmCfg(BaseModel):
    """Who writes the scripts.

    ``providers`` are tried in order; a provider is used only when its API key is set
    (``GEMINI_API_KEY``, ``ANTHROPIC_API_KEY``). The default is Gemini alone (free);
    Claude (paid) is used only when ``anthropic`` is listed here. The old flat keys
    ``model``, ``effort`` and ``max_tokens`` (from when Claude was the only writer) are
    still accepted and mean ``anthropic.model`` etc.; values in an ``anthropic:``
    section win. They do not add ``anthropic`` to ``providers``.
    """

    providers: list[LlmProvider] = Field(default_factory=_default_llm_providers, min_length=1)
    gemini: GeminiCfg = Field(default_factory=GeminiCfg)
    anthropic: AnthropicCfg = Field(default_factory=AnthropicCfg)

    @model_validator(mode="before")
    @classmethod
    def _accept_legacy_flat_keys(cls, data: Any) -> Any:
        if not isinstance(data, dict) or not any(key in data for key in _LEGACY_LLM_KEYS):
            return data
        data = dict(data)
        legacy = {key: data.pop(key) for key in _LEGACY_LLM_KEYS if key in data}
        section = data.get("anthropic")
        if section is None:
            data["anthropic"] = legacy
        elif isinstance(section, dict):
            data["anthropic"] = {**legacy, **section}
        elif isinstance(section, AnthropicCfg):
            data["anthropic"] = {**legacy, **section.model_dump(exclude_unset=True)}
        return data  # anything else: let validation report the bad 'anthropic' value

    @field_validator("providers", mode="before")
    @classmethod
    def _normalize_providers(cls, value: Any) -> Any:
        return _as_name_list(value)

    @field_validator("providers")
    @classmethod
    def _drop_duplicate_providers(cls, value: list[LlmProvider]) -> list[LlmProvider]:
        return list(dict.fromkeys(value))


class TtsCfg(BaseModel):
    voice: str = "en-US-AndrewMultilingualNeural"
    rate: str = "+0%"
    scene_pause: float = 0.35  # seconds of silence after each scene


class FormatCfg(BaseModel):
    width: int
    height: int
    fps: int = 30
    target_words: int
    min_scenes: int
    max_scenes: int
    max_seconds: float | None = None


class LongCfg(FormatCfg):
    width: int = 1920
    height: int = 1080
    target_words: int = 1100
    min_scenes: int = 14
    max_scenes: int = 30


class ShortCfg(FormatCfg):
    width: int = 1080
    height: int = 1920
    target_words: int = 120
    min_scenes: int = 4
    max_scenes: int = 8
    max_seconds: float = 58.0


class RenderCfg(BaseModel):
    crf: int = 21
    preset: str = "veryfast"
    music_volume: float = 0.08  # 0 disables background music
    music_dir: Path = Path("assets/music")
    font_file: Path | None = None  # None → system font by name below
    font_name: str = "DejaVu Sans"
    caption_words_per_line: int = 4


def _default_providers() -> list[StockProvider]:
    return ["pixabay", "pexels"]


class MediaCfg(BaseModel):
    """Stock footage sources and the on-disk cache of their search responses."""

    # Preference order. A provider is only used when its API key is set
    # (PIXABAY_API_KEY / PEXELS_API_KEY). An empty list means generated backgrounds only.
    providers: list[StockProvider] = Field(default_factory=_default_providers)
    cache_dir: Path = Path(".cache/stock")
    # Pixabay's API terms require caching search responses for 24 hours. 0 disables the cache.
    cache_ttl_hours: float = Field(default=24.0, ge=0, allow_inf_nan=False)

    @field_validator("providers", mode="before")
    @classmethod
    def _normalize_providers(cls, value: Any) -> Any:
        """Accept a single name and any letter case: ``Pixabay`` -> ``["pixabay"]``."""
        return _as_name_list(value)

    @field_validator("providers")
    @classmethod
    def _drop_duplicate_providers(cls, value: list[StockProvider]) -> list[StockProvider]:
        return list(dict.fromkeys(value))


def _strip_invisible(value: str) -> str:
    """``value`` without whitespace and control/format characters (Unicode category C*)."""
    return "".join(ch for ch in value if not ch.isspace() and not unicodedata.category(ch).startswith("C"))


class Secrets(BaseModel):
    gemini_api_key: str | None = None
    anthropic_api_key: str | None = None
    pixabay_api_key: str | None = None
    pexels_api_key: str | None = None
    yt_client_id: str | None = None
    yt_client_secret: str | None = None
    yt_refresh_token: str | None = None

    def stock_api_key(self, provider: StockProvider) -> str | None:
        """The API key of a stock footage provider, or ``None`` if it is not set."""
        if provider == "pixabay":
            return self.pixabay_api_key
        if provider == "pexels":
            return self.pexels_api_key
        raise ValueError(f"unknown stock footage provider: {provider!r}")

    def llm_api_key(self, provider: LlmProvider) -> str | None:
        """The API key of a script-writing provider, or ``None`` if it is not set."""
        if provider == "gemini":
            return self.gemini_api_key
        if provider == "anthropic":
            return self.anthropic_api_key
        raise ValueError(f"unknown LLM provider: {provider!r}")

    @classmethod
    def from_env(cls) -> "Secrets":
        """Secrets from the environment; empty values count as unset.

        Whitespace and invisible characters (line breaks, zero-width spaces...) are removed
        everywhere, not only at the ends: none of these keys and tokens contains them, and
        a key pasted together with a line break would otherwise break the HTTP header it
        travels in.
        """

        def g(name: str) -> str | None:
            v = _strip_invisible(os.environ.get(name, ""))
            return v or None

        return cls(
            gemini_api_key=g(LLM_KEY_ENV["gemini"]),
            anthropic_api_key=g(LLM_KEY_ENV["anthropic"]),
            pixabay_api_key=g(STOCK_KEY_ENV["pixabay"]),
            pexels_api_key=g(STOCK_KEY_ENV["pexels"]),
            yt_client_id=g("YT_CLIENT_ID"),
            yt_client_secret=g("YT_CLIENT_SECRET"),
            yt_refresh_token=g("YT_REFRESH_TOKEN"),
        )


class Config(BaseModel):
    channel: ChannelCfg = Field(default_factory=ChannelCfg)
    llm: LlmCfg = Field(default_factory=LlmCfg)
    tts: TtsCfg = Field(default_factory=TtsCfg)
    long: LongCfg = Field(default_factory=LongCfg)
    short: ShortCfg = Field(default_factory=ShortCfg)
    render: RenderCfg = Field(default_factory=RenderCfg)
    media: MediaCfg = Field(default_factory=MediaCfg)
    history_path: Path = Path("data/history.json")
    output_dir: Path = Path("output")
    secrets: Secrets = Field(default_factory=Secrets, exclude=True)

    def fmt(self, fmt: str) -> FormatCfg:
        if fmt == "long":
            return self.long
        if fmt == "short":
            return self.short
        raise ValueError(f"unknown format: {fmt!r}")

    @classmethod
    def load(cls, path: str | Path = "config.yaml") -> "Config":
        p = Path(path)
        data: dict[str, Any] = {}
        if p.exists():
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        data.pop("secrets", None)  # never read secrets from the file
        cfg = cls.model_validate(data)
        cfg.secrets = Secrets.from_env()
        return cfg
