"""Configuration: non-secret settings from config.yaml, secrets from environment."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator

StockProvider = Literal["pixabay", "pexels"]
# Environment variable that holds each stock footage provider's API key.
STOCK_KEY_ENV: dict[StockProvider, str] = {"pixabay": "PIXABAY_API_KEY", "pexels": "PEXELS_API_KEY"}


class ChannelCfg(BaseModel):
    niche: str = "fascinating science and history facts"
    audience: str = "curious adults"
    style: str = "engaging documentary narrator, clear and conversational"
    language: str = "en"
    category_id: str = "27"  # 27 = Education
    privacy_status: Literal["public", "private", "unlisted"] = "public"
    default_hashtags: list[str] = Field(default_factory=lambda: ["#facts", "#education"])


class LlmCfg(BaseModel):
    model: str = "claude-opus-5-5"
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    max_tokens: int = 32000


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
        if isinstance(value, str):
            value = [value]
        if isinstance(value, (list, tuple)):
            return [item.strip().lower() if isinstance(item, str) else item for item in value]
        return value

    @field_validator("providers")
    @classmethod
    def _drop_duplicate_providers(cls, value: list[StockProvider]) -> list[StockProvider]:
        return list(dict.fromkeys(value))


class Secrets(BaseModel):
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

    @classmethod
    def from_env(cls) -> "Secrets":
        def g(name: str) -> str | None:
            v = os.environ.get(name, "").strip()
            return v or None

        return cls(
            anthropic_api_key=g("ANTHROPIC_API_KEY"),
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
