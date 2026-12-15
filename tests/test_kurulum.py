"""Tests of the setup wizard (scripts/kurulum.py) and its launchers, fully offline.

The wizard is driven end to end without a person and without the internet:

* ``gh`` is a fake GitHub CLI (a small Python script placed first on PATH) that records
  every call (arguments and stdin) and answers like the real one;
* "GitHub" repositories are real local bare git repositories: a git ``insteadOf`` rule
  maps ``https://github.com/<owner>/<name>.git`` to them, so real ``git push`` works;
* keyboard input, the online key checks, Google's OAuth flow and the browser are replaced
  by test doubles.
"""
from __future__ import annotations

import _thread
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WIZARD = REPO_ROOT / "scripts" / "kurulum.py"
BAT = REPO_ROOT / "KURULUM.bat"
SH = REPO_ROOT / "kurulum.sh"
COMMAND = REPO_ROOT / "KURULUM.command"

LOGIN = "testuser"
USER_ID = 424242
ANTHROPIC_KEY = "sk-ant-api03-TESTKEY-" + "a" * 40
PIXABAY_KEY = "48151623-0123456789abcdef01234"
PEXELS_KEY = "pexelsTESTkey" + "b" * 30
YT_CLIENT_ID = "1234-testclient.apps.googleusercontent.com"
YT_CLIENT_SECRET = "GOCSPX-test-client-secret-value"
YT_REFRESH_TOKEN = "1//0test-refresh-token-" + "x" * 30
# Values that must never be printed or put on a command line.
PRIVATE_VALUES = (ANTHROPIC_KEY, PIXABAY_KEY, PEXELS_KEY, YT_CLIENT_SECRET, YT_REFRESH_TOKEN)
RUN_ID = 777

needs_posix = pytest.mark.skipif(os.name == "nt", reason="the fake gh is a POSIX script")


# --------------------------------------------------------------------------- helpers
def load_wizard() -> ModuleType:
    """A fresh copy of scripts/kurulum.py (its module-level state does not leak between tests)."""
    name = "ytauto_kurulum_under_test"
    spec = importlib.util.spec_from_file_location(name, WIZARD)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up while the file executes
    spec.loader.exec_module(module)
    return module


def git(*args: str, cwd: Path | None = None) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=cwd, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed:\n{proc.stderr}{proc.stdout}"
    return proc.stdout.strip()


FAKE_GH = r'''
"""Fake GitHub CLI for tests/test_kurulum.py. State and call log are JSON files."""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

STATE = Path(os.environ["FAKE_GH_STATE"])
LOG = Path(os.environ["FAKE_GH_LOG"])


def load():
    return json.loads(STATE.read_text(encoding="utf-8"))


def save(state):
    STATE.write_text(json.dumps(state, indent=1), encoding="utf-8")


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def opt(argv, name):
    return argv[argv.index(name) + 1] if name in argv else None


def bare(state, full):
    return Path(state["remotes_dir"]) / (full + ".git")


def err(text, code=1):
    print(text, file=sys.stderr)
    return code


def main(argv):
    stdin = sys.stdin.read() if argv[:2] == ["secret", "set"] else None
    with LOG.open("a", encoding="utf-8") as log:
        log.write(json.dumps({"argv": argv, "stdin": stdin}) + "\n")
    state = load()
    login = state["login"]
    if argv == ["--version"]:
        print(state.get("version_line", "gh version 2.89.0 (2026-03-26)"))
        print("https://github.com/cli/cli/releases/latest")
        return 0
    if argv[:2] == ["auth", "status"]:
        return 0 if state["logged_in"] else err("You are not logged into any GitHub hosts.")
    if argv[:2] == ["auth", "login"]:
        state["logged_in"] = True
        state["scopes"] = sorted(set(state["scopes"]) | {"workflow"})
        save(state)
        return 0
    if argv[:2] == ["auth", "refresh"]:
        state["scopes"] = sorted(set(state["scopes"]) | {opt(argv, "--scopes")})
        save(state)
        return 0
    if argv[:2] == ["auth", "setup-git"]:
        return 0
    if argv[:1] == ["api"]:
        if "-i" in argv:
            print("HTTP/2.0 200 OK")
            print("Content-Type: application/json; charset=utf-8")
            print("X-Oauth-Scopes: " + ", ".join(state["scopes"]))
            print()
            print(json.dumps({"login": login, "id": state["user_id"]}))
            return 0
        jq = opt(argv, "--jq")
        if argv[1] == "user" and jq == ".login":
            print(login)
            return 0
        if argv[1] == "user" and jq == ".id":
            print(state["user_id"])
            return 0
        return err("fake gh: unsupported api call", 64)
    if argv[:2] == ["repo", "view"]:
        full = argv[2]
        repo = state["repos"].get(full)
        if repo is None:
            return err(f"GraphQL: Could not resolve to a Repository with the name '{full}'. (repository)")
        path = bare(state, full)
        heads = git("for-each-ref", "--format=%(refname)", "refs/heads", cwd=path).stdout.split()
        head = git("symbolic-ref", "--short", "HEAD", cwd=path).stdout.strip()
        print(json.dumps({"nameWithOwner": full, "isEmpty": not heads,
                          "viewerPermission": repo["permission"],
                          "defaultBranchRef": {"name": head if heads else ""}}))
        return 0
    if argv[:2] == ["repo", "create"]:
        name = argv[2]
        full = f"{login}/{name}"
        if ("--public" in argv) == ("--private" in argv):
            return err("fake gh: exactly one of --public/--private is required", 2)
        if full in state["repos"]:
            return err("GraphQL: Name already exists on this account (createRepository)")
        path = bare(state, full)
        path.parent.mkdir(parents=True, exist_ok=True)
        git("init", "-q", "--bare", "-b", "main", str(path))
        state["repos"][full] = {"permission": "ADMIN", "private": "--private" in argv}
        save(state)
        print(f"https://github.com/{full}")
        source, remote = opt(argv, "--source"), opt(argv, "--remote")
        if source and remote:
            if git("remote", "add", remote, f"https://github.com/{full}.git", cwd=source).returncode:
                return err(f'X Unable to add remote "{remote}"')
            if "--push" in argv:
                pushed = git("push", "--set-upstream", remote, "HEAD", cwd=source)
                if pushed.returncode:
                    return err(pushed.stderr)
        return 0
    if argv[:2] == ["secret", "list"]:
        names = sorted(state["secrets"].get(opt(argv, "--repo"), {}))
        print(json.dumps([{"name": n} for n in names]))
        return 0
    if argv[:2] == ["secret", "set"]:
        if "--body" in argv or "-b" in argv:
            return err("fake gh: secret values must come from stdin", 2)
        state["secrets"].setdefault(opt(argv, "--repo"), {})[argv[2]] = stdin
        save(state)
        return 0
    run = state["run"]
    if argv[:2] == ["workflow", "run"]:
        run["created_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        save(state)
        if run["print_url"]:
            print(f"https://github.com/{opt(argv, '--repo')}/actions/runs/{run['id']}")
        return 0
    if argv[:2] == ["run", "list"]:
        runs = [{"databaseId": run["id"], "createdAt": run["created_at"]}] if run.get("created_at") else []
        print(json.dumps(runs))
        return 0
    if argv[:2] == ["run", "watch"]:
        return 0 if run["conclusion"] == "success" else 1
    if argv[:2] == ["run", "view"]:
        print(json.dumps({"status": "completed", "conclusion": run["conclusion"],
                          "url": f"https://github.com/{opt(argv, '--repo')}/actions/runs/{argv[2]}",
                          "jobs": run["jobs"]}))
        return 0
    if argv[:2] == ["run", "download"]:
        dest = Path(opt(argv, "--dir"))
        video = dest / f"ytauto-{argv[2]}-1-video" / "20261214-120000-short" / "video.mp4"
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"fake mp4")
        logs = dest / f"ytauto-{argv[2]}-1" / "20261214-120000-short" / "run.log"
        logs.parent.mkdir(parents=True, exist_ok=True)
        logs.write_text("ok", encoding="utf-8")
        return 0
    return err(f"fake gh: unsupported command {argv}", 64)


sys.exit(main(sys.argv[1:]))
'''


