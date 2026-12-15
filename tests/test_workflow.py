"""Checks of .github/workflows/youtube.yml, including a real run of its history-commit script.

The "Commit the video history" step is executed with bash against throw-away git
repositories (a bare "origin" and shallow clones, like actions/checkout makes) to prove
that overlapping runs never lose a history entry and never hit a merge conflict.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from ytauto.history import History
from ytauto.models import RunResult

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "youtube.yml"
TESTS_WORKFLOW = ROOT / ".github" / "workflows" / "tests.yml"
SRC = ROOT / "src"
HISTORY = "data/history.json"
EMPTY_HISTORY = '{"version": 1, "entries": []}\n'  # exactly what the repository ships


def load_workflow(path: Path = WORKFLOW) -> dict[Any, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def steps() -> list[dict[str, Any]]:
    return list(load_workflow()["jobs"]["video"]["steps"])


def step(name: str) -> dict[str, Any]:
    for item in steps():
        if item.get("name") == name:
            return item
    raise AssertionError(f"workflow step {name!r} not found")


# --------------------------------------------------------------------------- static checks
def test_workflow_files_parse() -> None:
    for path in (WORKFLOW, TESTS_WORKFLOW):
        data = load_workflow(path)
        assert data.get("jobs"), path
        # PyYAML (YAML 1.1) reads the key "on" as True.
        assert "on" in data or True in data, path


def test_runs_queue_instead_of_cancelling_each_other() -> None:
    concurrency = load_workflow()["concurrency"]
    assert concurrency["group"] == "ytauto"
    # queue: max keeps every waiting run; cancel-in-progress must stay off (GitHub rejects it with queue: max).
    assert concurrency["queue"] == "max"
    assert not concurrency.get("cancel-in-progress", False)


def test_checkout_uses_the_branch_head_not_the_trigger_commit() -> None:
    checkout = step("Check out the repository")
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["ref"] == "${{ github.ref }}"


def test_history_path_matches_config() -> None:
    config = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert step("Commit the video history")["env"]["HISTORY_FILE"] == config["history_path"] == HISTORY


def test_script_writer_keys_gemini_free_and_claude_optional() -> None:
    run = step("Make and upload the video")
    assert run["env"]["GEMINI_API_KEY"] == "${{ secrets.GEMINI_API_KEY }}"
    # Still passed (an unset secret is empty, which ytauto treats as "not set").
    assert run["env"]["ANTHROPIC_API_KEY"] == "${{ secrets.ANTHROPIC_API_KEY }}"
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "Optional and paid" in text
    assert "only if config.yaml lists \"anthropic\"" in " ".join(text.replace("#", " ").split())


def test_permissions_stay_minimal() -> None:
    # Only the history commit needs a write permission; GitHub Models (models: read) is retired.
    assert load_workflow()["permissions"] == {"contents": "write"}
    assert load_workflow(TESTS_WORKFLOW)["permissions"] == {"contents": "read"}
    for path in (WORKFLOW, TESTS_WORKFLOW):
        assert "models:" not in path.read_text(encoding="utf-8"), path
        assert "jobs" in load_workflow(path) and all(
            "permissions" not in job for job in load_workflow(path)["jobs"].values()
        ), path


def test_install_gets_the_newest_allowed_edge_tts() -> None:
    install = step("Install Python packages")["run"]
    assert "pip install --upgrade -r requirements.txt" in install
    assert "m.version('edge-tts')" in install  # the version used is in the log
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert "edge-tts>=7.4.2,<8" in requirements
    names = [item.get("name") for item in steps()]
    assert names.index("Install Python packages") < names.index("Make and upload the video")


def test_stock_footage_keys_and_search_cache() -> None:
    names = [item.get("name") for item in steps()]
    run = step("Make and upload the video")
    for secret in ("PIXABAY_API_KEY", "PEXELS_API_KEY"):
        assert run["env"][secret] == f"${{{{ secrets.{secret} }}}}"
    restore = step("Restore the stock footage search cache")
    save = step("Save the stock footage search cache")
    config = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert restore["uses"].startswith("actions/cache/restore@") and save["uses"].startswith("actions/cache/save@")
    assert restore["with"]["path"] == save["with"]["path"] == config["media"]["cache_dir"]
    assert restore["with"]["key"] == save["with"]["key"]  # unique per run attempt
    assert "github.run_id" in save["with"]["key"] and "github.run_attempt" in save["with"]["key"]
    assert save["with"]["key"].startswith(restore["with"]["restore-keys"])  # the next run finds it
    assert save["if"] == "always()" and save["continue-on-error"] is True
    assert names.index(restore["name"]) < names.index(run["name"]) < names.index(save["name"])
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".cache/" in gitignore  # the cache folder is never committed


def test_artifact_uploads_cannot_fail_the_job_and_videos_expire_quickly() -> None:
    files = step("Upload the run files")
    video = step("Upload the video")
    for item in (files, video):
        assert item["continue-on-error"] is True
        assert item["uses"].startswith("actions/upload-artifact@")
    assert "!output/**/*.mp4" in files["with"]["path"]
    assert files["with"]["retention-days"] == 7
    assert "output/**/*.mp4" in video["with"]["path"] and "!output/**/media/**" in video["with"]["path"]
    assert video["with"]["retention-days"] == 1
    assert files["with"]["name"] != video["with"]["name"]


# --------------------------------------------------------------------------- the commit script
needs_git = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("bash") is None, reason="git and bash are required"
)


class Git:
    """Throw-away origin repository plus helpers to make clones and runs."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.origin = tmp / "origin.git"
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "python").symlink_to(sys.executable)  # the script calls plain `python`
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "PYTHONPATH": str(SRC),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        self.git(tmp, "init", "--quiet", "--bare", "--initial-branch=main", str(self.origin))
        seed = tmp / "seed"
        self.git(tmp, "clone", "--quiet", self.url, str(seed))
        (seed / "data").mkdir()
        (seed / HISTORY).write_text(EMPTY_HISTORY, encoding="utf-8")
        (seed / "README.md").write_text("seed\n", encoding="utf-8")
        self.git(seed, "add", "-A")
        self.git(seed, "commit", "--quiet", "-m", "seed")
        self.git(seed, "push", "--quiet", "origin", "HEAD:refs/heads/main")

    @property
    def url(self) -> str:
        return self.origin.as_uri()  # file:// so that --depth works, as in actions/checkout

    def git(self, cwd: Path, *args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=cwd, env=self.env, capture_output=True, text=True, timeout=60, check=False
        )
        assert done.returncode == 0, f"git {' '.join(args)} failed:\n{done.stdout}\n{done.stderr}"
        return done.stdout

    def checkout(self, name: str) -> Path:
        """A shallow clone of the branch head, like actions/checkout with `ref:`."""
        path = self.tmp / name
        self.git(self.tmp, "clone", "--quiet", "--depth", "1", "--branch", "main", self.url, str(path))
        return path

    def record(self, clone: Path, run_id: str) -> None:
        """What the pipeline does after an upload (pipeline._record_history)."""
        history = History.load(clone / HISTORY)
        history.add(RunResult(run_id=run_id, format="short", title=f"Title {run_id}", topic=f"topic {run_id}"))
        history.save()

    def commit_step(self, clone: Path, run_id: str, *, hook: str | None = None) -> subprocess.CompletedProcess[str]:
        item = step("Commit the video history")
        runner_temp = self.tmp / f"runner-temp-{run_id}"
        runner_temp.mkdir()
        if hook is not None:
            hook_path = clone / ".git" / "hooks" / "pre-push"
            hook_path.write_text(hook, encoding="utf-8")
            hook_path.chmod(0o755)
        env = {
            **self.env,
            **{str(k): str(v) for k, v in item.get("env", {}).items()},
            "GITHUB_REF_NAME": "main",
            "GITHUB_REF_TYPE": "branch",
            "GITHUB_RUN_ID": run_id,
            "RUNNER_TEMP": str(runner_temp),
        }
        script = "sleep() { :; }\n" + item["run"]  # no real waiting between attempts
        return subprocess.run(
            ["bash", "-c", script], cwd=clone, env=env, capture_output=True, text=True, timeout=120, check=False
        )

    def remote_run_ids(self) -> list[str]:
        check = self.tmp / f"check-{len(list(self.tmp.iterdir()))}"
        self.git(self.tmp, "clone", "--quiet", "--branch", "main", self.url, str(check))
        data = json.loads((check / HISTORY).read_text(encoding="utf-8"))
        return [entry["run_id"] for entry in data["entries"]]


