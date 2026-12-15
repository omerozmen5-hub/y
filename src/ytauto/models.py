"""Shared data types passed between pipeline stages."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

Format = Literal["long", "short"]


class Scene(BaseModel):
    """One narration segment with the footage to show while it is spoken."""

    narration: str = Field(description="Exact words the narrator speaks in this scene.")
    search_terms: list[str] = Field(
        description="2-4 short, concrete English stock-footage search queries (e.g. 'ocean waves aerial')."
    )


class VideoScript(BaseModel):
    """What the LLM produces for one video."""

    topic: str = Field(description="Short internal topic label, used to avoid repeats.")
    title: str = Field(description="YouTube title, max 90 characters, no clickbait lies.")
    description: str = Field(description="YouTube description, 2-4 short paragraphs, no links.")
    tags: list[str] = Field(description="8-15 YouTube tags, lowercase.")
    thumbnail_text: str = Field(description="2-5 punchy words for the thumbnail.")
    scenes: list[Scene]


class WordTiming(BaseModel):
    word: str
    start: float  # seconds, relative to the start of the WHOLE narration
    end: float


class SceneAudio(BaseModel):
    index: int
    audio_path: Path
    start: float  # seconds offset in the whole narration
    duration: float  # seconds (includes trailing pause padding)


class Narration(BaseModel):
    scenes: list[SceneAudio]
    words: list[WordTiming]
    full_audio_path: Path  # all scenes concatenated, mono/stereo mp3 or m4a
    total_duration: float


class SceneMedia(BaseModel):
    index: int
    # One or more clips/images that together cover the scene duration, in order.
    paths: list[Path]
    kind: Literal["video", "image", "generated"]
    credit: str | None = None  # e.g. "Video by X on Pexels"


class RunResult(BaseModel):
    run_id: str
    format: Format
    title: str
    topic: str
    video_path: Path | None = None
    thumbnail_path: Path | None = None
    video_id: str | None = None
    url: str | None = None
    duration: float | None = None
    dry_run: bool = False
    # Who wrote the script, e.g. "Gemini (gemini-4-hydrogen), free".
    script_writer: str | None = None
    # True when any script answer of this run came from a paid provider (Claude).
    script_paid: bool = False