Answer = str | Callable[[], str]


class Prompter:
    """Answers prompts by regular expression; an unexpected prompt fails the test.

    An answer list is consumed one item per prompt; its last item is repeated. A callable
    answer is called (to simulate something the user does at that moment) for its text.
    """

    def __init__(self, rules: Sequence[tuple[str, Answer | list[Answer]]]) -> None:
        self.rules = [(re.compile(pattern), list(a) if isinstance(a, list) else [a]) for pattern, a in rules]
        self.asked: list[str] = []

    def __call__(self, prompt: str = "") -> str:
        self.asked.append(prompt)
        for pattern, answers in self.rules:
            if pattern.search(prompt):
                answer = answers.pop(0) if len(answers) > 1 else answers[0]
                return answer() if callable(answer) else answer
        raise AssertionError(f"unexpected prompt: {prompt!r}")

    def count(self, pattern: str) -> int:
        return sum(1 for p in self.asked if re.search(pattern, p))


@dataclass
class World:
    """Everything a wizard run touches: project folder, fake gh, remotes, call log."""

    wiz: ModuleType
    tmp: Path
    project: Path
    remotes: Path
    state_path: Path
    log_path: Path
    opened_urls: list[str] = field(default_factory=list)
    opened_files: list[Path] = field(default_factory=list)
    key_checks: list[str] = field(default_factory=list)

    @property
    def state(self) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.state_path.read_text(encoding="utf-8"))
        return data

    def update_state(self, **changes: Any) -> None:
        data = self.state
        data.update(changes)
        self.state_path.write_text(json.dumps(data, indent=1), encoding="utf-8")

    def calls(self) -> list[dict[str, Any]]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]

    def calls_of(self, *prefix: str) -> list[dict[str, Any]]:
        return [c for c in self.calls() if c["argv"][: len(prefix)] == list(prefix)]

    def bare(self, full: str) -> Path:
        return self.remotes / f"{full}.git"

    def remote_file(self, full: str, path: str) -> str:
        return git("show", f"main:{path}", cwd=self.bare(full))

    def remote_head(self, full: str) -> str:
        return git("rev-parse", "main", cwd=self.bare(full))

    def answer(self, monkeypatch: pytest.MonkeyPatch, inputs: Prompter, secrets: Prompter | None = None) -> None:
        monkeypatch.setattr("builtins.input", inputs)
        monkeypatch.setattr(self.wiz.getpass, "getpass", secrets or Prompter([]))


def make_project(path: Path) -> None:
    """A small copy of the project: the files the wizard reads, plus a README."""
    for rel in ("config.yaml", ".gitignore", ".gitattributes", ".github/workflows/youtube.yml",
                "data/history.json"):
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / rel, target)
    (path / "README.md").write_text("# ytauto\n", encoding="utf-8")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    wiz = load_wizard()
    home = tmp_path / "home"
    (home / "Downloads").mkdir(parents=True)
    remotes = tmp_path / "remotes"
    remotes.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "gh"
    fake.write_text(f"#!{sys.executable}\n{FAKE_GH}", encoding="utf-8")
    fake.chmod(0o755)
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        f'[url "file://{remotes.as_posix()}/"]\n\tinsteadOf = https://github.com/\n'
        "[init]\n\tdefaultBranch = main\n",
        encoding="utf-8",
    )
    state_path = tmp_path / "gh-state.json"
    log_path = tmp_path / "gh-log.jsonl"
    state_path.write_text(json.dumps({
        "login": LOGIN, "user_id": USER_ID, "logged_in": True,
        "scopes": ["gist", "read:org", "repo", "workflow"],
        "repos": {}, "secrets": {}, "remotes_dir": str(remotes),
        "run": {"id": RUN_ID, "print_url": True, "conclusion": "success", "jobs": []},
    }), encoding="utf-8")
    project = tmp_path / "project"
    make_project(project)

    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                 "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
                 "EMAIL", wiz.CHILD_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("FAKE_GH_STATE", str(state_path))
    monkeypatch.setenv("FAKE_GH_LOG", str(log_path))

    w = World(wiz=wiz, tmp=tmp_path, project=project, remotes=remotes, state_path=state_path, log_path=log_path)
    monkeypatch.setattr(wiz, "ROOT", project)
    monkeypatch.setattr(wiz.time, "sleep", lambda seconds: None)

    def fake_open(url: str, *args: Any, **kwargs: Any) -> bool:
        w.opened_urls.append(url)
        return True

    monkeypatch.setattr(wiz.webbrowser, "open", fake_open)
    monkeypatch.setattr(wiz, "open_file", lambda path: w.opened_files.append(path))

    def fake_anthropic(key: str) -> str | None:
        w.key_checks.append(f"anthropic:{key}")
        return None

    def fake_pixabay(key: str) -> Any:
        w.key_checks.append(f"pixabay:{key}")
        return wiz.KeyCheck("ok")

    def fake_authorize(path: Path) -> tuple[str, str, str]:
        assert path.name == "client_secret_testclient.json"
        return YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN

    def fake_channel(client_id: str, client_secret: str, refresh: str) -> tuple[str, str]:
        assert (client_id, client_secret, refresh) == (YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN)
        return "Test Kanal", "UC0123456789"

    monkeypatch.setattr(wiz, "validate_anthropic_key", fake_anthropic)
    monkeypatch.setattr(wiz, "validate_pixabay_key", fake_pixabay)
    monkeypatch.setattr(wiz, "youtube_authorize", fake_authorize)
    monkeypatch.setattr(wiz, "youtube_channel", fake_channel)
    yield w


def write_client_secret(path: Path, kind: str = "installed", mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({kind: {"client_id": YT_CLIENT_ID, "client_secret": YT_CLIENT_SECRET,
                                       "redirect_uris": ["http://localhost"]}}), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def make_unrelated_remote(world: World, full: str, *, with_history: bool) -> str:
    """A non-empty 'GitHub' repo with its own, unrelated history. Returns its main commit."""
    bare = world.bare(full)
    bare.parent.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "--bare", "-b", "main", str(bare))
    work = world.tmp / f"work-{full.replace('/', '-')}"
    git("init", "-q", "-b", "main", str(work))
    (work / "other.txt").write_text("another project\n", encoding="utf-8")
    if with_history:
        (work / "data").mkdir()
        (work / "data" / "history.json").write_text(
            json.dumps({"version": 1, "entries": [{"topic": "old topic", "format": "short"}]}) + "\n",
            encoding="utf-8")
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "unrelated", cwd=work)
    git("push", "-q", str(bare), "main", cwd=work)
    data = world.state
    data["repos"][full] = {"permission": "ADMIN", "private": False}
    world.update_state(repos=data["repos"])
    return world.remote_head(full)


FIRST_RUN_INPUTS: list[tuple[str, Answer | list[Answer]]] = [
    (r"Hazır olunca Enter", ""),
    (r"Bu GitHub hesabı kullanılsın mı", ""),
    (r"Repo adı", "kanal"),
    (r"Public olsun mu", ""),
    (r"Giriş yapmış olunca Enter", ""),
    (r"Elinizde eski bir Pexels", ""),
    (r"Bu dosya kullanılsın mı", "e"),  # the JSON in Downloads is from this setup
    (r"Videolar bu kanala yüklensin mi", ""),
    (r"Yeni kanal konusu", "ancient history mysteries"),
    (r"Deneme videosu üretilsin mi", ""),
]
FIRST_RUN_SECRETS: list[tuple[str, Answer | list[Answer]]] = [
    (r"Anthropic API anahtarı", ANTHROPIC_KEY),
    (r"Pixabay API anahtarı", PIXABAY_KEY),
]


