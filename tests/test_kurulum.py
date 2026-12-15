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
GEMINI_KEY = "AIzaSyD-TESTKEY_" + "c" * 23  # 39 characters, like a real Google API key
ANTHROPIC_KEY = "sk-ant-api03-TESTKEY-" + "a" * 40  # an old secret from before Gemini
PIXABAY_KEY = "48151623-0123456789abcdef01234"
PEXELS_KEY = "pexelsTESTkey" + "b" * 30
YT_CLIENT_ID = "1234-testclient.apps.googleusercontent.com"
YT_CLIENT_SECRET = "GOCSPX-test-client-secret-value"
YT_REFRESH_TOKEN = "1//0test-refresh-token-" + "x" * 30
# Values that must never be printed or put on a command line.
PRIVATE_VALUES = (GEMINI_KEY, ANTHROPIC_KEY, PIXABAY_KEY, PEXELS_KEY, YT_CLIENT_SECRET, YT_REFRESH_TOKEN)
RUN_ID = 777
REPO_DESCRIPTION = "Otomatik YouTube kanalı (ytauto)"  # what the wizard gives every repo it creates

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
    if argv[:2] == ["repo", "list"]:
        owner, fields = argv[2], opt(argv, "--json").split(",")
        limit = int(opt(argv, "--limit") or 30)
        items = []
        for full, repo in state["repos"].items():
            if full.split("/")[0] != owner:
                continue
            values = {"name": full.split("/")[1], "nameWithOwner": full,
                      "description": repo.get("description", ""), "isFork": repo.get("isFork", False),
                      "isArchived": repo.get("isArchived", False), "pushedAt": repo.get("pushedAt")}
            items.append({f: values[f] for f in fields})
        print(json.dumps(items[:limit]))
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
        state["repos"][full] = {"permission": "ADMIN", "private": "--private" in argv,
                                "description": opt(argv, "--description") or "",
                                "pushedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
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
    if argv[:2] == ["secret", "delete"]:
        if opt(argv, "--app") != "actions":
            return err("fake gh: --app actions is required", 2)
        stored = state["secrets"].get(opt(argv, "--repo"), {})
        if argv[2] not in stored:
            return err(f"failed to delete secret {argv[2]}: HTTP 404: Not Found")
        del stored[argv[2]]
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
        writer = "Claude (claude-opus-5-5), PAID" if run.get("paid") else "Gemini (gemini-4-hydrogen), free"
        result = {"run_id": "20261214-120000-short", "format": "short", "title": "T", "topic": "t",
                  "dry_run": True, "script_writer": writer, "script_paid": bool(run.get("paid"))}
        (logs.parent / "result.json").write_text(json.dumps(result), encoding="utf-8")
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
        self.kwargs: list[dict[str, Any]] = []

    def __call__(self, prompt: str = "", **kwargs: Any) -> str:
        self.asked.append(prompt)
        self.kwargs.append(kwargs)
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
    clipboard: str | None = None  # what the (fake) clipboard holds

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

    def fake_gemini(key: str) -> Any:
        w.key_checks.append(f"gemini:{key}")
        return wiz.KeyCheck("ok")

    def fake_pixabay(key: str) -> Any:
        w.key_checks.append(f"pixabay:{key}")
        return wiz.KeyCheck("ok")

    def fake_authorize(path: Path) -> tuple[str, str, str]:
        assert path.name == "client_secret_testclient.json"
        return YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN

    def fake_channel(client_id: str, client_secret: str, refresh: str) -> tuple[str, str]:
        assert (client_id, client_secret, refresh) == (YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN)
        return "Test Kanal", "UC0123456789"

    monkeypatch.setattr(wiz, "validate_gemini_key", fake_gemini)
    monkeypatch.setattr(wiz, "read_clipboard", lambda: w.clipboard)  # never the real clipboard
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
    (r"Gemini API anahtarı", GEMINI_KEY),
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
    expected = {"GEMINI_API_KEY": GEMINI_KEY, "PIXABAY_API_KEY": PIXABAY_KEY,
                "YT_CLIENT_ID": YT_CLIENT_ID, "YT_CLIENT_SECRET": YT_CLIENT_SECRET,
                "YT_REFRESH_TOKEN": YT_REFRESH_TOKEN}
    set_calls = world.calls_of("secret", "set")
    assert {c["argv"][2]: c["stdin"] for c in set_calls} == expected
    for call in set_calls:
        assert call["argv"] == ["secret", "set", call["argv"][2], "--repo", full, "--app", "actions"]
    assert world.state["secrets"][full] == expected
    assert world.key_checks == [f"gemini:{GEMINI_KEY}", f"pixabay:{PIXABAY_KEY}"]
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
    for url in (wiz.URL_GEMINI_KEYS, wiz.URL_PIXABAY_REGISTER, wiz.URL_PIXABAY_API_DOCS):
        assert url in world.opened_urls

    # Summary: schedule in Turkey time, the private-lock and verification warnings.
    assert "09:07 Türkiye saati  (06:07 UTC)  Shorts" in out
    assert "22:07 Türkiye saati  (19:07 UTC)  uzun video" in out
    assert wiz.URL_YT_AUDIT in out and wiz.URL_YT_VERIFY in out
    assert "reddedebilir" in out and "Disable workflow" in out
    assert "aylık ücret 0" in out and "faturalandırma (billing) EKLEMEYİN" in out
    assert "ürünlerini geliştirmek" in out  # the free tier's data use is mentioned
    assert "Claude" not in out and "$" not in out  # no paid service is left in the texts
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
    assert inputs2.count(r"Değiştirmek ister misiniz") == 2  # Gemini and Pixabay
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


# --------------------------------------------------------------------------- updating an earlier setup
def add_ytauto_files(path: Path, version: str) -> None:
    """The files that mark a ytauto project, plus the shell launchers (mode 644, like a ZIP on Windows)."""
    for rel, text in (("scripts/kurulum.py", f"# wizard {version}\n"),
                      ("src/ytauto/__init__.py", f'__version__ = "{version}"\n'),
                      ("kurulum.sh", f"#!/usr/bin/env bash\necho {version}\n"),
                      ("KURULUM.command", f"#!/bin/bash\necho {version}\n")):
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        target.chmod(0o644)


def make_earlier_setup(world: World, full: str, *, config: str | None = None, niche: str | None = None,
                       history_topic: str | None = None, pushed_at: str = "2026-12-01T10:00:00Z",
                       source: Path | None = None, executable: bool = False) -> str:
    """A repo like the one an earlier run of the wizard made from Windows (launchers 100644):
    root commit "ytauto kurulumu", then optionally config.yaml edited on GitHub (``config``),
    a niche change and a bot history commit. Returns its main commit."""
    bare = world.bare(full)
    bare.parent.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "--bare", "-b", "main", str(bare))
    work = world.tmp / f"earlier-{full.replace('/', '-')}"
    if source is not None:
        shutil.copytree(source, work, ignore=shutil.ignore_patterns(".git"))
    else:
        make_project(work)
        add_ytauto_files(work, "1.0")
    git("init", "-q", "-b", "main", str(work))
    git("config", "core.fileMode", "false", cwd=work)
    git("add", "-A", cwd=work)
    if executable:
        git("update-index", "--chmod=+x", "kurulum.sh", "KURULUM.command", cwd=work)
    git("commit", "-q", "-m", "ytauto kurulumu", cwd=work)
    if config is not None:
        (work / "config.yaml").write_text(config, encoding="utf-8")
        git("commit", "-q", "-am", "Update config.yaml", cwd=work)
    if niche is not None:
        assert world.wiz.set_niche(niche, work / "config.yaml")
        git("commit", "-q", "-am", f"Kanal konusu: {niche}", cwd=work)
    if history_topic is not None:
        history = {"version": 1, "entries": [{"topic": history_topic, "format": "long"}]}
        (work / "data" / "history.json").write_text(json.dumps(history) + "\n", encoding="utf-8")
        git("commit", "-q", "-am", "Update video history [skip ci]", cwd=work)
    git("push", "-q", str(bare), "main", cwd=work)
    data = world.state
    data["repos"][full] = {"permission": "ADMIN", "private": False, "description": REPO_DESCRIPTION,
                           "pushedAt": pushed_at}
    world.update_state(repos=data["repos"])
    return world.remote_head(full)


def new_version_config(original: str) -> str:
    """config.yaml of a newer version: a new comment right above the niche, another audience."""
    lines = original.splitlines(keepends=True)
    index = next(i for i, line in enumerate(lines) if line.startswith("  niche:"))
    lines.insert(index, "  # NEW: a comment the newer version added right above the niche.\n")
    text = "".join(lines)
    changed = re.sub(r'(?m)^  audience: .*$', '  audience: "everyone"', text, count=1)
    assert changed != text
    return changed