@pytest.fixture
def repo(tmp_path: Path) -> Git:
    return Git(tmp_path)


@needs_git
def test_queued_run_from_a_stale_commit_keeps_both_entries(repo: Git) -> None:
    # Both runs start from the same commit (B was queued before A pushed, or is a re-run).
    a = repo.checkout("a")
    b = repo.checkout("b")
    repo.record(a, "run-a")
    first = repo.commit_step(a, "1")
    assert first.returncode == 0, first.stdout + first.stderr
    repo.record(b, "run-b")  # B never saw A's entry
    second = repo.commit_step(b, "2")
    assert second.returncode == 0, second.stdout + second.stderr
    assert "CONFLICT" not in second.stdout + second.stderr
    assert repo.remote_run_ids() == ["run-a", "run-b"]


@needs_git
def test_sequential_runs_append_in_order(repo: Git) -> None:
    for run in ("run-1", "run-2", "run-3"):
        clone = repo.checkout(run)
        repo.record(clone, run)
        done = repo.commit_step(clone, run)
        assert done.returncode == 0, done.stdout + done.stderr
    assert repo.remote_run_ids() == ["run-1", "run-2", "run-3"]


@needs_git
def test_push_race_is_retried_with_a_fresh_merge(repo: Git) -> None:
    b = repo.checkout("b")
    repo.record(b, "run-b")
    # The first push of B loses a race: another run pushes its entry just before it.
    other = repo.checkout("other")
    repo.record(other, "run-other")
    repo.git(other, "commit", "--quiet", "-am", "other run")
    marker = repo.tmp / "raced"
    hook = (
        "#!/bin/sh\n"
        f'if [ ! -e "{marker}" ]; then touch "{marker}"; '
        f'git -C "{other}" push --quiet origin HEAD:refs/heads/main; fi\n'
        "exit 0\n"
    )
    done = repo.commit_step(b, "2", hook=hook)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Push attempt 1 failed" in done.stdout
    assert repo.remote_run_ids() == ["run-other", "run-b"]


@needs_git
def test_entries_removed_on_the_branch_are_not_brought_back(repo: Git) -> None:
    a = repo.checkout("a")
    repo.record(a, "run-a")
    assert repo.commit_step(a, "1").returncode == 0
    b = repo.checkout("b")  # starts with run-a
    # Meanwhile someone resets the history on the branch.
    editor = repo.checkout("editor")
    (editor / HISTORY).write_text(EMPTY_HISTORY, encoding="utf-8")
    repo.git(editor, "commit", "--quiet", "-am", "reset history")
    repo.git(editor, "push", "--quiet", "origin", "HEAD:refs/heads/main")
    repo.record(b, "run-b")
    done = repo.commit_step(b, "2")
    assert done.returncode == 0, done.stdout + done.stderr
    assert repo.remote_run_ids() == ["run-b"]


@needs_git
def test_unchanged_history_commits_nothing(repo: Git) -> None:
    clone = repo.checkout("a")
    done = repo.commit_step(clone, "1")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "unchanged; nothing to commit" in done.stdout
    assert repo.remote_run_ids() == []