def assert_nothing_private(text: str) -> None:
    for value in PRIVATE_VALUES:
        assert value not in text


# --------------------------------------------------------------------------- full runs
@needs_posix
def test_full_setup_then_idempotent_rerun(world: World, monkeypatch: pytest.MonkeyPatch,
                                          capfd: pytest.CaptureFixture[str]) -> None:
    wiz = world.wiz
    write_client_secret(Path(os.environ["HOME"]) / "Downloads" / "client_secret_testclient.json")
    # Not logged in yet, and a token without the 'workflow' scope after login is fixed by refresh.
    world.update_state(logged_in=False, scopes=["gist", "read:org", "repo"])
    original_config = (world.project / "config.yaml").read_text(encoding="utf-8")

    inputs = Prompter(FIRST_RUN_INPUTS)
    world.answer(monkeypatch, inputs, Prompter(FIRST_RUN_SECRETS))
    assert wiz.main(["--no-venv"]) == 0
    out, err = capfd.readouterr()
    full = f"{LOGIN}/kanal"

    # GitHub login (browser flow, never with a token on the command line).
    login_calls = world.calls_of("auth", "login")
    assert login_calls and login_calls[0]["argv"] == [
        "auth", "login", "--hostname", "github.com", "--git-protocol", "https", "--web", "--scopes", "workflow"]
    assert world.calls_of("auth", "setup-git")

    # The repository was created from the project folder and pushed.
    (create,) = world.calls_of("repo", "create")
    argv = create["argv"]
    assert argv[2] == "kanal" and "--public" in argv and "--private" not in argv
    assert argv[argv.index("--source") + 1] == str(world.project)
    assert argv[argv.index("--remote") + 1] == "origin"
    assert "--push" in argv
    assert world.state["repos"][full]["private"] is False
    assert git("config", "--local", "user.email", cwd=world.project) == f"{USER_ID}+{LOGIN}@users.noreply.github.com"

    # Secrets: correct names, values only through stdin.
    expected = {"ANTHROPIC_API_KEY": ANTHROPIC_KEY, "PIXABAY_API_KEY": PIXABAY_KEY,
                "YT_CLIENT_ID": YT_CLIENT_ID, "YT_CLIENT_SECRET": YT_CLIENT_SECRET,
                "YT_REFRESH_TOKEN": YT_REFRESH_TOKEN}
    set_calls = world.calls_of("secret", "set")
    assert {c["argv"][2]: c["stdin"] for c in set_calls} == expected
    for call in set_calls:
        assert call["argv"] == ["secret", "set", call["argv"][2], "--repo", full, "--app", "actions"]
    assert world.state["secrets"][full] == expected
    assert world.key_checks == [f"anthropic:{ANTHROPIC_KEY}", f"pixabay:{PIXABAY_KEY}"]
    for call in world.calls():
        joined = "\n".join(call["argv"])
        for value in (*PRIVATE_VALUES, YT_CLIENT_ID):
            assert value not in joined, f"secret on the command line: {call['argv'][:3]}"

    # The niche change reached GitHub; nothing else in config.yaml changed.
    remote_config = world.remote_file(full, "config.yaml")
    assert yaml.safe_load(remote_config)["channel"]["niche"] == "ancient history mysteries"
    old_lines, new_lines = original_config.splitlines(), remote_config.splitlines()
    assert len(old_lines) == len(new_lines)
    changed = [i for i, (a, b) in enumerate(zip(old_lines, new_lines)) if a != b]
    assert len(changed) == 1 and new_lines[changed[0]] == '  niche: "ancient history mysteries"'

    # The dry-run Short was dispatched, watched, downloaded and opened.
    (dispatch,) = world.calls_of("workflow", "run")
    assert dispatch["argv"] == ["workflow", "run", "youtube.yml", "--repo", full, "--ref", "main",
                                "-f", "format=short", "-f", "dry_run=true"]
    assert ["run", "watch", str(RUN_ID), "--repo", full, "--exit-status", "--interval", "10"] in [
        c["argv"] for c in world.calls()]
    assert world.opened_files and world.opened_files[0].name == "video.mp4"
    assert world.opened_files[0].is_relative_to(world.project / "output" / f"deneme-{RUN_ID}")

    # The browser was sent to the right pages.
    for url in (wiz.URL_ANTHROPIC_KEYS, wiz.URL_PIXABAY_REGISTER, wiz.URL_PIXABAY_API_DOCS):
        assert url in world.opened_urls

    # Summary: schedule in Turkey time, the private-lock and verification warnings.
    assert "09:07 Türkiye saati  (06:07 UTC)  Shorts" in out
    assert "22:07 Türkiye saati  (19:07 UTC)  uzun video" in out
    assert wiz.URL_YT_AUDIT in out and wiz.URL_YT_VERIFY in out
    assert "reddedebilir" in out and "Claude kredisi" in out and "Disable workflow" in out
    assert "15 dakikadan uzun" in out
    assert "Pexels" in out
    assert_nothing_private(out + err)

    # ------------------------------------------------------------- second run
    # Meanwhile the bot committed a video to the history on GitHub, and the user edited a file.
    bot = world.tmp / "bot"
    git("clone", "-q", str(world.bare(full)), str(bot))
    history = {"version": 1, "entries": [{"topic": "bot topic", "format": "long"}]}
    (bot / "data" / "history.json").write_text(json.dumps(history) + "\n", encoding="utf-8")
    git("commit", "-q", "-am", "Update video history [skip ci]", cwd=bot)
    git("push", "-q", "origin", "main", cwd=bot)
    bot_commit = world.remote_head(full)
    (world.project / "README.md").write_text("# ytauto\n\nmy notes\n", encoding="utf-8")
    world.log_path.unlink()

    inputs2 = Prompter([
        (r"Bu GitHub hesabı kullanılsın mı", ""),
        (r"Değiştirmek ister misiniz", ""),
        (r"Elinizde eski bir Pexels", ""),
        (r"Yenilemek ister misiniz", ""),
        (r"Yeni kanal konusu", ""),
    ])
    world.answer(monkeypatch, inputs2)  # any secret prompt would fail the test
    assert wiz.main(["--no-venv", "--skip-test"]) == 0
    out2, err2 = capfd.readouterr()

    assert not world.calls_of("secret", "set")
    assert not world.calls_of("repo", "create")
    assert not world.calls_of("workflow", "run")
    assert inputs2.count(r"Repo adı") == 0
    assert inputs2.count(r"Değiştirmek ister misiniz") == 2  # Anthropic and Pixabay
    # The local change was put on top of the bot's commit: no force push, nothing lost.
    new_head = world.remote_head(full)
    assert new_head != bot_commit
    git("merge-base", "--is-ancestor", bot_commit, new_head, cwd=world.bare(full))
    assert "my notes" in world.remote_file(full, "README.md")
    assert "bot topic" in world.remote_file(full, "data/history.json")
    assert "bot topic" in (world.project / "data" / "history.json").read_text(encoding="utf-8")
    assert_nothing_private(out2 + err2)


@needs_posix
def test_failed_test_run_reports_url_and_failing_steps(world: World, monkeypatch: pytest.MonkeyPatch,
                                                       capfd: pytest.CaptureFixture[str]) -> None:
    jobs = [{"name": "video", "conclusion": "failure", "steps": [
        {"name": "Set up job", "conclusion": "success"},
        {"name": "Make and upload the video", "conclusion": "failure"},
    ]}]
    # This gh version does not print the run URL: the wizard must find the run in the list.
    world.update_state(run={"id": RUN_ID, "print_url": False, "conclusion": "failure", "jobs": jobs})
    world.answer(monkeypatch, Prompter([(r"Deneme videosu üretilsin mi", "")]))
    full = f"{LOGIN}/kanal"

    assert world.wiz.test_run(full) == "failed"
    out, err = capfd.readouterr()
    text = out + err
    assert f"https://github.com/{full}/actions/runs/{RUN_ID}" in text
    assert "video > Make and upload the video" in text
    assert "Set up job" not in text
    assert "Claude" in text
    assert world.calls_of("run", "list")
    assert not world.calls_of("run", "download")
    assert not world.opened_files