def flat(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}

    def walk(node: dict[str, Any], prefix: str) -> None:
        for key, value in node.items():
            if isinstance(value, dict) and value:
                walk(value, f"{prefix}{key}.")
            else:
                out[f"{prefix}{key}"] = value

    walk(yaml.safe_load(text), "")
    return out


def remote_mode(world: World, full: str, path: str) -> str:
    return git("ls-tree", "main", "--", path, cwd=world.bare(full)).split()[0]


@needs_posix
def test_earlier_setup_is_found_and_updated_keeping_history_and_settings(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    """The user's case: the repo exists on GitHub, the new version runs from a fresh download."""
    wiz = world.wiz
    full = f"{LOGIN}/y"
    original = (world.project / "config.yaml").read_text(encoding="utf-8")
    before = make_earlier_setup(world, full, niche="ancient history mysteries", history_topic="bot topic")
    new_config = new_version_config(original)
    (world.project / "config.yaml").write_text(new_config, encoding="utf-8")
    add_ytauto_files(world.project, "2.0")
    assert not (world.project / ".git").exists()

    inputs = Prompter([(r"Repo adı \[y\]", ""), (r"Güncellensin mi\? \(E/h\)", "")])
    world.answer(monkeypatch, inputs)
    wiz.ensure_git_repo(LOGIN)
    assert wiz.setup_repo(LOGIN) == full
    out, err = capfd.readouterr()
    assert f"Daha önce kurduğunuz repo bulundu: {full}" in out
    assert "daha önce bu sihirbazla kurulmuş" in out and "korunur" in out
    assert inputs.count(r"adını aynen yazın") == 0 and "DİKKAT" not in out + err
    assert not world.calls_of("repo", "create")

    after = world.remote_head(full)
    git("merge-base", "--is-ancestor", before, after, cwd=world.bare(full))  # no force push
    assert world.remote_file(full, "src/ytauto/__init__.py") == '__version__ = "2.0"'
    assert "bot topic" in world.remote_file(full, "data/history.json")  # the channel's history
    remote_config = world.remote_file(full, "config.yaml") + "\n"
    expected = flat(new_config)
    expected["channel.niche"] = "ancient history mysteries"  # the user's setting from GitHub
    assert flat(remote_config) == expected
    assert "# NEW: a comment the newer version added" in remote_config
    for launcher in ("kurulum.sh", "KURULUM.command"):
        assert remote_mode(world, full, launcher) == "100755"
    assert "GitHub'da yaptığınız değişiklikler" in out

    # Running again from the same folder asks nothing and adds no commit.
    world.answer(monkeypatch, Prompter([]))
    wiz.ensure_git_repo(LOGIN)
    assert wiz.setup_repo(LOGIN) == full
    assert world.remote_head(full) == after


def test_updated_config_text_carries_the_users_settings_into_the_new_version() -> None:
    wiz = load_wizard()
    original = (REPO_ROOT / "config.yaml").read_text(encoding="utf-8")
    github = wiz._replace_niche(original, "space facts")
    github = re.sub(r'(?m)^  privacy_status: .*$', '  privacy_status: "unlisted"', github, count=1)
    # Far apart: a clean three-way merge keeps both sides, comments included.
    new = original.replace("\nchannel:\n", "\n# A new top comment.\nchannel:\n", 1)
    new = re.sub(r'(?m)^  style: .*$', '  style: "calm narrator"', new, count=1)
    merged = wiz.updated_config_text(original, github, new)
    assert merged is not None and "# A new top comment." in merged
    values = flat(merged)
    assert (values["channel.niche"], values["channel.privacy_status"], values["channel.style"]) == (
        "space facts", "unlisted", "calm narrator")
    # A comment added right above the niche blocks the merge; the niche is moved over by itself.
    near = new_version_config(original)
    moved = wiz.updated_config_text(original, wiz._replace_niche(original, "space facts"), near)
    assert moved is not None and flat(moved) == {**flat(near), "channel.niche": "space facts"}
    # Niche and another value changed on GitHub, a new comment right above the niche.
    both = re.sub(r'(?m)^  privacy_status: .*$', '  privacy_status: "unlisted"', github, count=1)
    combined = wiz.updated_config_text(original, both, near)
    assert combined is not None and "# NEW: a comment" in combined
    assert flat(combined) == {**flat(near), "channel.niche": "space facts", "channel.privacy_status": "unlisted"}
    # Both sides changed the same value: no combination (the caller keeps GitHub's copy).
    theirs = re.sub(r'(?m)^  audience: .*$', '  audience: "kids"', original, count=1)
    assert wiz.updated_config_text(original, theirs, near) is None
    # Only a comment changed on GitHub: the new version is used.
    assert wiz.updated_config_text(original, original + "# my note\n", near) is not None


@needs_posix
def test_update_takes_the_new_config_when_it_was_not_changed_on_github(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    full = f"{LOGIN}/y"
    original = (world.project / "config.yaml").read_text(encoding="utf-8")
    make_earlier_setup(world, full, history_topic="bot topic")
    new_config = new_version_config(original)
    (world.project / "config.yaml").write_text(new_config, encoding="utf-8")
    add_ytauto_files(world.project, "2.0")
    world.answer(monkeypatch, Prompter([(r"Repo adı", ""), (r"Güncellensin mi", "e")]))
    world.wiz.ensure_git_repo(LOGIN)
    assert world.wiz.setup_repo(LOGIN) == full
    assert world.remote_file(full, "config.yaml") + "\n" == new_config
    assert "hiç değiştirilmemiş" in capfd.readouterr().out


def test_config_template_is_a_byte_identical_copy_of_config_yaml() -> None:
    """The wizard merges an update against the template, so it must be the shipped config.yaml."""
    template = REPO_ROOT / "scripts" / "config.default.yaml"
    assert template.read_bytes() == (REPO_ROOT / "config.yaml").read_bytes(), (
        "scripts/config.default.yaml must be an exact copy of config.yaml: copy config.yaml over it")


def download_version(world: World, monkeypatch: pytest.MonkeyPatch, name: str, config: str, version: str) -> Path:
    """A fresh download of a version (no .git) with its config.yaml and the template copy of it."""
    folder = world.tmp / f"download-{name}"
    make_project(folder)
    add_ytauto_files(folder, version)
    for rel in ("config.yaml", "scripts/config.default.yaml"):
        (folder / rel).write_text(config, encoding="utf-8")
    monkeypatch.setattr(world.wiz, "ROOT", folder)
    return folder


def edit_config_on_github(world: World, full: str, niche: str) -> None:
    """The user (or the niche step) changes the niche in config.yaml on GitHub."""
    work = world.tmp / "github-edit"
    git("clone", "-q", str(world.bare(full)), str(work))
    assert world.wiz.set_niche(niche, work / "config.yaml")
    git("commit", "-q", "-am", "Update config.yaml", cwd=work)
    git("push", "-q", "origin", "main", cwd=work)


@needs_posix
@pytest.mark.parametrize("niche", [None, "ancient engineering"])
def test_second_update_merges_against_the_installed_versions_config(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], niche: str | None) -> None:
    """v1 (root commit, no template) -> v2 -> v3, which changes the Gemini model list. The new
    list must arrive, with the user's niche (if they changed it after v2) still there."""
    full = f"{LOGIN}/y"
    v2 = (REPO_ROOT / "config.yaml").read_text(encoding="utf-8")
    v1 = v2.replace("gemini-4-hydrogen", "gemini-3-old")
    v3 = v2.replace('models: ["gemini-4-hydrogen", "gemini-3.8-flash"', 'models: ["gemini-5-helium", "gemini-4-hydrogen"')
    assert v1 != v2 != v3
    old = world.tmp / "v1"
    make_project(old)
    (old / "config.yaml").write_text(v1, encoding="utf-8")
    add_ytauto_files(old, "1.0")
    make_earlier_setup(world, full, source=old)

    for name, config, version in (("v2", v2, "2.0"), ("v3", v3, "3.0")):
        download_version(world, monkeypatch, name, config, version)
        world.answer(monkeypatch, Prompter([(r"Repo adı", ""), (r"Güncellensin mi", "")]))
        world.wiz.ensure_git_repo(LOGIN)
        assert world.wiz.setup_repo(LOGIN) == full
        assert world.remote_file(full, "src/ytauto/__init__.py") == f'__version__ = "{version}"'
        if name == "v2":
            assert world.remote_file(full, "config.yaml") + "\n" == v2
            if niche is not None:
                edit_config_on_github(world, full, niche)
            capfd.readouterr()

    out, err = capfd.readouterr()
    remote = world.remote_file(full, "config.yaml") + "\n"
    assert 'models: ["gemini-5-helium", "gemini-4-hydrogen", "gemini-3.5-flash-lite"]' in remote
    assert "GitHub'da değiştirilmiş" not in out + err
    if niche is None:
        assert remote == v3
        assert "hiç değiştirilmemiş" in out
    else:
        assert flat(remote)["channel.niche"] == niche
        assert flat(remote) == {**flat(v3), "channel.niche": niche}


@needs_posix
@pytest.mark.parametrize("failure", [False, True])
def test_update_keeps_githubs_config_when_the_changes_cannot_be_combined(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], failure: bool) -> None:
    wiz = world.wiz
    full = f"{LOGIN}/y"
    original = (world.project / "config.yaml").read_text(encoding="utf-8")
    github_config = re.sub(r'(?m)^  audience: .*$', '  audience: "kids"', original, count=1)
    make_earlier_setup(world, full, config=github_config)
    (world.project / "config.yaml").write_text(new_version_config(original), encoding="utf-8")  # "everyone"
    add_ytauto_files(world.project, "2.0")
    if failure:
        def broken(*args: Any) -> str:
            raise RuntimeError("comparison failed")

        monkeypatch.setattr(wiz, "updated_config_text", broken)
    world.answer(monkeypatch, Prompter([(r"Repo adı", ""), (r"Güncellensin mi", "")]))
    wiz.ensure_git_repo(LOGIN)
    assert wiz.setup_repo(LOGIN) == full
    assert world.remote_file(full, "config.yaml") + "\n" == github_config
    assert world.remote_file(full, "src/ytauto/__init__.py") == '__version__ = "2.0"'
    out, err = capfd.readouterr()
    assert ("karşılaştırılamadı" if failure else "olduğu gibi") in out + err


