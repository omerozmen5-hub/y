"""Tests for ytauto.history."""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ytauto import history as history_mod
from ytauto.history import MAX_ENTRIES, History
from ytauto.models import RunResult


def result(i: int, *, fmt: str = "long", topic: str | None = None, title: str | None = None) -> RunResult:
    return RunResult(
        run_id=f"run-{i}",
        format=fmt,  # type: ignore[arg-type]
        title=title if title is not None else f"Title {i}",
        topic=topic if topic is not None else f"topic {i}",
        video_id=f"vid{i}",
        url=f"https://youtu.be/vid{i}",
    )


def test_missing_file_gives_empty_history_and_warns(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "nope" / "history.json"
    with caplog.at_level(logging.WARNING, logger="ytauto.history"):
        h = History.load(path)
    assert len(h) == 0
    assert h.recent_topics(10) == []
    assert h.path == path
    assert "does not exist" in caplog.text


@pytest.mark.parametrize(
    "content",
    ["{not json", "", "   \n", '"a string"', "42", '{"version": 1, "entries": "oops"}', '{"version": 1}'],
)
def test_corrupt_file_gives_empty_history_and_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, content: str
) -> None:
    path = tmp_path / "history.json"
    path.write_text(content, encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="ytauto.history"):
        h = History.load(path)
    assert len(h) == 0
    assert caplog.records, "expected a warning"


