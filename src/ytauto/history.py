"""Persistent record of published videos, used to avoid repeating topics.

The file (``data/history.json`` by default) is committed back to the repository by
the GitHub workflow, so it must stay small, human-readable and must never be left
half-written. Format::

    {"version": 1, "entries": [{"run_id": ..., "format": ..., "topic": ..., ...}, ...]}

Entries are stored oldest first. A bare JSON list of entries is also accepted on
load (and rewritten in the current format on the next save).

:func:`merge_history_files` (``python -m ytauto merge-history``) lets the workflow add a
run's new entries to a newer copy of the file without git merge conflicts.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import RunResult

log = logging.getLogger(__name__)

HISTORY_VERSION = 1
MAX_ENTRIES = 1000


class History:
    """In-memory view of the history file. Use :meth:`load` to create one."""

    def __init__(self, path: str | Path, entries: list[dict[str, Any]] | None = None) -> None:
        self.path = Path(path)
        self._entries: list[dict[str, Any]] = list(entries or [])
        self._trim()

    # ------------------------------------------------------------------ loading
    @classmethod
    def load(cls, path: str | Path) -> History:
        """Read the history file.

        A missing, unreadable or corrupt file yields an empty history (with a
        warning) instead of an exception, so one bad commit can never stop the
        channel from publishing. Individual malformed entries are skipped.
        """
        p = Path(path)
        if not p.exists():
            log.warning("History file %s does not exist; starting with an empty history.", p)
            return cls(p)

        try:
            raw = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            log.warning("Could not read history file %s (%s); starting with an empty history.", p, exc)
            return cls(p)

        if not raw.strip():
            log.warning("History file %s is empty; starting with an empty history.", p)
            return cls(p)

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            log.warning(
                "History file %s is not valid JSON (%s); starting with an empty history. "
                "It will be overwritten on the next save.",
                p,
                exc,
            )
            return cls(p)

        if isinstance(data, dict):
            items = data.get("entries")
        elif isinstance(data, list):  # legacy / hand-written: bare list of entries
            items = data
        else:
            items = None

        if not isinstance(items, list):
            log.warning(
                "History file %s has an unexpected structure (expected an object with an "
                "'entries' list); starting with an empty history.",
                p,
            )
            return cls(p)

        entries: list[dict[str, Any]] = []
        skipped = 0
        for item in items:
            if isinstance(item, dict):
                entries.append(item)
            else:
                skipped += 1
        if skipped:
            log.warning("Skipped %d malformed entr%s in history file %s.", skipped, "y" if skipped == 1 else "ies", p)

        history = cls(p, entries)
        log.debug("Loaded %d history entries from %s.", len(history), p)
        return history

    # ------------------------------------------------------------------ queries
    @property
    def entries(self) -> list[dict[str, Any]]:
        """Copy of all entries, oldest first."""
        return [dict(e) for e in self._entries]

    def __len__(self) -> int:
        return len(self._entries)

    def recent_topics(self, n: int) -> list[str]:
        """Topics and titles of the last ``n`` entries, newest first.

        Each entry contributes its ``topic`` and its ``title`` (when present and
        non-empty). Duplicates (case-insensitive) are removed, keeping the first
        (most recent) occurrence.
        """
        if n <= 0:
            return []
        out: list[str] = []
        seen: set[str] = set()
        for entry in reversed(self._entries[-n:]):
            for key in ("topic", "title"):
                value = entry.get(key)
                if not isinstance(value, str):
                    continue
                text = " ".join(value.split())
                if not text:
                    continue
                folded = text.casefold()
                if folded in seen:
                    continue
                seen.add(folded)
                out.append(text)
        return out

    # ---------------------------------------------------------------- mutation
    def add(self, result: RunResult) -> dict[str, Any]:
        """Append an entry for ``result`` (not yet persisted; call :meth:`save`)."""
        entry: dict[str, Any] = {
            "run_id": result.run_id,
            "format": result.format,
            "topic": result.topic,
            "title": result.title,
            "video_id": result.video_id,
            "url": result.url,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self._entries.append(entry)
        self._trim()
        return dict(entry)

    def merge(self, entries: Iterable[Mapping[str, Any]]) -> int:
        """Append the ``entries`` this history does not contain yet; return how many were added.

        Entries are matched by ``run_id`` (a non-empty string); an entry without one is
        matched by its whole content. Existing entries keep their order and the new ones
        are appended in the order given, so merging the file of a run into a newer copy of
        the same file (see :func:`merge_history_files`) never loses or duplicates an entry.
        Not persisted; call :meth:`save`.
        """
        known = {_entry_key(entry) for entry in self._entries}
        added = 0
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            key = _entry_key(entry)
            if key in known:
                continue
            known.add(key)
            self._entries.append(dict(entry))
            added += 1
        self._trim()
        return added

    def save(self) -> None:
        """Atomically write the history file (temp file in the same dir + ``os.replace``)."""
        self._trim()
        payload = {"version": HISTORY_VERSION, "entries": self._entries}
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

        directory = self.path.parent
        directory.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=directory)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            # mkstemp creates the file with mode 0600; keep the usual permissions for a repo file.
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, self.path)
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                log.warning("Could not remove temporary history file %s.", tmp_path)
            raise
        log.info("Saved %d history entries to %s.", len(self._entries), self.path)

    # ----------------------------------------------------------------- helpers
    def _trim(self) -> None:
        if len(self._entries) > MAX_ENTRIES:
            del self._entries[: len(self._entries) - MAX_ENTRIES]


def merge_history_files(target: str | Path, source: str | Path, *, base: str | Path | None = None) -> int:
    """Copy the entries a run added to ``source`` into ``target``, and save ``target``.

    Used by the GitHub workflow after a run: the branch may already hold a newer history
    than the one the run started from (another run pushed in the meantime). Rebasing the
    run's commit onto it would always conflict, because both runs appended to the same
    JSON list, so the run's new entries are merged into the freshly fetched file instead.

    Args:
        target: the history file to update (the newest version from the repository).
        source: the history file the run wrote.
        base: the version of the file the run started from. When given, only entries of
            ``source`` that are not in ``base`` are copied, so entries that were removed
            from ``target`` in the meantime are not brought back.

    Unreadable files count as empty (see :meth:`History.load`). ``target`` is only
    written when something was added.

    Returns:
        The number of entries added to ``target``.
    """
    history = History.load(target)
    entries = History.load(source).entries
    if base is not None:
        old = {_entry_key(entry) for entry in History.load(base).entries}
        entries = [entry for entry in entries if _entry_key(entry) not in old]
    added = history.merge(entries)
    if added:
        history.save()
    return added


def _entry_key(entry: Mapping[str, Any]) -> str:
    run_id = entry.get("run_id")
    if isinstance(run_id, str) and run_id.strip():
        return "run_id:" + run_id.strip()
    return "entry:" + json.dumps(entry, sort_keys=True, ensure_ascii=False, default=str)