@needs_posix
def test_declined_update_leaves_the_repo_alone(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    full = f"{LOGIN}/y"
    before = make_earlier_setup(world, full)
    add_ytauto_files(world.project, "2.0")
    inputs = Prompter([(r"Repo adı", ["", "yeni"]), (r"Güncellensin mi", "h"), (r"Public olsun mu", "")])
    world.answer(monkeypatch, inputs)
    world.wiz.ensure_git_repo(LOGIN)
    assert world.wiz.setup_repo(LOGIN) == f"{LOGIN}/yeni"
    assert world.remote_head(full) == before
    # The second question no longer suggests the repo the user did not want updated.
    assert [p for p in inputs.asked if "Repo adı" in p] == ["  Repo adı [y]: ", "  Repo adı [youtube-otomasyon]: "]
    assert git("config", "--get", "remote.origin.url", cwd=world.project) == f"https://github.com/{LOGIN}/yeni.git"


@needs_posix
def test_update_with_the_same_content_pushes_nothing(world: World, monkeypatch: pytest.MonkeyPatch,
                                                     capfd: pytest.CaptureFixture[str]) -> None:
    full = f"{LOGIN}/y"
    add_ytauto_files(world.project, "2.0")
    for name in ("kurulum.sh", "KURULUM.command"):
        (world.project / name).chmod(0o755)
    # Same files, but GitHub has its own history (another computer made it), launchers 100755.
    work = world.tmp / "same-source"
    shutil.copytree(world.project, work)
    before = make_earlier_setup(world, full, source=work, executable=True)
    world.answer(monkeypatch, Prompter([(r"Repo adı", ""), (r"Güncellensin mi", "")]))
    world.wiz.ensure_git_repo(LOGIN)
    assert world.wiz.setup_repo(LOGIN) == full
    assert world.remote_head(full) == before
    assert git("rev-parse", "HEAD", cwd=world.project) == before
    assert "zaten bu sürümde" in capfd.readouterr().out


@needs_posix
def test_unrelated_repo_is_not_mistaken_for_an_earlier_setup(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a repo with the wizard's files on main gets the friendly update question."""
    full = f"{LOGIN}/dolu"
    before = make_unrelated_remote(world, full, with_history=False)
    data = world.state
    data["repos"][full]["description"] = REPO_DESCRIPTION  # even with the wizard's description
    world.update_state(repos=data["repos"])
    inputs = Prompter([(r"Repo adı", ["", "yeni"]), (r"adını aynen yazın", ""), (r"Public olsun mu", "")])
    world.answer(monkeypatch, inputs)
    assert world.wiz.setup_repo(LOGIN) == f"{LOGIN}/yeni"
    assert inputs.count(r"Güncellensin mi") == 0 and inputs.count(r"adını aynen yazın") == 1
    assert inputs.asked[0] == "  Repo adı [dolu]: "  # suggested because of its description
    assert world.remote_head(full) == before


def test_earlier_setups_lists_the_wizards_repos_newest_first(world: World) -> None:
    data = world.state
    for name, description, pushed, extra in (
            ("old", REPO_DESCRIPTION, "2026-10-01T08:00:00Z", {}),
            ("newest", REPO_DESCRIPTION, "2026-12-14T08:00:00Z", {}),
            ("renamed-desc", "Benim kanalım (ytauto)", "2026-11-01T08:00:00Z", {}),
            ("other", "Something else", "2026-12-15T08:00:00Z", {}),
            ("forked", REPO_DESCRIPTION, "2026-12-15T09:00:00Z", {"isFork": True}),
            ("archived", REPO_DESCRIPTION, "2026-12-15T09:00:00Z", {"isArchived": True}),
            ("never-pushed", REPO_DESCRIPTION, None, {})):
        data["repos"][f"{LOGIN}/{name}"] = {"permission": "ADMIN", "description": description,
                                            "pushedAt": pushed, **extra}
    data["repos"]["someone/else"] = {"permission": "READ", "description": REPO_DESCRIPTION}
    world.update_state(repos=data["repos"])
    assert world.wiz.earlier_setups(LOGIN) == ["newest", "renamed-desc", "old", "never-pushed"]
    (call,) = world.calls_of("repo", "list")
    assert call["argv"] == ["repo", "list", LOGIN, "--json", "name,description,isFork,isArchived,pushedAt",
                            "--limit", "200"]
    # A failing or odd gh answer just means no suggestion.
    world.update_state(login="nobody")
    world.state_path.write_text("{}", encoding="utf-8")
    assert world.wiz.earlier_setups(LOGIN) == []


@needs_posix
def test_several_earlier_setups_are_listed_and_the_newest_is_suggested(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    make_earlier_setup(world, f"{LOGIN}/eski", pushed_at="2026-09-01T10:00:00Z")
    make_earlier_setup(world, f"{LOGIN}/kanal", pushed_at="2026-12-10T10:00:00Z")
    add_ytauto_files(world.project, "2.0")
    inputs = Prompter([(r"Repo adı \[kanal\]", ""), (r"Güncellensin mi", "")])
    world.answer(monkeypatch, inputs)
    world.wiz.ensure_git_repo(LOGIN)
    assert world.wiz.setup_repo(LOGIN) == f"{LOGIN}/kanal"
    out = capfd.readouterr().out
    assert f"  - {LOGIN}/kanal\n" in out and f"  - {LOGIN}/eski\n" in out
    assert out.index(f"{LOGIN}/kanal") < out.index(f"{LOGIN}/eski")


RERUN_INPUTS: list[tuple[str, Answer | list[Answer]]] = [
    (r"Bu GitHub hesabı kullanılsın mı", ""),
    (r"Repo adı \[y\]", ""),
    (r"Güncellensin mi", ""),
    (r"Değiştirmek ister misiniz", ""),
    (r"Elinizde eski bir Pexels", ""),
    (r"Yenilemek ister misiniz", ""),
    (r"Yeni kanal konusu", ""),
]
OLD_SECRETS = {"ANTHROPIC_API_KEY": ANTHROPIC_KEY, "PIXABAY_API_KEY": PIXABAY_KEY, "YT_CLIENT_ID": YT_CLIENT_ID,
               "YT_CLIENT_SECRET": YT_CLIENT_SECRET, "YT_REFRESH_TOKEN": YT_REFRESH_TOKEN}


@needs_posix
def test_rerun_of_the_new_wizard_on_the_users_existing_installation(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    """End to end: existing repo and secrets (with the old, paid Claude key); the Gemini key is
    new, and the Claude key is deleted (the default answer)."""
    wiz = world.wiz
    full = f"{LOGIN}/y"
    make_earlier_setup(world, full)
    add_ytauto_files(world.project, "2.0")
    world.update_state(secrets={full: dict(OLD_SECRETS)})
    inputs = Prompter([*RERUN_INPUTS, (r"Ücretli Claude anahtarı GitHub'dan silinsin mi\? \(E/h\)", "")])
    world.answer(monkeypatch, inputs, Prompter([(r"Gemini API anahtarı", GEMINI_KEY)]))
    assert wiz.main(["--no-venv", "--skip-test"]) == 0
    out, err = capfd.readouterr()
    assert [c["argv"][2] for c in world.calls_of("secret", "set")] == ["GEMINI_API_KEY"]
    assert [c["argv"] for c in world.calls_of("secret", "delete")] == [
        ["secret", "delete", "ANTHROPIC_API_KEY", "--repo", full, "--app", "actions"]]
    expected = {k: v for k, v in OLD_SECRETS.items() if k != "ANTHROPIC_API_KEY"}
    assert world.state["secrets"][full] == {**expected, "GEMINI_API_KEY": GEMINI_KEY}
    assert inputs.count(r"Değiştirmek ister misiniz") == 1  # Pixabay only
    assert inputs.count(r"Claude anahtarı GitHub'dan silinsin mi") == 1
    assert world.remote_file(full, "src/ytauto/__init__.py") == '__version__ = "2.0"'
    assert "ANTHROPIC_API_KEY GitHub'dan silindi" in out
    assert "MALİYET: Bu kurulumla aylık ücret 0" in out and "ÜCRETLİ" not in out.split("MALİYET")[1]
    assert_nothing_private(out + err)
    # A second run: nothing left to delete, nothing asked about Claude.
    inputs = Prompter([(p, a) for p, a in RERUN_INPUTS if "Repo adı" not in p and "Güncellensin" not in p])
    world.answer(monkeypatch, inputs, Prompter([]))
    assert wiz.main(["--no-venv", "--skip-test"]) == 0
    assert inputs.count("Claude") == 0 and len(world.calls_of("secret", "delete")) == 1


@needs_posix
@pytest.mark.parametrize("claude_listed", [False, True])
def test_kept_claude_key_is_explained_and_the_cost_line_is_honest(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], claude_listed: bool) -> None:
    """The user keeps the old Claude key. It costs nothing unless config.yaml lists "anthropic"."""
    wiz = world.wiz
    full = f"{LOGIN}/y"
    if claude_listed:  # the user opted into the paid fallback in config.yaml
        config = world.project / "config.yaml"
        text = config.read_text(encoding="utf-8")
        config.write_text(text.replace('providers: ["gemini"]', 'providers: ["gemini", "anthropic"]'), encoding="utf-8")
        assert wiz.claude_listed_in_config()
    add_ytauto_files(world.project, "1.0")
    make_earlier_setup(world, full, source=world.project)
    add_ytauto_files(world.project, "2.0")
    world.update_state(secrets={full: {**OLD_SECRETS, "GEMINI_API_KEY": GEMINI_KEY}})
    inputs = Prompter([*RERUN_INPUTS, (r"Ücretli Claude anahtarı GitHub'dan silinsin mi", "h")])
    world.answer(monkeypatch, inputs, Prompter([]))
    assert wiz.main(["--no-venv", "--skip-test"]) == 0
    out, err = capfd.readouterr()
    assert not world.calls_of("secret", "delete")
    assert "ANTHROPIC_API_KEY" in world.state["secrets"][full]
    cost = out.split("MALİYET")[1]
    if claude_listed:
        assert "aylık ücret 0" not in out
        assert cost.startswith(": Ücret çıkabilir") and "ÜCRETLİDİR" in cost
    else:
        assert cost.startswith(": Bu kurulumla aylık ücret 0")
        assert "duruyor ama kullanılmıyor" in cost and "ÜCRETLİ" not in cost
    assert_nothing_private(out + err)


@needs_posix
def test_failed_claude_key_deletion_explains_how_to_delete_it(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    full = f"{LOGIN}/y"
    world.update_state(secrets={full: {"PIXABAY_API_KEY": PIXABAY_KEY}})  # already gone on GitHub
    world.answer(monkeypatch, Prompter([(r"Claude anahtarı GitHub'dan silinsin mi", "")]))
    have = {"GEMINI_API_KEY", "ANTHROPIC_API_KEY"}
    world.wiz.claude_key_step(full, have)
    out, err = capfd.readouterr()
    assert "ANTHROPIC_API_KEY silinemedi" in err
    assert f"https://github.com/{full}/settings/secrets/actions" in out
    assert "ANTHROPIC_API_KEY" in have


@needs_posix
def test_test_run_written_by_paid_claude_is_not_reported_as_success(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    full = f"{LOGIN}/kanal"
    run = world.state["run"]
    world.update_state(run={**run, "paid": True})
    world.answer(monkeypatch, Prompter([(r"Deneme videosu üretilsin mi", "")]))
    assert world.wiz.test_run(full) == "failed"
    out, err = capfd.readouterr()
    assert "senaryosunu Gemini değil, ÜCRETLİ Claude yazdı" in err
    assert "Deneme çalıştırması başarılı" not in out + err
    world.update_state(run={**run, "id": RUN_ID + 1, "paid": False})
    world.answer(monkeypatch, Prompter([(r"Deneme videosu üretilsin mi", "")]))
    assert world.wiz.test_run(full) == "passed"
    assert "Deneme çalıştırması başarılı" in capfd.readouterr().out


def test_paid_script_used_reads_result_json_and_run_log(tmp_path: Path) -> None:
    wiz = load_wizard()
    assert not wiz.paid_script_used(tmp_path / "missing")
    run_dir = tmp_path / "ytauto-1-1" / "20261214-120000-short"
    run_dir.mkdir(parents=True)
    (run_dir / "result.json").write_text(json.dumps({"script_paid": False}), encoding="utf-8")
    (run_dir / "run.log").write_text("INFO ytauto.llm: Script ready (Gemini, gemini-4-hydrogen): ...", encoding="utf-8")
    assert not wiz.paid_script_used(tmp_path)
    # A failed run has no result.json, but its run.log tells.
    (run_dir / "result.json").unlink()
    (run_dir / "run.log").write_text("INFO ytauto.llm: Script ready (Claude, claude-opus-5-5): ...", encoding="utf-8")
    assert wiz.paid_script_used(tmp_path)


# --------------------------------------------------------------------------- launchers stay executable
def _repo_with_launchers(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    project.mkdir()
    git("init", "-q", "-b", "main", str(project))
    for key, value in (("core.fileMode", "false"), ("user.name", "Test"), ("user.email", "test@example.com"),
                       ("commit.gpgsign", "false")):
        git("config", key, value, cwd=project)
    add_ytauto_files(project, "1.0")
    (project / "README.md").write_text("# ytauto\n", encoding="utf-8")
    return project


def _modes(project: Path) -> dict[str, str]:
    lines = git("ls-files", "-s", "--", "kurulum.sh", "KURULUM.command", cwd=project).splitlines()
    return {line.split("\t")[1]: line.split()[0] for line in lines}


def test_commit_all_tracks_the_launchers_as_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Like a commit made on Windows (core.fileMode=false, files 644): still 100755."""
    wiz = load_wizard()
    project = _repo_with_launchers(tmp_path)
    monkeypatch.setattr(wiz, "ROOT", project)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    assert wiz.commit_all("ytauto kurulumu") is True
    assert _modes(project) == {"KURULUM.command": "100755", "kurulum.sh": "100755"}
    assert git("ls-tree", "HEAD", "kurulum.sh", cwd=project).startswith("100755")
    assert wiz.commit_all("again") is False  # nothing new: no empty commit
    assert git("status", "--porcelain", cwd=project) == ""


def test_commit_all_fixes_launchers_committed_without_the_exec_bit(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """The user's repo: an earlier wizard run on Windows committed them as 100644."""
    wiz = load_wizard()
    project = _repo_with_launchers(tmp_path)
    git("add", "-A", cwd=project)
    git("commit", "-q", "-m", "ytauto kurulumu", cwd=project)
    assert set(_modes(project).values()) == {"100644"}
    monkeypatch.setattr(wiz, "ROOT", project)
    assert wiz.commit_all("launchers executable") is True
    assert git("diff", "--name-only", "HEAD~1", "HEAD", cwd=project).splitlines() == ["KURULUM.command", "kurulum.sh"]
    assert set(_modes(project).values()) == {"100755"}
    assert wiz.commit_all("again") is False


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


# --------------------------------------------------------------------------- pasting keys
class FakeConsole:
    """The msvcrt functions of a Windows console: scripted key presses, recorded output."""

    def __init__(self, keys: str | Sequence[str], pending: str = "") -> None:
        self.keys = list(keys)
        self.pending = list(pending)  # what is still waiting after Enter (kbhit)
        self.out: list[str] = []

    def getwch(self) -> str:
        if self.keys:
            return self.keys.pop(0)
        if self.pending:
            return self.pending.pop(0)
        raise AssertionError("read past the scripted keys")

    def putwch(self, ch: str) -> None:
        assert len(ch) == 1
        self.out.append(ch)

    def kbhit(self) -> bool:
        return not self.keys and bool(self.pending)

    def console(self, wiz: ModuleType) -> Any:
        return wiz.WinConsole(self.getwch, self.putwch, self.kbhit)

    @property
    def shown(self) -> str:
        return "".join(self.out)


def read_masked(keys: str | Sequence[str], clipboard: str | None = None, pending: str = "") -> tuple[str, str]:
    wiz = load_wizard()
    console = FakeConsole(keys, pending)
    value = wiz.read_masked_windows("  Anahtar: ", console.console(wiz), lambda: clipboard)
    assert not console.keys and not console.pending
    return value, console.shown


def test_windows_reader_echoes_a_star_per_character() -> None:
    value, shown = read_masked("abc\r")
    assert value == "abc"
    assert shown == "  Anahtar: ***\r\n"


def test_windows_reader_ctrl_v_reads_the_clipboard() -> None:
    """The user's bug: in the classic console Ctrl+V arrives as "\x16", not as the text."""
    value, shown = read_masked(["\x16", "\r"], clipboard=f"  {GEMINI_KEY}\r\n")
    assert value == GEMINI_KEY
    assert shown == "  Anahtar: " + "*" * len(GEMINI_KEY) + "\r\n"
    assert GEMINI_KEY not in shown
    value, shown = read_masked(["\x16", "\r"], clipboard=None)  # unreadable clipboard: nothing added
    assert value == "" and shown == "  Anahtar: \r\n"


def test_windows_reader_editing_keys() -> None:
    assert read_masked("ab\x08c\r") == ("ac", "  Anahtar: **\b \b*\r\n")
    assert read_masked("\x08x\r")[0] == "x"  # Backspace on empty input does nothing
    assert read_masked("abc\x1bxy\r") == ("xy", "  Anahtar: ***" + "\b \b" * 3 + "**\r\n")  # Esc clears
    # Arrow / function keys come as a prefix plus a key code: both are swallowed.
    assert read_masked(["a", "\xe0", "K", "\x00", ";", "b", "\r"])[0] == "ab"
    # Other control characters (Tab, Ctrl+A, Ctrl+Z, invisible marks) are ignored.
    assert read_masked("a\tb\x01\x1a\u200bc\n") == ("abc", "  Anahtar: ***\r\n")


def test_windows_reader_ctrl_c_and_leftover_line_break() -> None:
    wiz = load_wizard()
    with pytest.raises(KeyboardInterrupt):
        wiz.read_masked_windows("x: ", FakeConsole("ab\x03").console(wiz), lambda: None)
    # A pasted "key\r\n": the "\n" still waiting must not answer the next question.
    value, _ = read_masked("key\r", pending="\n")
    assert value == "key"


@pytest.mark.parametrize(("text", "kind", "expected"), [
    (f'  "{GEMINI_KEY}"  \r\n', "gemini", GEMINI_KEY),
    (f"API key: {GEMINI_KEY} (copy)", "gemini", GEMINI_KEY),
    (f"GEMINI_API_KEY={GEMINI_KEY}", "gemini", GEMINI_KEY),
    (f"{GEMINI_KEY[:10]}\n{GEMINI_KEY[10:]}", "gemini", GEMINI_KEY),  # split over two lines
    (f"{GEMINI_KEY}Kopyala", "gemini", GEMINI_KEY),  # glued to the next word
    ("Key: AQ.Ab8RN6Kxyz_-0123456789abcdefgh", "gemini", "AQ.Ab8RN6Kxyz_-0123456789abcdefgh"),
    ("\u200bnewformat-0123456789abcdefghij\x16", "gemini", "newformat-0123456789abcdefghij"),  # other shapes kept
    ("\x16", "gemini", ""),
    (f"key (required) {PIXABAY_KEY} Your API key", "pixabay", PIXABAY_KEY),
    (f"Authorization: {PEXELS_KEY}", "pexels", PEXELS_KEY),
    ("\u2018 abc def \u2019", "pexels", "abcdef"),  # curly quotes
])
def test_clean_secret(text: str, kind: str, expected: str) -> None:
    assert load_wizard().clean_secret(text, kind) == expected


def test_find_key_never_takes_a_key_of_another_kind() -> None:
    wiz = load_wizard()
    plain_gemini = "AIzaSyB3xQ9rT7uVw2YzA1bC4dE5fG6hI7jK8lM"  # no '-' or '_': matches the Pexels shape
    assert wiz.SECRET_RULES["pexels"].token.fullmatch(plain_gemini)
    for text in (plain_gemini, GEMINI_KEY, f"key={plain_gemini}", f"{plain_gemini[:15]}\n{plain_gemini[15:]}",
                 PIXABAY_KEY, f"key (required) {PIXABAY_KEY}"):
        assert wiz.find_key(text, "pexels") is None, text
    assert wiz.find_key(plain_gemini, "pixabay") is None
    assert wiz.find_key(f"{plain_gemini}\n{PEXELS_KEY}", "pexels") == PEXELS_KEY
    assert wiz.find_key(plain_gemini, "gemini") == plain_gemini
    # Random Google-shaped keys: never taken as a Pexels or Pixabay key.
    import random
    rng = random.Random(7)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    for _ in range(3000):
        key = "AIza" + "".join(rng.choice(alphabet) for _ in range(35))
        assert wiz.find_key(key, "pexels") is None and wiz.find_key(key, "pixabay") is None, key


@needs_posix
def test_gemini_key_in_the_clipboard_is_never_offered_or_sent_as_a_pexels_key(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    import requests
    world.clipboard = "AIzaSyB3xQ9rT7uVw2YzA1bC4dE5fG6hI7jK8lM"  # still there from step 4
    sent: list[Any] = []
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: sent.append((args, kwargs)))
    inputs = Prompter([(r"Elinizde eski bir Pexels", "e")])
    world.answer(monkeypatch, inputs, Prompter([(r"Pexels API anahtarı", "")]))  # Enter = give up
    world.wiz.pexels_step(f"{LOGIN}/kanal", {"PIXABAY_API_KEY"})
    out, err = capfd.readouterr()
    assert sent == [] and inputs.count("Panodaki") == 0
    assert "Pexels atlandı" in out and "AIza" not in out + err


@needs_posix
def test_a_pexels_shaped_clipboard_is_offered_with_no_as_the_default(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.clipboard = "some text a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7r8 more text"
    checked: list[str] = []
    monkeypatch.setattr(world.wiz, "validate_pexels_key", lambda key: checked.append(key) or world.wiz.KeyCheck("ok"))
    inputs = Prompter([(r"Elinizde eski bir Pexels", "e"), (r"Panodaki bu anahtar kullanılsın mı\? \(e/H\)", "")])
    world.answer(monkeypatch, inputs, Prompter([(r"Pexels API anahtarı", "")]))
    world.wiz.pexels_step(f"{LOGIN}/kanal", {"PIXABAY_API_KEY"})
    assert inputs.count("Panodaki") == 1 and checked == []  # Enter means no: nothing is sent
    assert not world.calls_of("secret", "set")


@needs_posix
def test_a_gemini_key_typed_at_the_pexels_prompt_is_refused(
        world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    checked: list[str] = []
    monkeypatch.setattr(world.wiz, "validate_pexels_key", lambda key: checked.append(key) or world.wiz.KeyCheck("ok"))
    world.answer(monkeypatch, Prompter([(r"Elinizde eski bir Pexels", "e")]),
                 Prompter([(r"Pexels API anahtarı", [GEMINI_KEY, PEXELS_KEY])]))
    world.wiz.pexels_step(f"{LOGIN}/kanal", {"PIXABAY_API_KEY"})
    out, err = capfd.readouterr()
    assert checked == [PEXELS_KEY]  # the Gemini key was never sent to Pexels
    assert "başka bir hizmetin anahtarı" in err
    assert world.state["secrets"][f"{LOGIN}/kanal"] == {"PEXELS_API_KEY": PEXELS_KEY}


def test_mask_preview_shows_at_most_eight_characters() -> None:
    wiz = load_wizard()
    assert wiz.mask_preview(GEMINI_KEY) == f"{GEMINI_KEY[:4]}...{GEMINI_KEY[-4:]}"
    assert wiz.mask_preview("abcdefgh") == "ab...gh"
    assert wiz.mask_preview("abc") == "***"


def _posix_secret_input(monkeypatch: pytest.MonkeyPatch, wiz: ModuleType, answers: Sequence[str],
                        clipboard: str | None = None) -> Prompter:
    secrets = Prompter([(r".", list(answers))])
    monkeypatch.setattr(wiz, "_is_windows", lambda: False)
    monkeypatch.setattr(wiz.getpass, "getpass", secrets)
    monkeypatch.setattr(wiz, "read_clipboard", lambda: clipboard)
    return secrets


def test_ask_secret_cleans_masks_and_reports(monkeypatch: pytest.MonkeyPatch,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    wiz = load_wizard()
    _posix_secret_input(monkeypatch, wiz, [f'  "{GEMINI_KEY}"  '])
    assert wiz.ask_secret("Gemini API anahtarı", "gemini") == GEMINI_KEY
    wiz.info(f"echo {GEMINI_KEY}")
    out = capsys.readouterr().out
    assert GEMINI_KEY not in out and "echo ***" in out
    assert f"Alındı: AIza...{GEMINI_KEY[-4:]} (39 karakter)" in out
    assert "panodan ben alırım" in out


def test_ask_secret_takes_the_key_from_the_clipboard_on_enter(monkeypatch: pytest.MonkeyPatch,
                                                              capsys: pytest.CaptureFixture[str]) -> None:
    wiz = load_wizard()
    _posix_secret_input(monkeypatch, wiz, [""], clipboard=f"Your API key\n{GEMINI_KEY}\n")
    monkeypatch.setattr("builtins.input", Prompter([(r"Panodaki bu anahtar kullanılsın mı\? \(E/h\)", "")]))
    assert wiz.ask_secret("Gemini API anahtarı", "gemini") == GEMINI_KEY
    out = capsys.readouterr().out
    assert GEMINI_KEY not in out and f"AIza...{GEMINI_KEY[-4:]}" in out

    # Declined, or nothing usable in the clipboard: "" (the caller decides what that means).
    monkeypatch.setattr("builtins.input", Prompter([(r"Panodaki bu anahtar kullanılsın mı", "h")]))
    assert wiz.ask_secret("Gemini API anahtarı", "gemini") == ""
    _posix_secret_input(monkeypatch, wiz, [""], clipboard="just some copied text, not a key")
    monkeypatch.setattr("builtins.input", Prompter([]))  # no question about it
    assert wiz.ask_secret("Gemini API anahtarı", "gemini") == ""
    assert "copied text" not in capsys.readouterr().out
    # A Pixabay prompt does not offer a Gemini key that happens to be in the clipboard.
    _posix_secret_input(monkeypatch, wiz, [""], clipboard=GEMINI_KEY)
    assert wiz.ask_secret("Pixabay API anahtarı", "pixabay") == ""


def test_ask_secret_rejects_a_failed_paste_and_asks_again(monkeypatch: pytest.MonkeyPatch,
                                                          capfd: pytest.CaptureFixture[str]) -> None:
    wiz = load_wizard()
    secrets = _posix_secret_input(monkeypatch, wiz, ["\x16v", "AIzaSyShort", GEMINI_KEY])
    assert wiz.ask_secret("Gemini API anahtarı", "gemini") == GEMINI_KEY
    assert len(secrets.asked) == 3
    out, err = capfd.readouterr()
    assert "Yalnızca 1 karakter alındı" in err and "Yalnızca 11 karakter alındı" in err
    assert "yalnızca Enter'a basın" in out
    assert "AIzaSyShort" not in out + err


def test_ask_secret_passes_echo_char_only_when_getpass_has_it(monkeypatch: pytest.MonkeyPatch,
                                                              capsys: pytest.CaptureFixture[str]) -> None:
    wiz = load_wizard()
    monkeypatch.setattr(wiz, "_is_windows", lambda: False)
    calls: list[dict[str, Any]] = []

    def old_getpass(prompt: str = "Password: ", stream: Any = None) -> str:  # Python <= 3.13
        calls.append({})
        return GEMINI_KEY

    def new_getpass(prompt: str = "Password: ", stream: Any = None, *, echo_char: str | None = None) -> str:
        calls.append({"echo_char": echo_char})
        return GEMINI_KEY

    monkeypatch.setattr(wiz.getpass, "getpass", old_getpass)
    assert wiz.ask_secret("Gemini API anahtarı", "gemini") == GEMINI_KEY
    assert "hiç görünmez" in capsys.readouterr().out
    monkeypatch.setattr(wiz.getpass, "getpass", new_getpass)
    assert wiz.ask_secret("Gemini API anahtarı", "gemini") == GEMINI_KEY
    assert "'*' olarak görünür" in capsys.readouterr().out
    assert calls == [{}, {"echo_char": "*"}]


def test_ask_secret_on_windows_uses_the_masked_reader(monkeypatch: pytest.MonkeyPatch,
                                                      capsys: pytest.CaptureFixture[str]) -> None:
    wiz = load_wizard()
    console = FakeConsole(["\x16", "\r"])
    monkeypatch.setattr(wiz.platform, "system", lambda: "Windows")
    monkeypatch.setattr(wiz, "_is_windows", lambda: True)
    monkeypatch.setattr(wiz, "_windows_console", lambda: console.console(wiz))
    monkeypatch.setattr(wiz, "read_clipboard", lambda: GEMINI_KEY + "\r\n")
    monkeypatch.setattr(wiz.getpass, "getpass", Prompter([]))  # getpass must not be used
    assert wiz.ask_secret("Gemini API anahtarı", "gemini") == GEMINI_KEY
    assert console.shown == "  Gemini API anahtarı: " + "*" * 39 + "\r\n"
    out = capsys.readouterr().out
    assert "Ctrl+V veya farenin sağ tuşu" in out and "'*' olarak görünür" in out and GEMINI_KEY not in out

    # stdin is not a console (redirected): a plain line is read instead.
    monkeypatch.setattr(wiz, "_windows_console", lambda: None)
    monkeypatch.setattr("builtins.input", Prompter([(r"Gemini API anahtarı", GEMINI_KEY)]))
    assert wiz.ask_secret("Gemini API anahtarı", "gemini") == GEMINI_KEY


class FakeRun:
    """subprocess.run for the clipboard tools: answers per program, records the calls."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> Any:
        self.calls.append((cmd, kwargs))
        answer = self.answers[cmd[0]]
        if isinstance(answer, BaseException):
            raise answer
        code, out = answer
        return subprocess.CompletedProcess(cmd, code, out, b"")


def _clipboard_tools(monkeypatch: pytest.MonkeyPatch, wiz: ModuleType, answers: dict[str, Any]) -> FakeRun:
    fake = FakeRun(answers)
    monkeypatch.setattr(wiz.subprocess, "run", fake)
    monkeypatch.setattr(wiz.shutil, "which", lambda name: f"/usr/bin/{name}" if name in answers else None)
    return fake


def test_read_clipboard_on_linux_tries_the_tools_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    wiz = load_wizard()
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    fake = _clipboard_tools(monkeypatch, wiz, {"wl-paste": (1, b""), "xclip": (0, GEMINI_KEY.encode()),
                                               "xsel": (0, b"never asked")})
    assert wiz.read_clipboard("Linux") == GEMINI_KEY
    assert [c[0] for c in fake.calls] == [["wl-paste", "--no-newline"], ["xclip", "-selection", "clipboard", "-o"]]
    assert all(c[1]["timeout"] and c[1]["stdin"] == subprocess.DEVNULL for c in fake.calls)

    monkeypatch.delenv("WAYLAND_DISPLAY")
    fake = _clipboard_tools(monkeypatch, wiz, {"xsel": (0, b"from xsel")})  # xclip is not installed
    assert wiz.read_clipboard("Linux") == "from xsel"
    assert [c[0][0] for c in fake.calls] == ["xsel"]

    _clipboard_tools(monkeypatch, wiz, {"xclip": subprocess.TimeoutExpired("xclip", 8), "xsel": OSError("x")})
    assert wiz.read_clipboard("Linux") is None
    _clipboard_tools(monkeypatch, wiz, {})
    assert wiz.read_clipboard("Linux") is None


def test_read_clipboard_on_macos_and_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    wiz = load_wizard()
    fake = _clipboard_tools(monkeypatch, wiz, {"pbpaste": (0, b"mac text")})
    assert wiz.read_clipboard("Darwin") == "mac text"
    assert fake.calls[0][0] == ["pbpaste"]

    # Windows: the Windows API first; PowerShell (no window, with a time limit) if that fails.
    monkeypatch.setattr(wiz, "_clipboard_win32", lambda: None)
    fake = _clipboard_tools(monkeypatch, wiz, {"powershell": (0, "\ufeffwin text\r\n".encode())})
    assert wiz.read_clipboard("Windows") == "win text\r\n"
    cmd, kwargs = fake.calls[0]
    assert cmd[:4] == ["powershell", "-NoProfile", "-NonInteractive", "-Command"] and "Get-Clipboard -Raw" in cmd[4]
    assert kwargs["creationflags"] == 0x08000000 and kwargs["timeout"] > 0
    monkeypatch.setattr(wiz, "_clipboard_win32", lambda: "from the API")
    assert wiz.read_clipboard("Windows") == "from the API"

    def broken() -> str:
        raise OSError("clipboard locked")

    monkeypatch.setattr(wiz, "_clipboard_win32", broken)
    _clipboard_tools(monkeypatch, wiz, {"powershell": subprocess.TimeoutExpired("powershell", 8)})
    assert wiz.read_clipboard("Windows") is None  # never raises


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
    # "Extract All" into a new folder on a OneDrive-for-Business desktop: 139 characters.
    deep = PureWindowsPath("C:\\Users\\ahmet.yilmaz\\OneDrive - Örnek Teknoloji A.Ş\\Masaüstü\\Yeni klasör\\"
                           "youtube-otomasyon-ucretsiz-surum\\youtube-otomasyon-ucretsiz-surum")
    # The same without the extra folder (109 characters) fits since the wizard needs no anthropic.
    onedrive = PureWindowsPath("C:\\Users\\ahmet.yilmaz\\OneDrive - Örnek Teknoloji A.Ş\\Masaüstü\\"
                               "youtube-automation-main\\youtube-automation-main")
    usual = PureWindowsPath("C:\\Users\\ahmet\\Downloads\\youtube-automation-main\\youtube-automation-main")
    problem = wiz.windows_venv_problem(deep / ".venv", windows=True, long_paths_enabled=False)
    assert problem is not None
    assert str(deep) in problem and f"({len(str(deep))} karakter)" in problem and "C:\\ytauto" in problem
    assert wiz.windows_venv_problem(usual / ".venv", windows=True, long_paths_enabled=False) is None
    assert wiz.windows_venv_problem(onedrive / ".venv", windows=True, long_paths_enabled=False) is None
    assert wiz.windows_venv_problem(deep / ".venv", windows=True, long_paths_enabled=True) is None
    assert wiz.windows_venv_problem(deep / ".venv", windows=False, long_paths_enabled=False) is None
    # The boundary: every accepted folder leaves room for LONGEST_PACKAGE_PATH below site-packages.
    for length in range(60, 160):
        root = PureWindowsPath("C:\\" + "a" * (length - 3))
        accepted = wiz.windows_venv_problem(root / ".venv", windows=True, long_paths_enabled=False) is None
        deepest = root / ".venv" / "Lib" / "site-packages" / ("x" * wiz.LONGEST_PACKAGE_PATH)
        assert accepted == (len(str(deepest)) < wiz.WINDOWS_MAX_PATH), length


def _requirement_name(requirement: str) -> str:
    return re.split(r"[\s<>=!~;\[(]", requirement.strip(), maxsplit=1)[0].lower().replace("_", "-")


def test_longest_package_path_covers_the_installed_packages() -> None:
    """LONGEST_PACKAGE_PATH must stay above the longest file pip puts below site-packages.

    Checked over the wizard's packages and everything they pull in (as installed here),
    including the .pyc file pip compiles next to every module (in __pycache__).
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
            if rel.startswith("..") or "__pycache__" in rel:
                continue
            folder, _, base = rel.rpartition("/")
            compiled = f"{folder}/__pycache__/{base[:-3]}.cpython-314.pyc" if rel.endswith(".py") else rel
            for path in (rel, compiled):
                if len(path) > longest:
                    longest, where = len(path), path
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
                  "'C:\\\\x\\\\.venv\\\\Lib\\\\site-packages\\\\googleapiclient\\\\discovery_cache\\\\x.json'\n"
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
      "broken by 'NewConnectionError(...)': /simple/google-auth/\nERROR: Could not find a version that satisfies "
      "the requirement google-auth>=2.29 (from versions: none)"), False, "İnternet bağlantınızı"),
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


# --------------------------------------------------------------------------- Gemini key check
# Error bodies as the Gemini API sends them (research of 2026-12-15: live answers for a wrong
# key, gemini-cli's test fixtures for quota errors).
GEMINI_BAD_KEY = {"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.",
                            "status": "INVALID_ARGUMENT", "details": [
                                {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID",
                                 "domain": "googleapis.com",
                                 "metadata": {"service": "generativelanguage.googleapis.com"}},
                                {"@type": "type.googleapis.com/google.rpc.LocalizedMessage", "locale": "en-US",
                                 "message": "API key not valid. Please pass a valid API key."}]}}
GEMINI_DENIED = {"error": {"code": 403, "message": "Permission denied on the service.", "status": "PERMISSION_DENIED",
                           "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "ACCESS_DENIED",
                                        "domain": "googleapis.com",
                                        "metadata": {"service": "generativelanguage.googleapis.com"}}]}}
_QUOTA_TEXT = ("You exceeded your current quota, please check your plan and billing details. For more information "
               "on this error, head to: https://ai.google.dev/gemini-api/docs/rate-limits. To monitor your current "
               "usage, head to: https://ai.dev/usage?tab=rate-limit. \n* Quota exceeded for metric: "
               "generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: {limit}\n"
               "Please retry in 59.906331105s.")
GEMINI_NO_FREE_QUOTA = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": _QUOTA_TEXT.format(limit=0),
                                  "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                               "retryDelay": "59s"}]}}
GEMINI_PER_MINUTE = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": _QUOTA_TEXT.format(limit=2),
                               "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
                                   {"quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                                    "quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier",
                                    "quotaDimensions": {"location": "global", "model": "gemini-3.5-flash-lite"},
                                    "quotaValue": "2"}]},
                                   {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "56s"}]}}