def test_invalid_utf8_gives_empty_history(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "history.json"
    path.write_bytes(b"\xff\xfe\x00garbage")
    with caplog.at_level(logging.WARNING, logger="ytauto.history"):
        assert len(History.load(path)) == 0
    assert caplog.records


def test_malformed_entries_are_skipped(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "history.json"
    path.write_text(json.dumps({"version": 1, "entries": [{"topic": "a", "title": "A"}, 5, None, "x"]}))
    with caplog.at_level(logging.WARNING, logger="ytauto.history"):
        h = History.load(path)
    assert len(h) == 1
    assert "Skipped 3 malformed entries" in caplog.text


def test_legacy_bare_list_is_accepted(tmp_path: Path) -> None:
    path = tmp_path / "history.json"
    path.write_text(json.dumps([{"topic": "old topic", "title": "Old Title"}]))
    h = History.load(path)
    assert h.recent_topics(5) == ["old topic", "Old Title"]


def test_add_save_load_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "data" / "history.json"
    h = History.load(path)
    before = datetime.now(timezone.utc).replace(microsecond=0)
    entry = h.add(result(1, fmt="short"))
    h.save()

    assert set(entry) == {"run_id", "format", "topic", "title", "video_id", "url", "created_at"}
    created = datetime.fromisoformat(entry["created_at"])
    assert created.utcoffset() == timedelta(0)
    assert before <= created <= datetime.now(timezone.utc)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["entries"] == [entry]
    assert data["entries"][0]["format"] == "short"
    assert data["entries"][0]["video_id"] == "vid1"

    again = History.load(path)
    assert again.entries == [entry]


def test_add_handles_dry_run_result_without_video(tmp_path: Path) -> None:
    h = History(tmp_path / "h.json")
    entry = h.add(RunResult(run_id="r", format="long", title="T", topic="t", dry_run=True))
    assert entry["video_id"] is None and entry["url"] is None
    h.save()
    assert json.loads((tmp_path / "h.json").read_text())["entries"][0]["video_id"] is None


def test_recent_topics_newest_first_deduped(tmp_path: Path) -> None:
    h = History(tmp_path / "h.json")
    h.add(result(1, topic="bees", title="Why Bees Dance"))
    h.add(result(2, topic="octopus brains", title="Nine Brains"))
    h.add(result(3, topic="Bees", title="  Why   bees dance "))  # duplicate (case/space-insensitive)
    h.add(result(4, topic="  ", title="Black Holes"))  # empty topic skipped

    assert h.recent_topics(1) == ["Black Holes"]
    assert h.recent_topics(2) == ["Black Holes", "Bees", "Why bees dance"]
    assert h.recent_topics(100) == ["Black Holes", "Bees", "Why bees dance", "octopus brains", "Nine Brains"]
    assert h.recent_topics(0) == []
    assert h.recent_topics(-3) == []


def test_recent_topics_ignores_non_string_fields(tmp_path: Path) -> None:
    path = tmp_path / "h.json"
    path.write_text(json.dumps({"version": 1, "entries": [{"topic": 5, "title": None}, {"title": "Ok"}]}))
    assert History.load(path).recent_topics(10) == ["Ok"]


def test_keeps_at_most_max_entries(tmp_path: Path) -> None:
    path = tmp_path / "h.json"
    many = [{"run_id": f"old-{i}", "topic": f"t{i}", "title": f"T{i}"} for i in range(MAX_ENTRIES + 5)]
    path.write_text(json.dumps({"version": 1, "entries": many}))
    h = History.load(path)
    assert len(h) == MAX_ENTRIES
    assert h.entries[0]["run_id"] == "old-5"  # oldest dropped

    h.add(result(1))
    assert len(h) == MAX_ENTRIES
    assert h.entries[-1]["run_id"] == "run-1"
    assert h.entries[0]["run_id"] == "old-6"
    h.save()
    assert len(json.loads(path.read_text())["entries"]) == MAX_ENTRIES


def test_entries_property_returns_copies(tmp_path: Path) -> None:
    h = History(tmp_path / "h.json")
    h.add(result(1))
    h.entries[0]["topic"] = "mutated"
    assert h.entries[0]["topic"] == "topic 1"


def test_save_is_atomic_and_leaves_no_temp_files(tmp_path: Path) -> None:
    path = tmp_path / "history.json"
    path.write_text(json.dumps({"version": 1, "entries": [{"topic": "keep", "title": "Keep"}]}))
    h = History.load(path)
    h.add(result(1))
    h.save()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["history.json"]
    assert oct(path.stat().st_mode & 0o777) == oct(0o644)


def test_failed_save_keeps_old_file_and_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "history.json"
    original = json.dumps({"version": 1, "entries": [{"topic": "keep", "title": "Keep"}]})
    path.write_text(original)
    h = History.load(path)
    h.add(result(1))

    def boom(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(history_mod.os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        h.save()
    assert path.read_text() == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["history.json"]


def test_unicode_is_preserved(tmp_path: Path) -> None:
    path = tmp_path / "h.json"
    h = History(path)
    h.add(result(1, topic="Çatalhöyük", title="Çatalhöyük — the first city?"))
    h.save()
    assert "Çatalhöyük" in path.read_text(encoding="utf-8")
    assert History.load(path).recent_topics(1) == ["Çatalhöyük", "Çatalhöyük — the first city?"]


def test_loads_repo_history_file() -> None:
    repo_file = Path(__file__).resolve().parents[1] / "data" / "history.json"
    if not repo_file.exists():
        pytest.skip("data/history.json not present")
    h = History.load(repo_file)
    assert isinstance(h.recent_topics(60), list)


# ------------------------------------------------------------------------ merging
def write_history(path: Path, run_ids: list[str]) -> None:
    entries = [{"run_id": run_id, "format": "short", "topic": f"topic {run_id}", "title": f"Title {run_id}"}
               for run_id in run_ids]
    path.write_text(json.dumps({"version": 1, "entries": entries}), encoding="utf-8")


def run_ids(path: Path) -> list[str]:
    return [entry["run_id"] for entry in History.load(path).entries]


def test_merge_appends_only_unknown_entries() -> None:
    h = History("unused.json", [{"run_id": "a", "topic": "x"}, {"topic": "no id"}])
    added = h.merge([
        {"run_id": "a", "topic": "changed"},  # same run_id: already known
        {"run_id": "b", "topic": "y"},
        {"topic": "no id"},  # identical content without run_id: known
        {"topic": "other"},
        "not an entry",  # type: ignore[list-item]
        {"run_id": "b", "topic": "dup in input"},
    ])
    assert added == 2
    assert h.entries == [
        {"run_id": "a", "topic": "x"}, {"topic": "no id"}, {"run_id": "b", "topic": "y"}, {"topic": "other"},
    ]


def test_merge_history_files_adds_the_runs_new_entries(tmp_path: Path) -> None:
    target, run, base = tmp_path / "target.json", tmp_path / "run.json", tmp_path / "base.json"
    write_history(base, ["old"])
    write_history(run, ["old", "run-b"])  # the run started from base and added run-b
    write_history(target, ["old", "run-a"])  # another run pushed run-a meanwhile
    assert history_mod.merge_history_files(target, run, base=base) == 1
    assert run_ids(target) == ["old", "run-a", "run-b"]
    # Idempotent: a second merge adds nothing and does not rewrite the file.
    mtime = target.stat().st_mtime_ns
    assert history_mod.merge_history_files(target, run, base=base) == 0
    assert target.stat().st_mtime_ns == mtime


def test_merge_history_files_base_keeps_removed_entries_out(tmp_path: Path) -> None:
    target, run, base = tmp_path / "target.json", tmp_path / "run.json", tmp_path / "base.json"
    write_history(base, ["old"])
    write_history(run, ["old", "new"])
    write_history(target, [])  # "old" was deleted on the branch on purpose
    assert history_mod.merge_history_files(target, run, base=base) == 1
    assert run_ids(target) == ["new"]
    # Without a base every unknown entry is copied.
    write_history(target, [])
    assert history_mod.merge_history_files(target, run) == 2
    assert run_ids(target) == ["old", "new"]


def test_merge_history_files_into_missing_or_corrupt_target(tmp_path: Path) -> None:
    run = tmp_path / "run.json"
    write_history(run, ["a"])
    missing = tmp_path / "sub" / "history.json"
    assert history_mod.merge_history_files(missing, run) == 1
    assert run_ids(missing) == ["a"]
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{broken", encoding="utf-8")
    assert history_mod.merge_history_files(corrupt, run) == 1
    assert json.loads(corrupt.read_text(encoding="utf-8"))["entries"][0]["run_id"] == "a"