def test_watch_is_restarted_when_the_connection_drops(monkeypatch: pytest.MonkeyPatch) -> None:
    wiz = load_wizard()
    codes = [1, 0]  # the first `gh run watch` dies mid-run, the second one sees it finish
    states = [{"status": "in_progress"}, {"status": "completed", "conclusion": "success"}]
    calls: list[list[str]] = []

    def fake_watch(args: Sequence[str]) -> int:
        calls.append(list(args))
        return codes.pop(0)

    monkeypatch.setattr(wiz, "gh_interactive", fake_watch)
    monkeypatch.setattr(wiz, "run_details", lambda repo, run_id: states.pop(0))
    monkeypatch.setattr(wiz.time, "sleep", lambda seconds: None)
    assert wiz._watch_run("me/kanal", "5") == (0, {"status": "completed", "conclusion": "success"})
    assert calls == [["run", "watch", "5", "--repo", "me/kanal", "--exit-status", "--interval", "10"]] * 2


# --------------------------------------------------------------------------- existing repo safety
@needs_posix
def test_unrelated_existing_repo_is_left_alone_without_typed_confirmation(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    before = make_unrelated_remote(world, f"{LOGIN}/dolu", with_history=False)
    inputs = Prompter([
        (r"Repo adı", ["dolu", "yeni"]),
        (r"adını aynen yazın", "DOLU"),  # not the exact name: refused
        (r"Public olsun mu", "h"),
    ])
    world.answer(monkeypatch, inputs)

    assert world.wiz.setup_repo(LOGIN) == f"{LOGIN}/yeni"
    out, _ = capfd.readouterr()
    assert "DEĞİŞTİRİLİR" in out
    assert world.remote_head(f"{LOGIN}/dolu") == before
    assert world.remote_file(f"{LOGIN}/dolu", "other.txt") == "another project"
    (create,) = world.calls_of("repo", "create")
    assert "--private" in create["argv"] and "--public" not in create["argv"]
    assert world.state["repos"][f"{LOGIN}/yeni"]["private"] is True
    assert git("config", "--get", "remote.origin.url", cwd=world.project) == f"https://github.com/{LOGIN}/yeni.git"


@needs_posix
def test_unrelated_existing_repo_is_replaced_only_after_typing_its_name(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    full = f"{LOGIN}/dolu"
    before = make_unrelated_remote(world, full, with_history=True)
    world.answer(monkeypatch, Prompter([(r"Repo adı", "dolu"), (r"adını aynen yazın", "dolu")]))

    assert world.wiz.setup_repo(LOGIN) == full
    after = world.remote_head(full)
    # A normal fast-forward push on top of the old history (old files recoverable), no force.
    git("merge-base", "--is-ancestor", before, after, cwd=world.bare(full))
    tree = git("ls-tree", "-r", "--name-only", "main", cwd=world.bare(full)).splitlines()
    assert "config.yaml" in tree and "other.txt" not in tree
    # The channel's video history that was on GitHub is kept.
    assert "old topic" in world.remote_file(full, "data/history.json")
    assert not world.calls_of("repo", "create")


# --------------------------------------------------------------------------- Google client JSON
def test_first_setup_walks_through_google_cloud_and_uses_the_new_download(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    wiz = world.wiz
    downloads = Path(os.environ["HOME"]) / "Downloads"
    old = write_client_secret(downloads / "client_secret_unrelated.json", mtime=1_000_000)
    new = downloads / "client_secret_testclient.json"

    def download_json() -> str:
        write_client_secret(new)
        return ""

    inputs = Prompter([
        (r"Bu dosya kullanılsın mı", ""),  # first setup: Enter means "no, show me the steps"
        (r"Proje oluşunca Enter|Etkinleştirince Enter|Bitince Enter|In production' olunca Enter", ""),
        (r"JSON dosyasını indirince Enter", download_json),
    ])
    world.answer(monkeypatch, inputs)
    assert wiz.choose_client_secret() == new
    assert world.opened_urls == [wiz.URL_GCP_NEW_PROJECT, wiz.URL_GCP_YOUTUBE_API, wiz.URL_GCP_AUTH,
                                 wiz.URL_GCP_AUDIENCE, wiz.URL_GCP_NEW_CLIENT]
    out, _ = capfd.readouterr()
    assert wiz.URL_GCP_BRANDING in out and "Publish app" in out and "7 gün" in out
    assert "proje seçici" in out

    # Renewing the permission later: the JSON on disk is the default answer.
    world.opened_urls.clear()
    world.answer(monkeypatch, Prompter([(r"Bu dosya kullanılsın mı", "")]))
    assert wiz.choose_client_secret(renewing=True) == new
    assert old != new and not world.opened_urls


# --------------------------------------------------------------------------- pieces
def test_find_client_secret_picks_newest_valid_desktop_json(world: World) -> None:
    downloads = Path(os.environ["HOME"]) / "Downloads"
    write_client_secret(downloads / "client_secret_old.json", mtime=1_000_000)
    newest_desktop = write_client_secret(downloads / "client_secret_new.json", mtime=2_000_000)
    write_client_secret(downloads / "client_secret_web.json", kind="web", mtime=3_000_000)
    broken = downloads / "client_secret_broken.json"
    broken.write_text("{not json", encoding="utf-8")
    os.utime(broken, (4_000_000, 4_000_000))
    write_client_secret(downloads / "credentials.json", mtime=5_000_000)  # wrong name pattern

    assert world.wiz.find_client_secret() == newest_desktop
    assert world.wiz.find_client_secret(newer_than=2_500_000) is None
    in_project = write_client_secret(world.project / "client_secret_project.json", mtime=6_000_000)
    assert world.wiz.find_client_secret() == in_project


def test_set_niche_changes_only_the_niche_line(tmp_path: Path) -> None:
    wiz = load_wizard()
    config = tmp_path / "config.yaml"
    shutil.copyfile(REPO_ROOT / "config.yaml", config)
    original = config.read_text(encoding="utf-8")

    assert wiz.set_niche('space & "astronomy"\\ facts\n', config) is True
    edited = config.read_text(encoding="utf-8")
    old, new = yaml.safe_load(original), yaml.safe_load(edited)
    assert new["channel"]["niche"] == "space & 'astronomy' facts"
    old["channel"]["niche"] = new["channel"]["niche"]
    assert new == old
    diff = [(a, b) for a, b in zip(original.splitlines(), edited.splitlines()) if a != b]
    assert diff == [('  niche: "mind-blowing science, space and history facts"',
                     "  niche: \"space & 'astronomy' facts\"")]
    assert len(original.splitlines()) == len(edited.splitlines())

    assert wiz.set_niche("space & 'astronomy' facts", config) is False  # unchanged
    assert wiz.set_niche("   ", config) is False
    assert config.read_text(encoding="utf-8") == edited


def test_set_niche_keeps_comments_and_ignores_other_sections(tmp_path: Path) -> None:
    wiz = load_wizard()
    config = tmp_path / "config.yaml"
    text = ("other:\n  niche: \"not this one\"\nchannel:\n  # the topic\n"
            "  niche: old value   # keep me\n  audience: \"adults\"\n")
    config.write_text(text, encoding="utf-8")
    assert wiz.set_niche("new value", config) is True
    assert config.read_text(encoding="utf-8") == text.replace('old value   # keep me', '"new value"   # keep me')

    no_niche = tmp_path / "no_niche.yaml"
    no_niche.write_text("channel:\n  audience: x\n", encoding="utf-8")
    assert wiz.set_niche("anything", no_niche) is False


class FakeResponse:
    def __init__(self, status_code: int, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no JSON")
        return self._payload


@pytest.mark.parametrize(
    ("response", "status"),
    [
        (FakeResponse(200, {"total": 10, "totalHits": 10, "hits": []}), "ok"),
        (FakeResponse(400), "invalid"),
        (FakeResponse(401), "invalid"),
        (FakeResponse(403), "invalid"),
        (FakeResponse(429), "ok"),
        (FakeResponse(503), "unreachable"),
        (FakeResponse(200, ["unexpected"]), "unreachable"),
    ],
)
def test_validate_pixabay_key(monkeypatch: pytest.MonkeyPatch, response: FakeResponse, status: str) -> None:
    import requests

    wiz = load_wizard()
    seen: dict[str, Any] = {}

    def fake_get(url: str, params: dict[str, Any], timeout: Any) -> FakeResponse:
        seen.update(url=url, params=params)
        return response

    monkeypatch.setattr(requests, "get", fake_get)
    result = wiz.validate_pixabay_key(PIXABAY_KEY)
    assert result.status == status
    assert PIXABAY_KEY not in result.message
    assert seen["url"] == "https://pixabay.com/api/"
    assert seen["params"] == {"key": PIXABAY_KEY, "q": "nature", "per_page": 3, "safesearch": "true"}


@pytest.mark.parametrize("error", ["ConnectionError", "Timeout", "SSLError"])
def test_validate_pixabay_key_network_error_never_shows_the_key(monkeypatch: pytest.MonkeyPatch, error: str) -> None:
    import requests

    wiz = load_wizard()
    exc_type: type[Exception] = getattr(requests.exceptions, error)

    def fake_get(url: str, params: dict[str, Any], timeout: Any) -> FakeResponse:
        raise exc_type(f"HTTPSConnectionPool: Max retries exceeded with url: /api/?key={PIXABAY_KEY}&q=nature")

    monkeypatch.setattr(requests, "get", fake_get)
    result = wiz.validate_pixabay_key(PIXABAY_KEY)
    assert result.status == "unreachable"
    assert result.message.startswith("Pixabay:")
    assert PIXABAY_KEY not in result.message and "key=" not in result.message


def test_schedule_lines_convert_to_turkey_time() -> None:
    wiz = load_wizard()
    assert wiz.schedule_lines([(6, 7, "short"), (22, 7, "long"), (23, None, "short")]) == [
        "09:07 Türkiye saati  (06:07 UTC)  Shorts",
        "01:07 Türkiye saati  (22:07 UTC)  uzun video",
        "02:00 Türkiye saati  (23:00 UTC)  Shorts",
    ]


def test_venv_python_paths_and_debian_hint() -> None:
    wiz = load_wizard()
    base = Path("proj") / ".venv"
    assert wiz.venv_python(base, windows=True) == base / "Scripts" / "python.exe"
    assert wiz.venv_python(base, windows=False) == base / "bin" / "python"
    hint = wiz.venv_failure_hint("The virtual environment was not created successfully because ensurepip "
                                 "is not available.", system="Linux")
    assert "sudo apt install python3-venv" in hint
    assert wiz.venv_failure_hint("ensurepip", system="Darwin") == ""


def test_parse_github_repo_and_safe_url() -> None:
    wiz = load_wizard()
    assert wiz.parse_github_repo("https://github.com/me/kanal.git") == "me/kanal"
    assert wiz.parse_github_repo("git@github.com:me/kanal.git") == "me/kanal"
    assert wiz.parse_github_repo("https://github.com/me/kanal/") == "me/kanal"
    assert wiz.parse_github_repo("https://gitlab.com/me/kanal.git") is None
    assert wiz.safe_url("https://user:ghp_secret@github.com/me/kanal.git") == "https://github.com/me/kanal.git"


def test_ask_secret_masks_and_strips(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    wiz = load_wizard()
    monkeypatch.setattr(wiz.getpass, "getpass", lambda prompt: f'  "{ANTHROPIC_KEY}"  ')
    assert wiz.ask_secret("Anthropic API anahtarı") == ANTHROPIC_KEY
    wiz.info(f"echo {ANTHROPIC_KEY}")
    out = capsys.readouterr().out
    assert ANTHROPIC_KEY not in out and "echo ***" in out


# --------------------------------------------------------------------------- old GitHub CLI
@needs_posix
def test_old_github_cli_stops_before_any_github_step(world: World, monkeypatch: pytest.MonkeyPatch,
                                                     capfd: pytest.CaptureFixture[str]) -> None:
    # The version line of an old distribution package (too old for `gh secret list --json`).
    world.update_state(version_line="gh version 2.23.0+dfsg1 (2023-02-28 Debian 2.23.0+dfsg1-1)")
    world.answer(monkeypatch, Prompter([]))  # any question would fail the test
    assert world.wiz.main(["--no-venv"]) == 1
    _, err = capfd.readouterr()
    assert "(2.23)" in err and "en az 2.36" in err
    assert world.wiz.gh_upgrade_hint() in err
    assert [call["argv"] for call in world.calls()] == [["--version"]]  # no login, no repo


@pytest.mark.parametrize(("system", "expected"), [
    ("Windows", "winget upgrade -e --id GitHub.cli"),
    ("Darwin", "brew upgrade gh"),
    ("Linux", "https://github.com/cli/cli/blob/trunk/docs/install_linux.md"),
])
def test_gh_upgrade_hint_per_os(system: str, expected: str) -> None:
    assert expected in load_wizard().gh_upgrade_hint(system)


# --------------------------------------------------------------------------- Windows path limit, pip
def test_long_windows_project_path_is_refused_before_pip() -> None:
    wiz = load_wizard()
    # What "Extract All" on a OneDrive-for-Business desktop gives: 109 characters.
    deep = PureWindowsPath("C:\\Users\\ahmet.yilmaz\\OneDrive - Örnek Teknoloji A.Ş\\Masaüstü\\"
                           "youtube-automation-main\\youtube-automation-main")
    usual = PureWindowsPath("C:\\Users\\ahmet\\Downloads\\youtube-automation-main\\youtube-automation-main")
    problem = wiz.windows_venv_problem(deep / ".venv", windows=True, long_paths_enabled=False)
    assert problem is not None
    assert str(deep) in problem and f"({len(str(deep))} karakter)" in problem and "C:\\ytauto" in problem
    assert wiz.windows_venv_problem(usual / ".venv", windows=True, long_paths_enabled=False) is None
    assert wiz.windows_venv_problem(deep / ".venv", windows=True, long_paths_enabled=True) is None
    assert wiz.windows_venv_problem(deep / ".venv", windows=False, long_paths_enabled=False) is None
    # The boundary: every accepted folder leaves room for LONGEST_PACKAGE_PATH below site-packages.
    for length in range(60, 120):
        root = PureWindowsPath("C:\\" + "a" * (length - 3))
        accepted = wiz.windows_venv_problem(root / ".venv", windows=True, long_paths_enabled=False) is None
        deepest = root / ".venv" / "Lib" / "site-packages" / ("x" * wiz.LONGEST_PACKAGE_PATH)
        assert accepted == (len(str(deepest)) < wiz.WINDOWS_MAX_PATH), length


def _requirement_name(requirement: str) -> str:
    return re.split(r"[\s<>=!~;\[(]", requirement.strip(), maxsplit=1)[0].lower().replace("_", "-")


def test_longest_package_path_covers_the_installed_packages() -> None:
    """LONGEST_PACKAGE_PATH must stay above the longest file pip puts below site-packages.

    Checked over the wizard's packages and everything they pull in (as installed here).
    """
    wiz = load_wizard()
    todo = [_requirement_name(r) for r in wiz.VENV_PACKAGES]
    seen: set[str] = set()
    longest, where = 0, ""
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        try:
            dist = importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError:
            continue
        todo.extend(_requirement_name(r) for r in dist.requires or [] if "extra ==" not in r)
        for item in dist.files or []:
            rel = str(item).replace("\\", "/")
            if not rel.startswith("..") and "__pycache__" not in rel and len(rel) > longest:
                longest, where = len(rel), rel
    if longest == 0:
        pytest.skip("the wizard's packages are not installed")
    assert longest <= wiz.LONGEST_PACKAGE_PATH, where


def test_ensure_venv_stops_on_a_long_windows_path_before_making_anything(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wiz = load_wizard()
    monkeypatch.setattr(wiz, "ROOT", tmp_path)
    monkeypatch.delenv(wiz.CHILD_ENV, raising=False)
    monkeypatch.setattr(wiz, "running_in_project_venv", lambda: False)
    monkeypatch.setattr(wiz, "windows_venv_problem", lambda venv: f"yol çok uzun: {venv}")

    def nothing_may_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"unexpected command: {args}")

    monkeypatch.setattr(wiz.subprocess, "run", nothing_may_run)
    with pytest.raises(wiz.SetupError, match="yol çok uzun"):
        wiz.ensure_venv_and_reexec([])
    assert not (tmp_path / ".venv").exists()


def test_failed_pip_install_explains_the_cause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wiz = load_wizard()
    monkeypatch.setattr(wiz, "ROOT", tmp_path)
    monkeypatch.delenv(wiz.CHILD_ENV, raising=False)
    monkeypatch.setattr(wiz, "running_in_project_venv", lambda: False)
    monkeypatch.setattr(wiz, "windows_venv_problem", lambda venv: None)
    monkeypatch.setattr(wiz, "_venv_usable", lambda py: True)
    pip_output = ("ERROR: Could not install packages due to an OSError: [Errno 2] No such file or directory: "
                  "'C:\\\\x\\\\.venv\\\\Lib\\\\site-packages\\\\anthropic\\\\types\\\\x.py'\n"
                  "HINT: This error might have occurred since this system does not have Windows Long Path "
                  "support enabled. You can find information on how to enable this at "
                  "https://pip.pypa.io/warnings/enable-long-paths\n")
    monkeypatch.setattr(wiz, "run", lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, "", pip_output))
    with pytest.raises(wiz.SetupError) as info:
        wiz.ensure_venv_and_reexec([])
    message = str(info.value)
    assert message.startswith("Paketler yüklenemedi. Dosya yolu Windows için çok uzun")
    assert "C:\\ytauto" in message and "İnternet" not in message and "enable-long-paths" in message
    assert not (tmp_path / ".venv" / ".ytauto-setup-ok").exists()


@pytest.mark.parametrize(("output", "windows", "expected"), [
    ("ERROR: Could not install packages due to an OSError: [Errno 2] No such file or directory: 'C:\\\\a'",
     True, "C:\\ytauto"),
    ("HINT: ... does not have Windows Long Path support enabled.", False, "C:\\ytauto"),
    (("WARNING: Retrying (Retry(total=4, connect=None, read=None, redirect=None, status=None)) after connection "
      "broken by 'NewConnectionError(...)': /simple/anthropic/\nERROR: Could not find a version that satisfies "
      "the requirement anthropic<3,>=2.20 (from versions: none)"), False, "İnternet bağlantınızı"),
    ("SSLError(SSLCertVerificationError(1, '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed'))",
     True, "İnternet bağlantınızı"),
    ("ERROR: Could not install packages due to an OSError: [Errno 28] No space left on device", False, "Diskte yer"),
    ("ERROR: Could not install packages due to an OSError: [WinError 5] Access is denied: 'C:\\\\a\\\\b.pyd'",
     True, "kapatın"),
    ("ERROR: Could not install packages due to an OSError: [Errno 2] No such file or directory: '/tmp/x'",
     False, "Claude'a"),
])
def test_pip_failure_hint(output: str, windows: bool, expected: str) -> None:
    hint = load_wizard().pip_failure_hint(output, windows=windows)
    assert expected in hint
    if expected != "İnternet bağlantınızı":
        assert "İnternet bağlantınızı kontrol edip tekrar deneyin" not in hint


# --------------------------------------------------------------------------- Ctrl+C during waits
def test_run_interruptibly_passes_results_and_errors_through() -> None:
    wiz = load_wizard()
    threads: list[str] = []

    def work() -> int:
        threads.append(threading.current_thread().name)
        return 42

    assert wiz.run_interruptibly(work, name="test-helper") == 42
    assert threads == ["test-helper"]

    class Boom(Exception):
        pass

    def broken() -> int:
        raise Boom("from the helper thread")

    with pytest.raises(Boom, match="from the helper thread"):
        wiz.run_interruptibly(broken)


def test_ctrl_c_stops_a_blocking_wait_at_once() -> None:
    """Like Ctrl+C on Windows: the interrupt is only seen between the short waits."""
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("Ctrl+C is delivered to the main thread")
    if signal.getsignal(signal.SIGINT) is not signal.default_int_handler:
        pytest.skip("Python's own Ctrl+C handler is not active")
    wiz = load_wizard()
    release = threading.Event()

    def blocking() -> str:  # stands in for the local server that waits for Google's redirect
        release.wait(60)
        return "too late"

    timer = threading.Timer(0.3, _thread.interrupt_main)
    started = time.monotonic()
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            wiz.run_interruptibly(blocking)
    finally:
        release.set()
        timer.cancel()
    assert time.monotonic() - started < 10


def test_youtube_authorize_waits_for_google_in_a_helper_thread(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    flow_module = pytest.importorskip("google_auth_oauthlib.flow")

    wiz = load_wizard()
    helper = wiz.load_token_helper()
    secret = write_client_secret(tmp_path / "client_secret_testclient.json")
    seen: dict[str, Any] = {}

    class FakeCredentials:
        def __init__(self) -> None:
            self.client_id = YT_CLIENT_ID
            self.client_secret = YT_CLIENT_SECRET
            self.refresh_token = YT_REFRESH_TOKEN
            self.granted_scopes = list(helper.SCOPES)

    class FakeFlow:
        def run_local_server(self, **kwargs: Any) -> FakeCredentials:
            seen["thread"] = threading.current_thread()
            seen["kwargs"] = kwargs
            return FakeCredentials()

    def from_client_secrets_file(path: str, scopes: Sequence[str]) -> FakeFlow:
        seen["path"], seen["scopes"] = path, list(scopes)
        return FakeFlow()

    monkeypatch.setattr(flow_module.InstalledAppFlow, "from_client_secrets_file",
                        staticmethod(from_client_secrets_file))
    monkeypatch.setattr(wiz, "browser_available", lambda: False)
    monkeypatch.setenv("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    monkeypatch.setattr("builtins.input", Prompter([(r"Tarayıcıyı açmak için Enter", "")]))

    assert wiz.youtube_authorize(secret) == (YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN)
    assert seen["thread"] is not threading.main_thread()
    assert seen["path"] == str(secret) and seen["scopes"] == list(helper.SCOPES)
    kwargs = seen["kwargs"]
    assert kwargs["timeout_seconds"] == wiz.OAUTH_TIMEOUT_SECONDS
    assert (kwargs["port"], kwargs["open_browser"], kwargs["access_type"], kwargs["prompt"]) == (
        0, False, "offline", "consent")


# --------------------------------------------------------------------------- conflicts with GitHub
NICHE_LINE = '  niche: "mind-blowing science, space and history facts"'


def push_github_edit(world: World, full: str, path: str, old: str, new: str) -> str:
    """Commit an edit directly on 'GitHub' (like the web editor does). Returns the new main commit."""
    work = world.tmp / f"github-edit-{len(list(world.tmp.glob('github-edit-*')))}"
    git("clone", "-q", str(world.bare(full)), str(work))
    target = work / path
    text = target.read_text(encoding="utf-8")
    assert old in text
    target.write_text(text.replace(old, new, 1), encoding="utf-8")
    git("commit", "-q", "-am", f"Update {path}", cwd=work)
    git("push", "-q", "origin", "main", cwd=work)
    return world.remote_head(full)


@needs_posix
def test_conflict_with_github_is_resolved_by_keeping_githubs_version(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    wiz = world.wiz
    full = f"{LOGIN}/kanal"
    world.answer(monkeypatch, Prompter([(r"Repo adı", "kanal"), (r"Public olsun mu", "")]))
    assert wiz.setup_repo(LOGIN) == full
    # config.yaml is edited on GitHub and, differently, on this computer.
    github_head = push_github_edit(world, full, "config.yaml", NICHE_LINE, '  niche: "github niche"')
    config = world.project / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace(NICHE_LINE, '  niche: "local niche"'),
                      encoding="utf-8")
    capfd.readouterr()

    # Saying no stops the wizard and says how to go on; nothing is lost or left half-done.
    world.answer(monkeypatch, Prompter([(r"GitHub'daki hâl kullanılsın mı", "")]))
    with pytest.raises(wiz.SetupError, match="sorusuna 'e' deyin"):
        wiz.setup_repo(LOGIN)
    out, _ = capfd.readouterr()
    assert "çakışıyor" in out and "config.yaml" in out
    assert world.remote_head(full) == github_head
    assert '"local niche"' in config.read_text(encoding="utf-8")
    assert not (world.project / ".git" / "rebase-merge").exists()
    assert not (world.project / ".git" / "rebase-apply").exists()

    # The next run asks again; agreeing puts the local state in a backup branch and goes on.
    inputs = Prompter([(r"GitHub'daki hâl kullanılsın mı", "e")])
    world.answer(monkeypatch, inputs)
    assert wiz.setup_repo(LOGIN) == full
    assert inputs.count(r"GitHub'daki hâl kullanılsın mı") == 1
    assert world.remote_head(full) == github_head  # GitHub's version was not overwritten
    assert git("rev-parse", "HEAD", cwd=world.project) == github_head
    assert '"github niche"' in config.read_text(encoding="utf-8")
    (backup,) = git("branch", "--list", "yedek-*", "--format=%(refname:short)", cwd=world.project).splitlines()
    assert '"local niche"' in git("show", f"{backup}:config.yaml", cwd=world.project)
    assert backup in capfd.readouterr().out

    # No longer stuck: the next run needs no answer at all.
    world.answer(monkeypatch, Prompter([]))
    assert wiz.setup_repo(LOGIN) == full


@needs_posix
def test_niche_change_is_made_on_githubs_newest_config(world: World, monkeypatch: pytest.MonkeyPatch,
                                                      capfd: pytest.CaptureFixture[str]) -> None:
    wiz = world.wiz
    full = f"{LOGIN}/kanal"
    world.answer(monkeypatch, Prompter([(r"Repo adı", "kanal"), (r"Public olsun mu", "")]))
    wiz.setup_repo(LOGIN)
    # Edited on GitHub after the wizard pushed: the same line, and the next one.
    push_github_edit(world, full, "config.yaml", NICHE_LINE + '\n  # EN: Who the videos are for. / TR: Hedef '
                     'izleyici kitlesi.\n  audience: "curious adults"',
                     '  niche: "github niche"\n  # EN: Who the videos are for. / TR: Hedef izleyici kitlesi.\n'
                     '  audience: "teenagers"')
    world.answer(monkeypatch, Prompter([(r"Yeni kanal konusu", "ancient history mysteries")]))  # no conflict
    wiz.niche_step(full)
    remote = yaml.safe_load(world.remote_file(full, "config.yaml"))
    assert remote["channel"]["niche"] == "ancient history mysteries"
    assert remote["channel"]["audience"] == "teenagers"
    assert "Kanal konusu güncellendi" in capfd.readouterr().out


# --------------------------------------------------------------------------- Anthropic key check
def _anthropic_answer(status: int, body: dict[str, Any]) -> Callable[[Any], Any]:
    import httpx2

    def handler(request: Any) -> Any:
        return httpx2.Response(status, json=body, headers={"request-id": "req_test", "x-should-retry": "false"})

    return handler


def _check_key_against(monkeypatch: pytest.MonkeyPatch, status: int, body: dict[str, Any]) -> str | None:
    """validate_anthropic_key with the real SDK, against an in-memory API answer."""
    anthropic = pytest.importorskip("anthropic")
    import httpx2

    wiz = load_wizard()
    real_client = anthropic.Anthropic

    def client(**kwargs: Any) -> Any:
        transport = httpx2.MockTransport(_anthropic_answer(status, body))
        return real_client(**kwargs, http_client=httpx2.Client(transport=transport))

    monkeypatch.setattr(anthropic, "Anthropic", client)
    result: str | None = wiz.validate_anthropic_key(ANTHROPIC_KEY)
    return result


def _api_error(kind: str, message: str, error_code: str | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"type": kind, "message": message}
    if error_code is not None:
        error["details"] = {"error_code": error_code}
    return {"type": "error", "error": error, "request_id": "req_test"}


CREDIT_TEXT = "Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing."


@pytest.mark.parametrize(("status", "body", "expected"), [
    (400, _api_error("invalid_request_error", CREDIT_TEXT), "kredi yok"),
    (402, _api_error("billing_error", CREDIT_TEXT), "kredi yok"),
    (402, _api_error("billing_error", "Payment required."), "kredi yok"),
    (400, _api_error("billing_error", "Billing problem."), "kredi yok"),
    (429, _api_error("rate_limit_error", "Monthly limit.", "enforced_spend_limit_reached"), "kullanım sınırına"),
    (401, _api_error("authentication_error", "invalid x-api-key"), "Anahtar geçersiz"),
    (400, _api_error("invalid_request_error", "Something else."), "isteği reddetti"),
])
def test_anthropic_key_check_explains_account_problems(monkeypatch: pytest.MonkeyPatch, status: int,
                                                       body: dict[str, Any], expected: str) -> None:
    problem = _check_key_against(monkeypatch, status, body)
    assert problem is not None and expected in problem
    assert ANTHROPIC_KEY not in problem


@pytest.mark.parametrize(("status", "body"), [
    (200, {"id": "msg_test", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
           "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "stop_sequence": None,
           "usage": {"input_tokens": 9, "output_tokens": 2}}),
    (429, _api_error("rate_limit_error", "Too many requests.")),  # valid key, just busy right now
])
def test_anthropic_key_check_accepts_a_working_key(monkeypatch: pytest.MonkeyPatch, status: int,
                                                   body: dict[str, Any]) -> None:
    assert _check_key_against(monkeypatch, status, body) is None


# --------------------------------------------------------------------------- Google errors
def _api_disabled_error() -> Exception:
    import httplib2
    from googleapiclient.errors import HttpError

    message = ("YouTube Data API v3 has not been used in project 123456789012 before or it is disabled. "
               "Enable it by visiting https://console.developers.google.com/apis/api/youtube.googleapis.com/"
               "overview?project=123456789012 then retry. If you enabled this API recently, wait a few minutes "
               "for the action to propagate to our systems and retry.")
    body = {"error": {
        "code": 403, "message": message, "status": "PERMISSION_DENIED",
        "errors": [{"message": message, "domain": "usageLimits", "reason": "accessNotConfigured",
                    "extendedHelp": "https://console.developers.google.com"}],
        "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "SERVICE_DISABLED",
                     "domain": "googleapis.com",
                     "metadata": {"service": "youtube.googleapis.com", "consumer": "projects/123456789012",
                                  "activationUrl": "https://console.developers.google.com/apis/api/"
                                                   "youtube.googleapis.com/overview?project=123456789012"}}],
    }}
    return HttpError(httplib2.Response({"status": "403"}), json.dumps(body).encode(),
                     uri="https://youtube.googleapis.com/youtube/v3/channels?part=snippet&mine=true&alt=json")


def test_oauth_hint_for_youtube_api_not_enabled() -> None:
    wiz = load_wizard()
    exc = _api_disabled_error()
    hint = wiz.oauth_hint(f"{type(exc).__name__}: {exc}")
    assert "YouTube Data API v3" in hint and "B adımı" in hint
    assert "https://console.developers.google.com/apis/api/youtube.googleapis.com/overview?project=123456789012" in hint
    assert "tekrar dene" in hint
    assert "Enable" in wiz.oauth_hint("HttpError: accessNotConfigured")  # no URL: the generic page
    assert wiz.URL_GCP_YOUTUBE_API in wiz.oauth_hint("HttpError: accessNotConfigured")


@needs_posix
def test_youtube_step_explains_a_disabled_api_and_retries(world: World, monkeypatch: pytest.MonkeyPatch,
                                                          capfd: pytest.CaptureFixture[str]) -> None:
    wiz = world.wiz
    write_client_secret(Path(os.environ["HOME"]) / "Downloads" / "client_secret_testclient.json")
    failures = [_api_disabled_error()]

    def channel(client_id: str, client_secret: str, refresh: str) -> tuple[str, str]:
        if failures:
            raise failures.pop()
        return "Test Kanal", "UC0123456789"

    monkeypatch.setattr(wiz, "youtube_channel", channel)
    inputs = Prompter([(r"Bu dosya kullanılsın mı", "e"), (r"Ne yapalım", "1"),
                       (r"Videolar bu kanala yüklensin mi", "")])
    world.answer(monkeypatch, inputs)
    have: set[str] = set()
    wiz.youtube_step(f"{LOGIN}/kanal", have)
    out, _ = capfd.readouterr()
    assert "bu JSON dosyasının ait olduğu Google Cloud projesinde açık değil" in out
    assert "overview?project=123456789012" in out
    assert inputs.count(r"Ne yapalım") == 1
    assert set(wiz.YOUTUBE_SECRETS) <= have


# --------------------------------------------------------------------------- macOS folder access
def test_mac_folder_access_note_is_shown_once_and_only_on_macos(capsys: pytest.CaptureFixture[str]) -> None:
    wiz = load_wizard()
    wiz.mac_folder_access_note("Linux")
    wiz.mac_folder_access_note("Windows")
    assert capsys.readouterr().out == ""
    wiz.mac_folder_access_note("Darwin")
    wiz.mac_folder_access_note("Darwin")
    out = capsys.readouterr().out
    assert out.count("İzin Ver") == 1 and "İndirilenler" in out


class _LockedPath(type(Path())):  # type: ignore[misc]
    """A path whose file the OS refuses to open (like macOS privacy protection)."""

    def open(self, *args: Any, **kwargs: Any) -> Any:
        raise PermissionError(1, "Operation not permitted", str(self))


def test_unreadable_client_json_gets_a_turkish_hint(tmp_path: Path) -> None:
    wiz = load_wizard()
    path = write_client_secret(tmp_path / "client_secret_testclient.json")
    locked = _LockedPath(path)
    mac = wiz.unreadable_file_problem(locked, "Darwin")
    assert mac is not None and "Gizlilik ve Güvenlik" in mac and "Files and Folders" in mac
    assert "proje klasörüne" in mac
    other = wiz.unreadable_file_problem(locked, "Linux")
    assert other is not None and "okuma izni yok" in other and "Gizlilik" not in other
    assert wiz.unreadable_file_problem(path, "Darwin") is None
    assert wiz.unreadable_file_problem(tmp_path / "missing.json", "Darwin") is None


def test_dropped_json_macos_refuses_then_found_in_the_project_folder(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    wiz = world.wiz
    downloads = Path(os.environ["HOME"]) / "Downloads"
    dropped = write_client_secret(downloads / "client_secret_testclient.json", mtime=1_000_000)
    monkeypatch.setattr(wiz, "clean_dropped_path", lambda text: _LockedPath(text))
    monkeypatch.setattr(wiz.platform, "system", lambda: "Darwin")
    moved: list[Path] = []

    def move_to_project() -> str:  # what the hint asks for: the file moves into the project folder
        target = world.project / dropped.name
        shutil.move(str(dropped), target)
        os.utime(target, (1_000_000, 1_000_000))
        moved.append(target)
        return ""

    inputs = Prompter([
        (r"Proje oluşunca Enter|Etkinleştirince Enter|Bitince Enter|In production' olunca Enter", ""),
        (r"JSON dosyasını indirince Enter", ""),
        (r"sürükleyip bırakın", [str(dropped), move_to_project]),
        (r"Bu dosya kullanılsın mı", "e"),
    ])
    world.answer(monkeypatch, inputs)
    monkeypatch.setattr(wiz, "find_client_secret", _without_downloads(wiz.find_client_secret, downloads))
    assert wiz.choose_client_secret(offer_found=False) == moved[0]
    out, err = capfd.readouterr()
    assert "Gizlilik ve Güvenlik" in err  # the refusal was explained
    assert "İzin Ver" in out  # the note before the first search


def _without_downloads(find: Callable[..., Path | None], downloads: Path) -> Callable[..., Path | None]:
    """find_client_secret as if macOS kept the wizard out of the Downloads folder."""

    def find_outside(newer_than: float | None = None) -> Path | None:
        found = find(newer_than=newer_than)
        return None if found is not None and found.parent == downloads else found

    return find_outside


# --------------------------------------------------------------------------- launchers
def _git_tracked_mode(path: Path) -> str | None:
    if shutil.which("git") is None:
        return None
    inside = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=REPO_ROOT,
                            capture_output=True, text=True, check=False)
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return None
    listed = subprocess.run(["git", "ls-files", "-s", "--", path.name], cwd=REPO_ROOT,
                            capture_output=True, text=True, check=False)
    return listed.stdout.split()[0] if listed.stdout.strip() else ""


def test_shell_launchers_parse_with_bash() -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not installed")
    for script in (SH, COMMAND):
        proc = subprocess.run([bash, "-n", str(script)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"{script.name}: {proc.stderr}"


@pytest.mark.parametrize("script", [SH, COMMAND], ids=lambda p: p.name)
def test_shell_launchers_have_lf_endings_and_exec_bit(script: Path) -> None:
    data = script.read_bytes()
    assert b"\r" not in data
    assert data.startswith(b"#!/") and data.endswith(b"\n")
    mode = _git_tracked_mode(script)
    if mode is None:
        pytest.skip("not a git checkout")
    assert mode == "100755", f"{script.name} must be tracked with the exec bit (git update-index --chmod=+x)"


def test_windows_launcher_is_crlf_ascii_batch() -> None:
    data = BAT.read_bytes()
    assert data.endswith(b"\r\n")
    assert re.search(rb"(?<!\r)\n", data) is None, "bare LF line ending"
    assert re.search(rb"\r(?!\n)", data) is None, "bare CR"
    assert all(byte < 128 for byte in data), "cmd.exe batch files must stay ASCII"
    text = data.decode("ascii")
    lines = text.split("\r\n")
    assert lines[0] == "@echo off"
    for needed in ('chcp 65001 >nul', 'cd /d "%~dp0"', 'py -3 -c', 'python -c', 'where git', 'where gh',
                   'where winget', 'winget install -e --id Python.Python.3.12',
                   'winget install -e --id Git.Git', 'winget install -e --id GitHub.cli',
                   '%PY% scripts\\kurulum.py %*', 'pause'):
        assert needed in text, needed
    assert text.count("--accept-source-agreements --accept-package-agreements") == 3
    # No parenthesised blocks (their %VAR% would be expanded too early) and every goto has a label.
    code = [line.strip() for line in lines if line.strip() and not line.strip().lower().startswith("rem")]
    for line in code:
        assert not line.endswith("(") and not line.startswith(")"), line
    labels = {line[1:].lower() for line in code if line.startswith(":")}
    for target in re.findall(r"goto :(\w+)", text):
        assert target.lower() in labels, target


def test_gitattributes_pin_launcher_line_endings() -> None:
    rules = (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert re.search(r"^\*\.bat\s+text\s+eol=crlf$", rules, re.M)
    assert re.search(r"^\*\.sh\s+text\s+eol=lf$", rules, re.M)
    assert re.search(r"^\*\.command\s+text\s+eol=lf$", rules, re.M)
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".venv/" in gitignore and "output/" in gitignore