GEMINI_ZERO_QUOTA_VALUE = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded.",
                                     "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                                  "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"
                                                                             "-FreeTier", "quotaValue": "0"}]}]}}
GEMINI_LOCATION = {"error": {"code": 400, "message": "User location is not supported for the API use.",
                             "status": "FAILED_PRECONDITION"}}
GEMINI_NO_FREE_TIER_COUNTRY = {"error": {"code": 400, "status": "FAILED_PRECONDITION", "message": (
    "Gemini API free tier is not available in your country. Please enable billing on your project in Google AI "
    "Studio.")}}
GEMINI_OVERLOADED = {"error": {"code": 503, "message": "The model is overloaded. Please try again later.",
                               "status": "UNAVAILABLE"}}
GEMINI_NOT_FOUND = {"error": {"code": 404, "status": "NOT_FOUND", "message": (
    "models/gemini-3.5-flash-lite is not found for API version v1beta, or is not supported for generateContent. "
    "Call ListModels to see the list of available models and their supported methods.")}}
MODEL_LIST = {"models": [
    {"name": "models/gemini-4-hydrogen", "version": "3.0", "displayName": "Gemini 4 Hydrogen",
     "outputTokenLimit": 65536, "supportedGenerationMethods": ["generateContent", "countTokens"], "thinking": True},
    {"name": "models/gemini-3.5-flash-lite", "outputTokenLimit": 65536,
     "supportedGenerationMethods": ["generateContent", "countTokens"]}]}
GENERATED = {"candidates": [{"content": {"role": "model", "parts": [{"text": "OK"}]}, "finishReason": "STOP"}],
             "usageMetadata": {"promptTokenCount": 6, "candidatesTokenCount": 1, "totalTokenCount": 7},
             "modelVersion": "gemini-3.5-flash-lite"}

Reply = FakeResponse | type[Exception]


def _check_gemini(monkeypatch: pytest.MonkeyPatch, listing: Reply,
                  probe: Reply | None = None) -> tuple[Any, list[dict[str, Any]]]:
    """validate_gemini_key against fake HTTP answers; returns (result, every request made)."""
    import requests

    wiz = load_wizard()
    requests_made: list[dict[str, Any]] = []

    def answer(reply: Reply | None, request: dict[str, Any]) -> FakeResponse:
        requests_made.append(request)
        assert reply is not None, f"unexpected request: {request['url']}"
        if isinstance(reply, type):
            raise reply(f"HTTPSConnectionPool(host='generativelanguage.googleapis.com'): key {GEMINI_KEY}")
        return reply

    def fake_get(url: str, **kwargs: Any) -> FakeResponse:
        return answer(listing, {"method": "GET", "url": url, **kwargs})

    def fake_post(url: str, **kwargs: Any) -> FakeResponse:
        return answer(probe, {"method": "POST", "url": url, **kwargs})

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(requests, "post", fake_post)
    result = wiz.validate_gemini_key(GEMINI_KEY)
    assert GEMINI_KEY not in result.message
    for request in requests_made:
        # The key only ever travels in the x-goog-api-key header.
        assert request["headers"] == {"x-goog-api-key": GEMINI_KEY}
        assert GEMINI_KEY not in request["url"] and GEMINI_KEY not in json.dumps(request.get("params"))
        assert GEMINI_KEY not in json.dumps(request.get("json"))
        assert request["url"].startswith("https://generativelanguage.googleapis.com/v1beta/models")
    return result, requests_made


def test_gemini_key_check_lists_models_then_makes_one_tiny_request(monkeypatch: pytest.MonkeyPatch) -> None:
    result, made = _check_gemini(monkeypatch, FakeResponse(200, MODEL_LIST), FakeResponse(200, GENERATED))
    assert (result.status, result.message) == ("ok", "")
    listing, probe = made
    assert listing["url"] == "https://generativelanguage.googleapis.com/v1beta/models"
    assert listing["params"] == {"pageSize": 1000}
    assert probe["url"] == ("https://generativelanguage.googleapis.com/v1beta/models/"
                            "gemini-3.5-flash-lite:generateContent")
    assert probe["json"]["generationConfig"]["maxOutputTokens"] <= 32
    assert len(probe["json"]["contents"]) == 1


def test_gemini_key_check_notes_a_missing_preferred_model(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = {"models": [m for m in MODEL_LIST["models"] if "hydrogen" not in m["name"]]}
    result, _ = _check_gemini(monkeypatch, FakeResponse(200, listing), FakeResponse(200, GENERATED))
    assert result.status == "ok" and "gemini-4-hydrogen" in result.message


@pytest.mark.parametrize(("listing", "status", "expected"), [
    (FakeResponse(400, GEMINI_BAD_KEY), "invalid", "TAMAMINI"),
    (FakeResponse(401, {"error": {"code": 401, "status": "UNAUTHENTICATED", "message": "x"}}), "invalid", "TAMAMINI"),
    (FakeResponse(403, GEMINI_DENIED), "invalid", "TAMAMINI"),
    (FakeResponse(429, GEMINI_PER_MINUTE), "ok", "yoğun"),
    (FakeResponse(400, GEMINI_LOCATION), "location", "User location is not supported"),
    (FakeResponse(503, GEMINI_OVERLOADED), "unreachable", "HTTP 503"),
    (FakeResponse(200, None), "unreachable", "beklenmeyen"),  # e.g. a captive portal's HTML page
    (FakeResponse(400, {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "Odd request."}}),
     "unreachable", "Odd request."),
])
def test_gemini_key_check_without_the_tiny_request(monkeypatch: pytest.MonkeyPatch, listing: FakeResponse,
                                                   status: str, expected: str) -> None:
    result, made = _check_gemini(monkeypatch, listing)  # a second request would fail the test
    assert result.status == status and expected in result.message
    assert len(made) == 1


@pytest.mark.parametrize("error", ["ConnectionError", "Timeout", "SSLError"])
def test_gemini_key_check_network_errors(monkeypatch: pytest.MonkeyPatch, error: str) -> None:
    import requests

    result, _ = _check_gemini(monkeypatch, getattr(requests.exceptions, error))
    assert result.status == "unreachable" and result.message.startswith("Gemini:")


@pytest.mark.parametrize(("probe", "status", "expected"), [
    (FakeResponse(429, GEMINI_NO_FREE_QUOTA), "no_quota", "limit: 0"),
    (FakeResponse(429, GEMINI_ZERO_QUOTA_VALUE), "no_quota", "YENİ bir"),
    (FakeResponse(400, GEMINI_NO_FREE_TIER_COUNTRY), "no_quota", "billing"),
    (FakeResponse(400, GEMINI_LOCATION), "location", "VPN"),
    (FakeResponse(403, GEMINI_DENIED), "invalid", "TAMAMINI"),
    # The key is fine in all of these: busy, Google's trouble, a renamed test model, no network.
    (FakeResponse(429, GEMINI_PER_MINUTE), "ok", ""),
    (FakeResponse(503, GEMINI_OVERLOADED), "ok", ""),
    (FakeResponse(500, None), "ok", ""),
    (FakeResponse(404, GEMINI_NOT_FOUND), "ok", ""),
    ("ConnectionError", "ok", ""),
    ("Timeout", "ok", ""),
])
def test_gemini_key_check_tiny_request_outcomes(monkeypatch: pytest.MonkeyPatch, probe: Any,
                                                status: str, expected: str) -> None:
    import requests

    reply = getattr(requests.exceptions, probe) if isinstance(probe, str) else probe
    result, made = _check_gemini(monkeypatch, FakeResponse(200, MODEL_LIST), reply)
    assert result.status == status and expected in result.message
    assert [r["method"] for r in made] == ["GET", "POST"]


def test_limit_zero_is_not_confused_with_other_limits() -> None:
    wiz = load_wizard()
    for text in ("limit: 0", "limit:0, model: x", "\nlimit: 0. Please retry in 59s."):
        assert wiz._ZERO_LIMIT.search(text), text
    for text in ("limit: 0.5. Please retry", "limit: 05", "limit: 20", "limit: 2"):
        assert not wiz._ZERO_LIMIT.search(text), text


@needs_posix
def test_gemini_step_asks_until_a_key_works(world: World, monkeypatch: pytest.MonkeyPatch,
                                            capfd: pytest.CaptureFixture[str]) -> None:
    wiz = world.wiz
    full = f"{LOGIN}/kanal"
    checks = {"AQ.wrong-but-long-enough-key": wiz.KeyCheck("invalid", wiz.GEMINI_INVALID),
              GEMINI_KEY: wiz.KeyCheck("ok")}
    seen: list[str] = []

    def validate(key: str) -> Any:
        seen.append(key)
        return checks[key]

    monkeypatch.setattr(wiz, "validate_gemini_key", validate)
    # Empty (clipboard empty too), Ctrl+V as a bare "\x16" (counts as empty), a failed paste,
    # a wrong key, then the right one.
    secrets = Prompter([(r"Gemini API anahtarı", ["", "\x16", "v", "AQ.wrong-but-long-enough-key", GEMINI_KEY])])
    # An old Claude key on GitHub: the user keeps it this time.
    world.update_state(secrets={full: {"ANTHROPIC_API_KEY": ANTHROPIC_KEY}})
    world.answer(monkeypatch, Prompter([(r"Ücretli Claude anahtarı GitHub'dan silinsin mi", "h")]), secrets)
    have = {"ANTHROPIC_API_KEY"}
    wiz.gemini_step(full, have)
    assert seen == ["AQ.wrong-but-long-enough-key", GEMINI_KEY]  # the failed paste was never sent
    assert [c["argv"][2] for c in world.calls_of("secret", "set")] == ["GEMINI_API_KEY"]
    assert world.state["secrets"][full] == {"GEMINI_API_KEY": GEMINI_KEY, "ANTHROPIC_API_KEY": ANTHROPIC_KEY}
    assert world.opened_urls == ["https://aistudio.google.com/apikey"]
    out, err = capfd.readouterr()
    assert "kredi kartı gerekmez" in out and "EKLEMEYİN" in out and "ürünlerini geliştirmek" in out
    # A new project, never one with billing (a paid-tier key also passes the key check).
    assert "YENİ bir proje oluşturun" in out and "Faturalandırması (billing) açık bir proje SEÇMEYİN" in out
    assert "önerileni seçin" not in out
    assert out.count("zorunlu") == 2 and "Yalnızca 1 karakter" in err and "TAMAMINI" in err
    assert len(secrets.asked) == 5
    assert "ANTHROPIC_API_KEY" in out and "ÜCRETLİDİR" in out and "duruyor ama kullanılmıyor" in out
    assert f"https://github.com/{full}/settings/secrets/actions" in out
    assert not world.calls_of("secret", "delete")
    assert_nothing_private(out + err)


@needs_posix
@pytest.mark.parametrize(("status", "answer", "stored"), [
    ("location", "", True),  # default: save (GitHub's servers may be allowed)
    ("no_quota", "", False),  # default: do not save a key that cannot write anything
    ("no_quota", "e", True),
])
def test_gemini_step_offers_to_save_a_key_google_does_not_serve_here(
        world: World, monkeypatch: pytest.MonkeyPatch, status: str, answer: str, stored: bool) -> None:
    wiz = world.wiz
    results = [wiz.KeyCheck(status, "x"), wiz.KeyCheck("ok")]
    monkeypatch.setattr(wiz, "validate_gemini_key", lambda key: results.pop(0))
    world.answer(monkeypatch, Prompter([(r"yine de kaydedilsin mi", answer)]),
                 Prompter([(r"Gemini API anahtarı", GEMINI_KEY)]))
    have: set[str] = set()
    wiz.gemini_step(f"{LOGIN}/kanal", have)
    assert have == {"GEMINI_API_KEY"}
    assert len(results) == (1 if stored else 0)  # not stored: asked again and checked again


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
