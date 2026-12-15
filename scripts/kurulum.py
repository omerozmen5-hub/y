#!/usr/bin/env python3
"""ytauto kurulum sihirbazı: kanalı tek seferde, adım adım kurar.

Bunu doğrudan çalıştırmanız gerekmez: Windows'ta ``KURULUM.bat``, macOS'ta
``KURULUM.command`` dosyasına çift tıklayın; Linux'ta ``bash kurulum.sh`` çalıştırın.

Sihirbaz şunları kendisi yapar:

1. Proje için ayrı bir Python ortamı (.venv) kurar ve kendini onun içinde yeniden başlatır.
2. GitHub'a giriş yaptırır (tarayıcıda onay), repoyu oluşturur ve kodu yükler.
3. Gemini (Google, ücretsiz) ve Pixabay (ücretsiz) anahtarlarını sorar ve gerçekten
   çalıştıklarını test eder. Elinde eski bir Pexels anahtarı olan, onu da ekleyebilir.
4. Google Cloud adımlarında sayfaları tek tek açar, YouTube iznini alır ve videoların
   hangi kanala yükleneceğini gösterir.
5. Bütün anahtarları GitHub Secrets'a şifreli kaydeder. Anahtarlar diske yazılmaz,
   ekrana basılmaz ve komut satırında görünmez (GitHub CLI'ye stdin ile verilir).
6. GitHub'da bir deneme videosu ürettirir (YouTube'a yüklemeden), indirip açar.

Yarıda kalırsa tekrar çalıştırın: tamamlanan adımlar atlanır. YouTube iznini yenilemek
veya bir anahtarı değiştirmek için de sihirbazı tekrar çalıştırmanız yeterlidir. Daha önce
bu sihirbazla kurulmuş bir repo, yeni indirilen sürümle güncellenebilir (video geçmişi ve
ayarlar korunur).
"""
from __future__ import annotations

import argparse
import getpass
import importlib.util
import inspect
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unicodedata
import webbrowser
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath
from types import ModuleType
from typing import Any, Literal, TypeVar
from urllib.parse import unquote, urlparse

MIN_PYTHON = (3, 10)
# `gh secret list --json` (used to skip keys that are already stored) first appeared in
# GitHub CLI 2.36.0; every other gh flag and JSON field used below is older (checked
# against the gh 2.30-2.45 sources; `gh repo list <owner> --json name,description,isFork,
# isArchived,pushedAt --limit` against gh 2.36.0). Older releases fail with "unknown flag".
MIN_GH = (2, 36)
TOTAL_STEPS = 7

# The project folder. Everything the wizard touches is derived from ROOT at call time.
ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent  # where get_refresh_token.py lives
BRANCH = "main"
REMOTE_REF = f"refs/remotes/origin/{BRANCH}"
WORKFLOW_FILE = "youtube.yml"
DEFAULT_REPO_NAME = "youtube-otomasyon"
REPO_DESCRIPTION = "Otomatik YouTube kanalı (ytauto)"
CONFIG_FILE = "config.yaml"
# A byte-identical, never edited copy of the version's config.yaml. An update merges the
# user's changes on GitHub against the copy that the installed version shipped (its merge base).
CONFIG_TEMPLATE_FILE = "scripts/config.default.yaml"
DEFAULT_HISTORY_FILE = "data/history.json"
# Files whose presence on GitHub's main branch marks the repo as a ytauto project.
YTAUTO_MARKERS = ("scripts/kurulum.py", "src/ytauto/__init__.py")
# Shell launchers that must stay executable in git (macOS/Linux run them directly).
EXECUTABLE_FILES = ("kurulum.sh", "KURULUM.command")
CHILD_ENV = "YTAUTO_KURULUM_CHILD"
TURKEY_UTC_OFFSET = 3  # Türkiye has used UTC+3 all year round since 2016

# What the wizard itself imports (key checks, YouTube permission, YAML), not the runtime's needs.
VENV_PACKAGES = [
    "google-auth-oauthlib>=1.2",
    "google-api-python-client>=2.130",
    "google-auth>=2.29",
    "requests>=2.31",
    "PyYAML>=6.0",
]

GEMINI_SECRET = "GEMINI_API_KEY"
# Optional since Gemini writes the scripts: never asked for; an existing secret is left alone.
ANTHROPIC_SECRET = "ANTHROPIC_API_KEY"
PIXABAY_SECRET = "PIXABAY_API_KEY"
PEXELS_SECRET = "PEXELS_API_KEY"
YOUTUBE_SECRETS = ("YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN")
SECRET_NAMES = (GEMINI_SECRET, PIXABAY_SECRET, PEXELS_SECRET, *YOUTUBE_SECRETS)

URL_GEMINI_KEYS = "https://aistudio.google.com/apikey"
# Gemini REST API. The key always travels in the x-goog-api-key header, never in a URL.
URL_GEMINI_API = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_PREFERRED_MODEL = "gemini-4-hydrogen"  # the best model of the free tier (only reported)
GEMINI_PROBE_MODEL = "gemini-3.5-flash-lite"  # the largest free daily quota: a tiny test request
URL_PIXABAY_REGISTER = "https://pixabay.com/accounts/register/"
URL_PIXABAY_API_DOCS = "https://pixabay.com/api/docs/"
URL_PIXABAY_API = "https://pixabay.com/api/"
URL_PEXELS_SEARCH = "https://api.pexels.com/v1/search"
URL_GCP_NEW_PROJECT = "https://console.cloud.google.com/projectcreate"
URL_GCP_YOUTUBE_API = "https://console.cloud.google.com/apis/library/youtube.googleapis.com"
URL_GCP_AUTH = "https://console.cloud.google.com/auth/overview"
URL_GCP_BRANDING = "https://console.cloud.google.com/auth/branding"
URL_GCP_AUDIENCE = "https://console.cloud.google.com/auth/audience"
URL_GCP_NEW_CLIENT = "https://console.cloud.google.com/auth/clients/create"
URL_GOOGLE_PERMISSIONS = "https://myaccount.google.com/permissions"
URL_YT_CREATE_CHANNEL = "https://www.youtube.com/create_channel"
URL_YT_AUDIT = "https://support.google.com/youtube/contact/yt_api_form"
URL_YT_VERIFY = "https://www.youtube.com/verify"
URL_GIT_DOWNLOAD = "https://git-scm.com/downloads"
URL_GH_DOWNLOAD = "https://cli.github.com"
URL_GH_INSTALL_LINUX = "https://github.com/cli/cli/blob/trunk/docs/install_linux.md"
URL_PYTHON_DOWNLOAD = "https://www.python.org/downloads/"

OAUTH_TIMEOUT_SECONDS = 600
WAIT_POLL_SECONDS = 0.5  # how often a blocking wait checks for Ctrl+C (see run_interruptibly)
WATCH_ATTEMPTS = 4  # `gh run watch` is restarted if the connection drops mid-run

# Windows without long path support cannot open a path of 260 (MAX_PATH) characters or
# more. The longest file the packages in VENV_PACKAGES (and their dependencies) install is
# 84 characters long below site-packages (google-api-python-client 2.204: a discovery
# document); the longest compiled .pyc is 89 (google-api-core 2.46, in __pycache__). The
# project folder must be short enough for LONGEST_PACKAGE_PATH, which leaves room for both
# plus some growth in newer package versions.
WINDOWS_MAX_PATH = 260
LONGEST_PACKAGE_PATH = 110
SHORT_FOLDER_EXAMPLE = "C:\\ytauto"

TrialOutcome = Literal["passed", "failed", "skipped", "unknown"]
_T = TypeVar("_T")


class SetupError(Exception):
    """A step failed in a way the user has to fix; the message says how."""


# --------------------------------------------------------------------------- console
_SECRETS: set[str] = set()


def remember_secret(value: str) -> None:
    """Register a secret so that it is masked in everything the wizard prints."""
    if len(value) >= 6:
        _SECRETS.add(value)


def redact(text: str) -> str:
    for secret in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


def _configure_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            # Never crash on a character the console cannot show (old Windows code pages).
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            pass
    if os.name == "nt" and sys.stdout.isatty():
        os.system("")  # turns on ANSI colour support in the Windows console


_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def _print(text: str, *, err: bool = False) -> None:
    print(redact(text), file=sys.stderr if err else sys.stdout, flush=True)


def blank() -> None:
    _print("")


def title(text: str) -> None:
    blank()
    _print(_c("1;36", "=" * 66))
    _print(_c("1;36", f"  {text}"))
    _print(_c("1;36", "=" * 66))


def step_title(number: int, text: str) -> None:
    title(f"{number}/{TOTAL_STEPS}  {text}")


def ok(text: str) -> None:
    _print(_c("32", f"  [OK] {text}"))


def info(text: str) -> None:
    _print(f"  {text}")


def warn(text: str) -> None:
    _print(_c("33", f"  [!] {text}"))


def fail(text: str) -> None:
    _print(_c("1;31", f"  [HATA] {text}"), err=True)


_INPUT_CLOSED = "Klavye girişi okunamadı (pencere kapandı mı?). Sihirbazı tekrar çalıştırın."


def _read_line(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError as exc:
        raise SetupError(_INPUT_CLOSED) from exc


def ask(question: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    answer = _read_line(f"  {question}{suffix}: ").strip()
    return answer or default


def ask_yes(question: str, default: bool = True) -> bool:
    hint = "E/h" if default else "e/H"
    while True:
        answer = ask(f"{question} ({hint})").lower()
        if not answer:
            return default
        if answer in ("e", "evet", "y", "yes"):
            return True
        if answer in ("h", "hayır", "hayir", "n", "no"):
            return False
        info("Lütfen 'e' (evet) veya 'h' (hayır) yazın.")


# --------------------------------------------------------------------------- secrets: input
SecretKind = Literal["gemini", "pixabay", "pexels"]


@dataclass(frozen=True)
class SecretRule:
    """What a key of one kind looks like (to pick it out of extra copied text)."""

    token: re.Pattern[str]  # a whole word that is a plausible key
    inside: re.Pattern[str]  # a plausible key glued to other text (spaces already removed)
    min_length: int  # anything shorter is a failed paste, not a key
    # Default answer when a key found in the clipboard is offered. Only a shape specific
    # enough to be this kind of key is offered with "yes" as the default.
    clipboard_default: bool = True


SECRET_RULES: dict[str, SecretRule] = {
    # Google API keys are "AIza" + 35 characters; newer AI Studio keys start with "AQ.".
    "gemini": SecretRule(re.compile(r"AIza[0-9A-Za-z_-]{35}|AQ\.[0-9A-Za-z_.-]{20,}"),
                         re.compile(r"AIza[0-9A-Za-z_-]{35}|AQ\.[0-9A-Za-z_.-]{20,}"), 20),
    # Pixabay: digits, a dash, then hex digits.
    "pixabay": SecretRule(re.compile(r"\d{4,}-[0-9A-Fa-f]{16,}"), re.compile(r"\d{4,}-[0-9A-Fa-f]{16,}"), 15),
    # Pexels: a long run of letters and digits. That shape is common (it also matches inside
    # other keys), so a clipboard match is only offered with "no" as the default.
    "pexels": SecretRule(re.compile(r"[A-Za-z0-9]{30,}"), re.compile(r"[A-Za-z0-9]{30,}"), 20,
                         clipboard_default=False),
}
_QUOTES = "\"'`\u2018\u2019\u201c\u201d\u00ab\u00bb"  # straight, curly and angle quotes
CLIPBOARD_TIMEOUT_SECONDS = 8
CF_UNICODETEXT = 13
CREATE_NO_WINDOW = 0x08000000  # subprocess.CREATE_NO_WINDOW, which exists only on Windows


def _is_control(ch: str) -> bool:
    """Control, format and other invisible non-space characters (Unicode category C*)."""
    return unicodedata.category(ch).startswith("C")


def _key_tokens(text: str) -> list[str]:
    """The words of ``text`` without invisible characters and surrounding quotes."""
    visible = "".join(ch for ch in text if ch.isspace() or not _is_control(ch))
    words = (word.strip(_QUOTES) for word in visible.split())
    return [word for word in words if word]


# Key kinds from the most to the least distinctive shape. A kind never takes a key that
# has the shape of a kind before it in this list.
_KINDS_BY_SHAPE: tuple[SecretKind, ...] = ("gemini", "pixabay", "pexels")


def _more_distinctive_kinds(kind: SecretKind) -> tuple[SecretKind, ...]:
    return _KINDS_BY_SHAPE[:_KINDS_BY_SHAPE.index(kind)]


def _other_kinds_keys(text: str, kind: SecretKind) -> str:
    """``text`` with every key of a more distinctive kind blanked out.

    The Gemini key copied in step 4 is often still in the clipboard in step 5, and the
    Pexels pattern matches inside it: it must never be offered (or sent) as a Pexels key.
    """
    for other in _more_distinctive_kinds(kind):
        text = SECRET_RULES[other].inside.sub(" ", text)
    return text


def find_key(text: str, kind: SecretKind) -> str | None:
    """A plausible key of this kind in ``text`` (which may hold other words too), else None.

    Keys of another kind (e.g. a Gemini key when a Pexels key is wanted) are never returned.
    """
    rule = SECRET_RULES[kind]
    tokens = _key_tokens(text)
    for token in tokens:
        if rule.token.fullmatch(token) and not _belongs_to_another_kind(token, kind):
            return token
    glued = _other_kinds_keys("".join(tokens), kind)  # e.g. "key=AIza..." or a key split over two lines
    m = rule.inside.search(glued)
    return m.group(0) if m else None


def _belongs_to_another_kind(token: str, kind: SecretKind) -> bool:
    return any(SECRET_RULES[other].inside.search(token) for other in _more_distinctive_kinds(kind))


def clean_secret(text: str, kind: SecretKind) -> str:
    """The key from what was typed or pasted: no spaces, line breaks, invisible characters or
    quotes. When the text holds a plausible key of this kind among other words, only the key;
    any other shape is kept as it is (key formats change; the online check decides)."""
    return find_key(text, kind) or "".join(_key_tokens(text)).strip(_QUOTES)


def mask_preview(value: str) -> str:
    """At most the first 4 and the last 4 characters, e.g. "AIza...AbCd" (safe to print)."""
    shown = min(4, len(value) // 4)
    return f"{value[:shown]}...{value[-shown:]}" if shown else "***"


def _is_windows() -> bool:
    return sys.platform == "win32"


def paste_hint() -> str:
    system = platform.system()
    if system == "Windows":
        return "Ctrl+V veya farenin sağ tuşu"
    if system == "Darwin":
        return "Cmd+V"
    return "Ctrl+Shift+V veya farenin sağ tuşu"


def _retry_paste_hint() -> str:
    """Another way to paste than the usual shortcut (Turkish, for after a failed paste)."""
    system = platform.system()
    if system == "Windows":
        return "Farenin sağ tuşuyla yapıştırmayı deneyin"
    if system == "Darwin":
        return "Cmd+V ile (veya Düzen > Yapıştır menüsünden) yapıştırmayı deneyin"
    return "Farenin sağ tuşu > Yapıştır (Paste) ile yapıştırmayı deneyin"


@dataclass(frozen=True)
class WinConsole:
    """The msvcrt console functions the masked reader needs (replaced in tests)."""

    getwch: Callable[[], str]
    putwch: Callable[[str], object]
    kbhit: Callable[[], object]


def _windows_console() -> WinConsole | None:
    """The Windows console, or None when stdin is not an interactive console (redirected)."""
    if sys.platform != "win32":
        return None
    import msvcrt

    stdin = sys.stdin
    # Like getpass.win_getpass: a replaced or redirected stdin is read as a plain line.
    if stdin is None or not stdin.isatty() or stdin is not sys.__stdin__:
        return None
    return WinConsole(msvcrt.getwch, msvcrt.putwch, msvcrt.kbhit)


def _paste_text(text: str) -> str:
    """Clipboard text as typed characters: invisible ones dropped, whitespace runs as one space."""
    visible = "".join(ch for ch in text if ch.isspace() or not _is_control(ch))
    return " ".join(visible.split())


def read_masked_windows(prompt: str, console: WinConsole, clipboard: Callable[[], str | None]) -> str:
    """Read a secret in the Windows console, echoing one '*' per character.

    getpass.getpass shows nothing at all there, and in the classic console Ctrl+V often
    arrives as the control character 0x16 instead of the clipboard text (so the "key" was
    that one character). Here Ctrl+V reads the clipboard itself. Enter ends, Ctrl+C interrupts,
    Backspace deletes one character, Esc clears everything; arrow and function keys and
    other control characters are ignored.
    """
    def put(text: str) -> None:
        for ch in text:
            console.putwch(ch)

    put(prompt)
    chars: list[str] = []
    while True:
        ch = console.getwch()
        if ch in ("\r", "\n"):
            break
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch in ("\x00", "\xe0"):  # prefix of an arrow/function key: swallow its key code
            console.getwch()
            continue
        if ch == "\x08":
            if chars:
                chars.pop()
                put("\b \b")
            continue
        if ch == "\x1b":
            put("\b \b" * len(chars))
            chars.clear()
            continue
        if ch == "\x16":
            pasted = _paste_text(clipboard() or "")
            chars.extend(pasted)
            put("*" * len(pasted))
            continue
        if _is_control(ch):
            continue
        chars.append(ch)
        put("*")
    # A paste that ended with a line break leaves "\n" waiting: it must not answer the next question.
    while console.kbhit():
        console.getwch()
    put("\r\n")
    return "".join(chars)


def _getpass_shows_stars() -> bool:
    """Whether this Python's getpass accepts echo_char (3.14+), so it can show '*' per character."""
    try:
        params = inspect.signature(getpass.getpass).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "echo_char" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def _read_secret_raw(prompt: str) -> str:
    if _is_windows():
        console = _windows_console()
        if console is None:
            return _read_line(prompt)
        return read_masked_windows(prompt, console, read_clipboard)
    read: Callable[..., str] = getpass.getpass
    try:
        return read(prompt, echo_char="*") if _getpass_shows_stars() else read(prompt)
    except EOFError as exc:
        raise SetupError(_INPUT_CLOSED) from exc


def _secret_hint() -> None:
    if _is_windows():
        echo = "stars" if _windows_console() is not None else "plain"
    else:
        echo = "stars" if _getpass_shows_stars() else "hidden"
    info(f"(Yapıştırmak için {paste_hint()}, sonra Enter.")
    if echo == "stars":
        info(" Her karakter ekranda '*' olarak görünür.")
    elif echo == "hidden":
        info(" Güvenlik için yapıştırdığınız ekranda hiç görünmez, imleç de kıpırdamaz; bu normaldir.")
    else:
        info(" Bu pencerede yapıştırdığınız ekranda görünür; ekranı kimseyle paylaşmayın.")
    info(" Anahtarı kopyaladıysanız yalnızca Enter'a basmanız da yeterli; panodan ben alırım.)")


def _key_from_clipboard(kind: SecretKind) -> str:
    """After an empty answer: the key in the clipboard, if the user confirms it ("" otherwise)."""
    text = read_clipboard()
    key = find_key(text, kind) if text else None
    if key is None:
        info("Anahtar girilmedi (panoda da bu türde bir anahtar yok).")
        return ""
    remember_secret(key)
    info(f"Panoda bir anahtar var: {mask_preview(key)} ({len(key)} karakter)")
    return key if ask_yes("Panodaki bu anahtar kullanılsın mı?", SECRET_RULES[kind].clipboard_default) else ""


def ask_secret(question: str, kind: SecretKind) -> str:
    """Read a key without showing it. Returns "" when nothing was entered (and the clipboard
    held no key the user wanted). The key is never printed, only a masked preview."""
    _secret_hint()
    min_length = SECRET_RULES[kind].min_length
    while True:
        value = clean_secret(_read_secret_raw(f"  {question}: "), kind)
        if not value:
            value = _key_from_clipboard(kind)
            if not value:
                return ""
        elif len(value) < min_length:
            fail(f"Yalnızca {len(value)} karakter alındı; anahtar tam yapıştırılamamış görünüyor.")
            info(f"{_retry_paste_hint()}. Ya da anahtarı yeniden kopyalayıp burada yalnızca Enter'a basın.")
            continue
        remember_secret(value)
        info(f"Alındı: {mask_preview(value)} ({len(value)} karakter)")
        return value


# --------------------------------------------------------------------------- secrets: clipboard
def _clipboard_command(cmd: Sequence[str], *, creationflags: int = 0) -> str | None:
    """Output of a clipboard tool, or None if it is missing, fails or hangs."""
    if shutil.which(cmd[0]) is None:
        return None
    try:
        proc = subprocess.run(list(cmd), stdin=subprocess.DEVNULL, capture_output=True, check=False,
                              timeout=CLIPBOARD_TIMEOUT_SECONDS, creationflags=creationflags)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    return bytes(proc.stdout).decode("utf-8", errors="replace").lstrip("\ufeff") or None


def _clipboard_win32() -> str | None:
    """The clipboard text through the Windows API (None elsewhere or on any failure)."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # Explicit types: the default int return type would cut 64-bit handles in half.
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    for attempt in range(5):  # another program may hold the clipboard for a moment
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05 * (attempt + 1))
    else:
        return None
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            return None
        try:
            return ctypes.wstring_at(pointer)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def read_clipboard(system: str | None = None) -> str | None:
    """The text in the clipboard, or None. Never raises and never prints the content."""
    try:
        name = system or platform.system()
        if name == "Windows":
            try:
                text = _clipboard_win32()
            except Exception:  # ctypes problems: the PowerShell fallback below
                text = None
            if text:
                return text
            return _clipboard_command(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Get-Clipboard -Raw"],
                creationflags=CREATE_NO_WINDOW)
        if name == "Darwin":
            return _clipboard_command(["pbpaste"])
        commands = [["xclip", "-selection", "clipboard", "-o"], ["xsel", "--clipboard", "--output"]]
        if os.environ.get("WAYLAND_DISPLAY"):
            commands.insert(0, ["wl-paste", "--no-newline"])
        for cmd in commands:
            text = _clipboard_command(cmd)
            if text:
                return text
        return None
    except Exception:  # the clipboard is only a convenience: never let it stop the setup
        return None


def wait_enter(text: str = "Hazır olunca Enter'a basın") -> None:
    _read_line(f"  -> {text}... ")


def open_url(url: str) -> None:
    info(_c("4", url))
    try:
        webbrowser.open(url, new=2)
    except Exception:  # a missing browser must not stop the setup; the URL is printed
        pass


def browser_available() -> bool:
    try:
        webbrowser.get()
    except webbrowser.Error:
        return False
    return True


# --------------------------------------------------------------------------- processes
def _output(proc: subprocess.CompletedProcess[str]) -> str:
    return ((proc.stderr or "") + (proc.stdout or "")).strip()


def _tail(text: str, limit: int = 1500) -> str:
    return text[-limit:]


def _mask(arg: str) -> str:
    """Hide long token-like arguments in error messages (secrets never go in argv anyway)."""
    return "***" if len(arg) > 40 and " " not in arg and "/" not in arg and "\\" not in arg else arg


def run(
    cmd: Sequence[str],
    *,
    check: bool = True,
    input_text: str | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command without a shell and capture its output.

    stdin is closed (or carries ``input_text``), so a command can never wait for an
    invisible prompt. Raises SetupError on failure when ``check``.
    """
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=str(cwd or ROOT),
            input=input_text,
            stdin=None if input_text is not None else subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
            env=dict(env) if env is not None else None,
        )
    except FileNotFoundError as exc:
        raise SetupError(f"'{cmd[0]}' programı bulunamadı. Kurulu olduğundan emin olun.") from exc
    if check and proc.returncode != 0:
        shown = " ".join(_mask(a) for a in cmd)
        raise SetupError(f"Komut başarısız oldu ({proc.returncode}): {shown}\n{_tail(_output(proc))}")
    return proc


def _gh_env(*, prompts: bool) -> dict[str, str]:
    env = dict(os.environ)
    env["GH_NO_UPDATE_NOTIFIER"] = "1"
    if not prompts:
        env["GH_PROMPT_DISABLED"] = "1"
    return env


def run_interactive(cmd: Sequence[str], env: Mapping[str, str] | None = None) -> int:
    """Run a command attached to this terminal (the user sees it and can answer it)."""
    try:
        return subprocess.run(list(cmd), cwd=str(ROOT), check=False,
                              env=dict(env) if env is not None else None).returncode
    except FileNotFoundError as exc:
        raise SetupError(f"'{cmd[0]}' programı bulunamadı. Kurulu olduğundan emin olun.") from exc


def gh(args: Sequence[str], *, check: bool = True, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return run(["gh", *args], check=check, input_text=input_text, env=_gh_env(prompts=False))


def gh_interactive(args: Sequence[str]) -> int:
    return run_interactive(["gh", *args], env=_gh_env(prompts=True))


def git(args: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"  # fail with a message instead of waiting for a password
    return run(["git", *args], check=check, env=env)


def run_interruptibly(func: Callable[[], _T], *, name: str = "ytauto-bekleme") -> _T:
    """Run a blocking call in a helper thread, waiting for it in a way that Ctrl+C can stop.

    On Windows, Ctrl+C does not wake a thread that blocks in a socket wait (such as the
    local web server that receives Google's redirect): the KeyboardInterrupt would only
    arrive when the wait ends. Here the main thread waits in short steps instead, so
    Ctrl+C works within WAIT_POLL_SECONDS on every OS. The helper is a daemon thread, so
    an abandoned wait never keeps the wizard alive. The call's result is returned and
    its exception is re-raised unchanged.
    """
    result: list[_T] = []
    error: list[BaseException] = []

    def target() -> None:
        try:
            result.append(func())
        except BaseException as exc:  # handed over to the waiting thread below
            error.append(exc)

    worker = threading.Thread(target=target, name=name, daemon=True)
    worker.start()
    while worker.is_alive():
        worker.join(WAIT_POLL_SECONDS)
    if error:
        raise error[0]
    return result[0]


# --------------------------------------------------------------------------- paths & yaml
def config_path() -> Path:
    return ROOT / CONFIG_FILE


def workflow_path() -> Path:
    return ROOT / ".github" / "workflows" / WORKFLOW_FILE


def venv_dir() -> Path:
    return ROOT / ".venv"


def load_yaml(path: Path) -> Any:
    """Parsed YAML, or None when the file or PyYAML is missing or the file is invalid."""
    try:
        import yaml
    except ImportError:
        return None
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None


def history_file() -> str:
    cfg = load_yaml(config_path())
    value = cfg.get("history_path") if isinstance(cfg, dict) else None
    return str(value).replace("\\", "/") if isinstance(value, str) and value.strip() else DEFAULT_HISTORY_FILE


# --------------------------------------------------------------------------- preparation: venv
def venv_python(venv: Path | None = None, *, windows: bool | None = None) -> Path:
    base = venv or venv_dir()
    is_windows = os.name == "nt" if windows is None else windows
    if is_windows:
        return base / "Scripts" / "python.exe"
    return base / "bin" / "python"


def running_in_project_venv() -> bool:
    if sys.prefix == getattr(sys, "base_prefix", sys.prefix):
        return False
    try:
        return Path(sys.prefix).resolve() == venv_dir().resolve()
    except OSError:
        return False


def venv_failure_hint(output: str, system: str | None = None) -> str:
    """An install hint for a failed ``python -m venv`` (Debian/Ubuntu lack ensurepip)."""
    if (system or platform.system()) != "Linux":
        return ""
    minor = f"{sys.version_info[0]}.{sys.version_info[1]}"
    if "ensurepip" in output or "python3-venv" in output or "venv" in output:
        return (
            "\n  Debian/Ubuntu'da eksik paketi kurup sihirbazı tekrar çalıştırın:\n"
            f"    sudo apt install python3-venv python{minor}-venv"
        )
    return "\n  Debian/Ubuntu'da şunu deneyin: sudo apt install python3-venv"


def windows_long_paths_enabled() -> bool:
    """Whether Windows' long path support (LongPathsEnabled) is on. Always True elsewhere."""
    if sys.platform != "win32":
        return True
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
            value, _kind = winreg.QueryValueEx(key, "LongPathsEnabled")
    except OSError:
        return False  # the value is missing on systems where it was never turned on
    return bool(value == 1)


def windows_path_too_long(venv: Path | PureWindowsPath, *, long_paths_enabled: bool) -> bool:
    """Whether pip would fail in ``venv`` on Windows because of the 260-character path limit."""
    if long_paths_enabled:
        return False
    site_packages = PureWindowsPath(venv) / "Lib" / "site-packages"
    return len(str(site_packages)) + 1 + LONGEST_PACKAGE_PATH >= WINDOWS_MAX_PATH


def windows_venv_problem(venv: Path | PureWindowsPath, *, windows: bool | None = None,
                         long_paths_enabled: bool | None = None) -> str | None:
    """A Turkish explanation if the packages cannot be installed into ``venv`` (Windows path limit).

    The folder that holds ``venv`` (the project folder) has to move to a shorter path then.
    """
    if not (os.name == "nt" if windows is None else windows):
        return None
    enabled = windows_long_paths_enabled() if long_paths_enabled is None else long_paths_enabled
    if not windows_path_too_long(venv, long_paths_enabled=enabled):
        return None
    root = PureWindowsPath(venv).parent
    return (
        f"Proje klasörünün yolu Windows için çok uzun ({len(str(root))} karakter):\n  {root}\n"
        "  Windows'ta uzun dosya yolu desteği kapalı olduğu için gerekli paketler bu klasöre kurulamaz.\n"
        f"  Çözüm: KURULUM.bat dosyasının bulunduğu klasörü kısa bir yere taşıyın, ör. {SHORT_FOLDER_EXAMPLE}\n"
        "  (Dosya Gezgini'nde klasörü kesip C: sürücüsüne yapıştırın ve adını ytauto yapın).\n"
        "  Sonra oradaki KURULUM.bat dosyasına çift tıklayın."
    )


# pip output that means it could not download the packages (no internet, proxy, firewall).
_PIP_NETWORK_ERRORS = ("connection", "timed out", "timeout", "ssl", "certificate", "proxy",
                       "getaddrinfo", "name resolution", "temporary failure", "network is unreachable",
                       "no matching distribution", "could not find a version")


def pip_failure_hint(output: str, *, windows: bool | None = None) -> str:
    """A Turkish explanation for a failed ``pip install``, based on its output."""
    lowered = output.lower()
    is_windows = os.name == "nt" if windows is None else windows
    if "long path" in lowered or (is_windows and ("errno 2" in lowered or "no such file or directory" in lowered)):
        return ("Dosya yolu Windows için çok uzun. KURULUM.bat dosyasının bulunduğu klasörü kısa bir yere "
                f"taşıyın (ör. {SHORT_FOLDER_EXAMPLE}) ve sihirbazı oradan tekrar çalıştırın.")
    if "no space left" in lowered or "errno 28" in lowered or "not enough space" in lowered:
        return "Diskte yer kalmamış. Biraz yer açıp sihirbazı tekrar çalıştırın."
    if any(text in lowered for text in _PIP_NETWORK_ERRORS):
        return ("İnternet bağlantınızı kontrol edip tekrar deneyin. Antivirüs, VPN veya kurumsal ağ "
                "indirmeleri engelliyor olabilir.")
    if "permission denied" in lowered or "access is denied" in lowered or "winerror 5" in lowered:
        return ("Bir dosyaya yazılamadı. Açık olan diğer kurulum pencerelerini kapatın (antivirüs de "
                "dosyayı kilitliyor olabilir) ve sihirbazı tekrar çalıştırın.")
    return ("Sihirbazı bir kez daha çalıştırın. Sorun sürerse bu pencerenin ekran görüntüsünü (aşağıdaki "
            "pip çıktısıyla birlikte) Claude'a gönderin.")


def _read_marker(marker: Path) -> str:
    """The package list a finished install wrote into .venv ("" if there is none)."""
    try:
        return marker.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _venv_usable(py: Path) -> bool:
    if not py.exists():
        return False
    try:
        version = subprocess.run(
            [str(py), "-c", "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"],
            capture_output=True, check=False, timeout=60,
        )
        if version.returncode != 0:
            return False
        pip = subprocess.run([str(py), "-m", "pip", "--version"], capture_output=True, check=False, timeout=120)
        return pip.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_venv_and_reexec(argv: Sequence[str]) -> int | None:
    """Create .venv with the needed packages and re-run this script inside it.

    Returns the child's exit code, or None when this process should do the setup itself
    (it already runs inside the project's .venv).
    """
    if running_in_project_venv() or os.environ.get(CHILD_ENV) == "1":
        return None
    title("Hazırlık: Python ortamı")
    venv = venv_dir()
    py = venv_python(venv)
    marker = venv / ".ytauto-setup-ok"
    wanted = "\n".join(VENV_PACKAGES)
    usable = _venv_usable(py)
    if not usable or _read_marker(marker) != wanted:
        problem = windows_venv_problem(venv)  # stop before pip fails half-way on a long path
        if problem:
            raise SetupError(problem)
    if not usable:
        info("Proje için ayrı bir Python ortamı (.venv) oluşturuluyor...")
        cmd = [sys.executable, "-m", "venv"]
        if venv.exists():
            cmd.append("--clear")  # a broken or half-made .venv from an earlier attempt
        proc = subprocess.run([*cmd, str(venv)], capture_output=True, text=True, check=False)
        if proc.returncode != 0 or not _venv_usable(py):
            shutil.rmtree(venv, ignore_errors=True)  # never leave a half-made .venv behind
            out = ((proc.stderr or "") + (proc.stdout or "")).strip()
            raise SetupError(f"Python ortamı (.venv) oluşturulamadı:\n  {_tail(out, 800)}{venv_failure_hint(out)}")
    if _read_marker(marker) != wanted:
        info("Gerekli paketler yükleniyor (internet hızına göre 1-3 dakika sürer)...")
        proc = run([str(py), "-m", "pip", "install", "--disable-pip-version-check", "-q", *VENV_PACKAGES],
                   check=False)
        if proc.returncode != 0:
            out = _output(proc)
            raise SetupError(f"Paketler yüklenemedi. {pip_failure_hint(out)}\n  pip çıktısı:\n{_tail(out)}")
        marker.write_text(wanted, encoding="utf-8")
    ok("Python ortamı hazır")
    env = dict(os.environ)
    env[CHILD_ENV] = "1"
    child = subprocess.Popen([str(py), str(Path(__file__).resolve()), *argv], cwd=str(ROOT), env=env)
    while True:
        try:
            return child.wait()
        except KeyboardInterrupt:
            # Ctrl+C reaches the child too; it stops cleanly and prints its own message.
            continue


# --------------------------------------------------------------------------- step 1: tools
def gh_version() -> tuple[int, int] | None:
    proc = run(["gh", "--version"], check=False)
    m = re.search(r"gh version (\d+)\.(\d+)", proc.stdout or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def gh_upgrade_hint(system: str | None = None) -> str:
    """How to get a newer GitHub CLI on this OS."""
    name = system or platform.system()
    if name == "Windows":
        return ("Başlat menüsüne cmd yazıp Komut İstemi'ni açın ve şunu çalıştırın:\n"
                "    winget upgrade -e --id GitHub.cli\n"
                f"  (olmazsa {URL_GH_DOWNLOAD} adresinden yeni sürümü indirip kurun). Sonra bu pencereyi "
                "kapatıp KURULUM.bat dosyasına tekrar çift tıklayın.")
    if name == "Darwin":
        return ("Terminal'de şunu çalıştırın: brew upgrade gh\n"
                f"  (Homebrew kullanmıyorsanız {URL_GH_DOWNLOAD} adresinden yeni sürümü kurun), sonra "
                "sihirbazı tekrar başlatın.")
    return ("Dağıtımınızın paketindeki gh eski olabilir; GitHub'ın resmî paket deposundan kurun:\n"
            f"    {URL_GH_INSTALL_LINUX}\n"
            "  Sonra sihirbazı tekrar çalıştırın: bash kurulum.sh")


def check_tools() -> None:
    step_title(1, "Gerekli programlar")
    missing = [name for name in ("git", "gh") if shutil.which(name) is None]
    if missing:
        links = {"git": f"Git: {URL_GIT_DOWNLOAD}", "gh": f"GitHub CLI: {URL_GH_DOWNLOAD}"}
        raise SetupError(
            "Eksik program: " + ", ".join(missing) + "\n  "
            + "\n  ".join(links[m] for m in missing)
            + "\n  (KURULUM.bat / KURULUM.command bunları otomatik kurmayı teklif eder.)"
        )
    if run(["git", "--version"], check=False).returncode != 0:
        raise SetupError(
            "git çalışmadı. macOS'ta açılan 'Command Line Developer Tools' kurulumunu tamamlayıp "
            "sihirbazı tekrar çalıştırın."
        )
    version = gh_version()
    if version is None:
        raise SetupError(f"GitHub CLI (gh) çalışmadı. Yeniden kurun: {URL_GH_DOWNLOAD}")
    if version < MIN_GH:
        raise SetupError(
            f"GitHub CLI (gh) sürümünüz çok eski ({version[0]}.{version[1]}); sihirbaz en az "
            f"{MIN_GH[0]}.{MIN_GH[1]} sürümünü ister (eski sürümlerde kullandığı bazı seçenekler yok).\n  "
            + gh_upgrade_hint()
        )
    ok(f"Python {platform.python_version()}, git ve GitHub CLI {version[0]}.{version[1]} bulundu")


# --------------------------------------------------------------------------- step 2: GitHub
def gh_scopes() -> set[str] | None:
    """OAuth scopes of the gh token, or None when GitHub does not report them."""
    proc = gh(["api", "-i", "user"], check=False)
    if proc.returncode != 0:
        return None
    for line in (proc.stdout or "").splitlines():
        if line.lower().startswith("x-oauth-scopes:"):
            return {s.strip() for s in line.split(":", 1)[1].split(",") if s.strip()}
        if not line.strip():
            break  # end of the headers
    return None


def _token_env_name() -> str | None:
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        if os.environ.get(name):
            return name
    return None


def _gh_login() -> None:
    env_name = _token_env_name()
    if env_name is not None:
        raise SetupError(f"{env_name} ortam değişkeni ayarlı; GitHub CLI tarayıcıyla giriş yapmıyor. "
                         f"{env_name} değişkenini kaldırıp sihirbazı tekrar çalıştırın.")
    info("Enter'a bastıktan sonra:")
    info("  1) 'Authenticate Git with your GitHub credentials?' sorulursa Enter (Yes).")
    info("  2) Ekranda 8 haneli bir kod çıkar; 'Press Enter to open github.com' deyince Enter.")
    info("  3) Açılan sayfada giriş yapın, kodu girin ve 'Authorize github' deyin.")
    info("     (GitHub hesabınız yoksa aynı sayfadan ücretsiz açabilirsiniz.)")
    wait_enter()
    code = gh_interactive(["auth", "login", "--hostname", "github.com", "--git-protocol", "https",
                           "--web", "--scopes", "workflow"])
    if code != 0:
        raise SetupError("GitHub girişi tamamlanmadı. Sihirbazı tekrar çalıştırın.")


def github_login() -> str:
    step_title(2, "GitHub girişi")
    env_name = _token_env_name()
    if env_name is not None:
        warn(f"{env_name} ortam değişkeni ayarlı; GitHub CLI onu kullanacak.")
    if gh(["auth", "status", "--hostname", "github.com"], check=False).returncode != 0:
        info("GitHub'a giriş yapmanız gerekiyor (tarayıcıda).")
        _gh_login()
    while True:
        login = gh(["api", "user", "--jq", ".login"]).stdout.strip()
        if not login:
            raise SetupError("GitHub kullanıcı adı okunamadı. Sihirbazı tekrar çalıştırın.")
        info(f"GitHub hesabı: {login}")
        if ask_yes("Bu GitHub hesabı kullanılsın mı?", True):
            break
        info("Kullanmak istediğiniz hesapla giriş yapın.")
        _gh_login()
    scopes = gh_scopes()
    if scopes is not None and "workflow" not in scopes:
        info("GitHub'a bir izin daha ('workflow': otomasyon dosyasını yükleme) vermeniz gerekiyor.")
        info("Enter'a basınca kod çıkar; tarayıcıda kodu girip onaylayın.")
        wait_enter()
        if gh_interactive(["auth", "refresh", "--hostname", "github.com", "--scopes", "workflow"]) != 0:
            raise SetupError("GitHub 'workflow' izni alınamadı. Sihirbazı tekrar çalıştırın.")
    if gh(["auth", "setup-git", "--hostname", "github.com"], check=False).returncode != 0:
        warn("git için GitHub girişi ayarlanamadı; kod yüklenirken sorun çıkabilir.")
    ok(f"GitHub hesabı: {login}")
    return login


# --------------------------------------------------------------------------- step 3: repo
@dataclass(frozen=True)
class RepoInfo:
    full_name: str
    is_empty: bool
    permission: str
    default_branch: str


def repo_info(full: str) -> RepoInfo | None:
    """What GitHub says about ``owner/name``; None if it does not exist (or is not visible)."""
    proc = gh(["repo", "view", full, "--json", "nameWithOwner,isEmpty,viewerPermission,defaultBranchRef"],
              check=False)
    out = _output(proc)
    if proc.returncode != 0:
        lowered = out.lower()
        if "could not resolve to a repository" in lowered or "not found" in lowered or "404" in lowered:
            return None
        raise SetupError(f"GitHub'daki {full} reposu okunamadı:\n{_tail(out)}")
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        raise SetupError(f"GitHub'dan beklenmeyen yanıt (gh repo view): {_tail(out, 300)}") from exc
    if not isinstance(data, dict):
        raise SetupError(f"GitHub'dan beklenmeyen yanıt (gh repo view): {_tail(out, 300)}")
    branch_ref = data.get("defaultBranchRef") or {}
    return RepoInfo(
        full_name=str(data.get("nameWithOwner") or full),
        is_empty=bool(data.get("isEmpty")),
        permission=str(data.get("viewerPermission") or ""),
        default_branch=str(branch_ref.get("name") or "") if isinstance(branch_ref, dict) else "",
    )


def parse_github_repo(url: str) -> str | None:
    """owner/name from a github.com remote URL (https or ssh), else None."""
    m = re.search(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else None


def safe_url(url: str) -> str:
    """The URL without any user name or token in it (safe to print)."""
    return re.sub(r"://[^@/\s]+@", "://", url)


def origin_url() -> str | None:
    # `git config` returns the URL as written (`git remote get-url` would apply insteadOf).
    proc = git(["config", "--get", "remote.origin.url"], check=False)
    value = (proc.stdout or "").strip()
    return value if proc.returncode == 0 and value else None


def set_origin(full: str) -> None:
    url = f"https://github.com/{full}.git"
    current = origin_url()
    if current is None:
        git(["remote", "add", "origin", url])
    elif current != url:
        git(["remote", "set-url", "origin", url])


def remove_origin() -> None:
    if origin_url() is not None:
        git(["remote", "remove", "origin"], check=False)


def git_dir() -> Path:
    path = Path(git(["rev-parse", "--git-dir"]).stdout.strip())
    return path if path.is_absolute() else ROOT / path


def _launchers_present() -> list[str]:
    return [name for name in EXECUTABLE_FILES if (ROOT / name).is_file()]


def _make_launchers_executable_on_disk() -> None:
    """Give the shell launchers their exec bit on macOS/Linux (an unzip tool may have dropped it).

    With core.fileMode=true, git would otherwise see the 644 file as a mode change.
    """
    if os.name == "nt":
        return
    for name in _launchers_present():
        path = ROOT / name
        try:
            path.chmod(path.stat().st_mode | 0o111)
        except OSError:
            pass


def _mark_launchers_executable_in_index() -> None:
    """Track the shell launchers as executable (100755) whatever the OS and core.fileMode.

    git on Windows (core.fileMode=false) stores new files as 100644, and then a Mac or Linux
    clone of the repo cannot run kurulum.sh / KURULUM.command directly.
    """
    for name in _launchers_present():
        git(["update-index", "--chmod=+x", "--", name], check=False)


def commit_all(message: str) -> bool:
    """Commit every change (ignored files stay out). Returns True if a commit was made."""
    _make_launchers_executable_on_disk()
    git(["add", "-A"])
    _mark_launchers_executable_in_index()
    has_head = git(["rev-parse", "--verify", "-q", "HEAD"], check=False).returncode == 0
    if has_head and git(["diff", "--cached", "--quiet"], check=False).returncode == 0:
        return False
    git(["-c", "commit.gpgsign=false", "commit", "-q", "--no-verify", "-m", message])
    return True


def _finish_interrupted_git_operations() -> None:
    gdir = git_dir()
    if (gdir / "rebase-merge").exists() or (gdir / "rebase-apply").exists():
        git(["rebase", "--abort"], check=False)
    if (gdir / "MERGE_HEAD").exists():
        git(["merge", "--abort"], check=False)


def _ensure_local_excludes() -> None:
    """Keep the wizard's own local files out of git even if .gitignore was edited."""
    exclude = git_dir() / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    lines = current.splitlines()
    extra = [entry for entry in (".venv/", "output/", ".cache/", "client_secret*.json") if entry not in lines]
    if extra:
        prefix = "" if not current or current.endswith("\n") else "\n"
        exclude.write_text(current + prefix + "\n".join(extra) + "\n", encoding="utf-8")


def ensure_git_repo(login: str) -> None:
    if not (ROOT / ".git").exists():
        git(["init", "-q"])
        git(["symbolic-ref", "HEAD", f"refs/heads/{BRANCH}"])
    _finish_interrupted_git_operations()
    _ensure_local_excludes()
    if not git(["config", "user.email"], check=False).stdout.strip():
        uid = gh(["api", "user", "--jq", ".id"], check=False).stdout.strip()
        email = f"{uid}+{login}@users.noreply.github.com" if uid.isdigit() else f"{login}@users.noreply.github.com"
        git(["config", "user.email", email])
    if not git(["config", "user.name"], check=False).stdout.strip():
        git(["config", "user.name", login])
    commit_all("ytauto kurulumu")
    if git(["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip() != BRANCH:
        git(["branch", "-M", BRANCH])


def fetch_main() -> bool:
    """Fetch origin's main branch. False if the remote has no main branch (e.g. empty repo)."""
    probe = git(["ls-remote", "--exit-code", "origin", f"refs/heads/{BRANCH}"], check=False)
    if probe.returncode == 2:  # git: "no matching refs"
        git(["update-ref", "-d", REMOTE_REF], check=False)
        return False
    if probe.returncode != 0:
        raise SetupError(f"GitHub'a bağlanılamadı (git ls-remote):\n{_tail(_output(probe))}")
    git(["fetch", "-q", "origin", f"+refs/heads/{BRANCH}:{REMOTE_REF}"])
    return True


def is_ancestor(older: str, newer: str) -> bool:
    return git(["merge-base", "--is-ancestor", older, newer], check=False).returncode == 0


def shares_history() -> bool:
    return git(["merge-base", "HEAD", REMOTE_REF], check=False).returncode == 0


def integrate_remote() -> None:
    """Put the local commits on top of what is on GitHub (e.g. the bot's history.json commits).

    This is ``git pull --rebase`` done in explicit steps, so every outcome can be explained.
    """
    if is_ancestor(REMOTE_REF, "HEAD"):
        return  # GitHub has nothing we do not have
    if is_ancestor("HEAD", REMOTE_REF):
        git(["merge", "-q", "--ff-only", REMOTE_REF])
        return
    if not shares_history():
        raise SetupError("GitHub'daki repo bu klasörle ilgisiz bir geçmişe sahip. Sihirbazı tekrar "
                         "çalıştırıp farklı bir repo adı seçin.")
    info("GitHub'da yeni kayıtlar var (ör. botun video geçmişi); değişiklikleriniz onların üzerine ekleniyor.")
    proc = git(["-c", "commit.gpgsign=false", "rebase", "-q", REMOTE_REF], check=False)
    if proc.returncode != 0:
        conflicted = _git_lines(["diff", "--name-only", "--diff-filter=U"])
        git(["rebase", "--abort"], check=False)
        keep_remote_version(conflicted, _tail(_output(proc), 600))


def _git_lines(args: Sequence[str]) -> list[str]:
    proc = git(args, check=False)
    return [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()] if proc.returncode == 0 else []


def _backup_branch_name() -> str:
    base = f"yedek-{time.strftime('%Y%m%d-%H%M%S')}"
    name, number = base, 1
    while git(["rev-parse", "--verify", "-q", f"refs/heads/{name}"], check=False).returncode == 0:
        number += 1
        name = f"{base}-{number}"
    return name


def keep_remote_version(conflicted: Sequence[str], detail: str) -> None:
    """After a conflict with GitHub: set the local commits aside and use GitHub's files.

    Without this the wizard could never get past the conflict (every later run would hit
    it again). Only done after the user agrees; the local state stays in a backup branch.
    """
    changed = _git_lines(["diff", "--name-only", f"{REMOTE_REF}...HEAD"])
    blank()
    warn("GitHub'daki dosyalar bu bilgisayardakilerle çakışıyor: aynı dosya hem GitHub'da hem bu")
    warn("bilgisayarda değiştirilmiş" + (f" ({', '.join(conflicted)})." if conflicted else "."))
    info("Sihirbazın devam edebilmesi için GitHub'daki hâlin kullanılması gerekiyor. Bu bilgisayardaki")
    info("değişiklikler silinmez, bu bilgisayarda bir yedek dala (branch) alınır.")
    if changed:
        shown = ", ".join(changed[:10]) + (" ..." if len(changed) > 10 else "")
        info(f"Yedeğe alınacak değişiklikler: {shown}")
    if not ask_yes("GitHub'daki hâl kullanılsın mı?", default=False):
        raise SetupError(
            "GitHub'daki dosyalar bu bilgisayardakilerle çakışıyor; çakışma çözülmeden sihirbaz devam "
            "edemez. Sihirbazı tekrar çalıştırıp 'GitHub'daki hâl kullanılsın mı?' sorusuna 'e' deyin "
            "(bu bilgisayardaki değişiklikler yedek dala alınır) veya bu ekranın görüntüsünü Claude'a "
            f"gönderin.\n{detail}"
        )
    commit_all("ytauto kurulumu: yedek")  # anything changed since the last commit goes in the backup too
    backup = _backup_branch_name()
    git(["branch", backup, "HEAD"])
    git(["reset", "-q", "--hard", REMOTE_REF])
    ok(f"GitHub'daki hâl kullanılıyor. Bu bilgisayardaki önceki hâl '{backup}' adlı yedek dalda.")
    if changed:
        info("İstediğiniz değişikliği şimdi GitHub'da, dosyayı orada düzenleyerek yapın.")


# git messages that retrying a push cannot fix (credentials missing or the wrong account).
_GIT_AUTH_ERRORS = ("authentication failed", "could not read username", "terminal prompts disabled",
                    "permission to", "returned error: 403")


def sync_and_push(repo: str) -> None:
    """Bring in GitHub's newer commits, then push ours. Never force-pushes."""
    last = ""
    for attempt in range(1, 5):
        if fetch_main():
            integrate_remote()
        proc = git(["push", "-u", "origin", BRANCH], check=False)
        if proc.returncode == 0:
            ok(f"Kod GitHub'da güncel: https://github.com/{repo}")
            return
        last = _output(proc)
        lowered = last.lower()
        if "workflow" in lowered and "scope" in lowered:
            raise SetupError("GitHub, otomasyon dosyasını yüklemek için 'workflow' izni istiyor. "
                             "Şunu çalıştırıp sihirbazı tekrar başlatın: gh auth refresh -s workflow")
        if any(text in lowered for text in _GIT_AUTH_ERRORS):
            raise SetupError("git, GitHub'a giriş yapamadı. Sihirbazı tekrar çalıştırın (GitHub girişi "
                             f"yeniden ayarlanır).\n{_tail(last, 600)}")
        if attempt < 4:
            time.sleep(3 * attempt)  # the bot may have pushed in between: fetch and try again
    raise SetupError(f"Kod GitHub'a yüklenemedi:\n{_tail(last)}")


def _remote_history_json() -> str | None:
    """The remote's history file if it is a ytauto history (keeps the channel's past topics)."""
    proc = git(["show", f"{REMOTE_REF}:{history_file()}"], check=False)
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    entries = data.get("entries") if isinstance(data, dict) else data
    return proc.stdout if isinstance(entries, list) else None


def remote_is_ytauto() -> bool:
    """Whether GitHub's main branch (fetched to REMOTE_REF) is itself a ytauto project."""
    return all(git(["cat-file", "-e", f"{REMOTE_REF}:{path}"], check=False).returncode == 0
               for path in YTAUTO_MARKERS)


def _blob_id(rev: str, path: str) -> str | None:
    proc = git(["rev-parse", "--verify", "-q", f"{rev}:{path}"], check=False)
    value = (proc.stdout or "").strip()
    return value if proc.returncode == 0 and value else None


def _blob_text(blob: str) -> str:
    return git(["cat-file", "blob", blob]).stdout


def _original_config_blob() -> str | None:
    """config.yaml as the version installed on GitHub shipped it (the merge base of an update).

    That is its pristine copy CONFIG_TEMPLATE_FILE. Versions before that copy existed: the
    config.yaml of the remote's root commit(s), else of the oldest commit that added it (when
    the repo had unrelated history before), which is right for the first update only.
    """
    template = _blob_id(REMOTE_REF, CONFIG_TEMPLATE_FILE)
    if template is not None:
        return template
    for root in _git_lines(["rev-list", "--max-parents=0", REMOTE_REF]):
        blob = _blob_id(root, CONFIG_FILE)
        if blob is not None:
            return blob
    added = _git_lines(["log", "--format=%H", "--diff-filter=A", REMOTE_REF, "--", CONFIG_FILE])
    return _blob_id(added[-1], CONFIG_FILE) if added else None


def _flat_yaml(text: str) -> dict[tuple[str, ...], Any] | None:
    """{key path: value} of a YAML mapping (lists are values), or None if it is not one."""
    try:
        import yaml
    except ImportError:
        return None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    flat: dict[tuple[str, ...], Any] = {}

    def walk(node: dict[Any, Any], prefix: tuple[str, ...]) -> None:
        for key, value in node.items():
            if isinstance(value, dict) and value:
                walk(value, (*prefix, str(key)))
            else:
                flat[(*prefix, str(key))] = value

    walk(data, ())
    return flat


_MISSING = object()


def _keeps_changes(original: str, github: str, candidate: str) -> bool:
    """Whether ``candidate`` is valid YAML with every value the user changed on GitHub."""
    base, theirs, new = _flat_yaml(original), _flat_yaml(github), _flat_yaml(candidate)
    if base is None or theirs is None or new is None:
        return False
    changed = {k for k in base.keys() | theirs.keys() if base.get(k, _MISSING) != theirs.get(k, _MISSING)}
    return all(new.get(k, _MISSING) == theirs.get(k, _MISSING) for k in changed)


def _merge_text(github: str, original: str, new: str) -> str | None:
    """A clean three-way merge (git merge-file) of the user's and the new changes, else None."""
    with tempfile.TemporaryDirectory(prefix="ytauto-config-") as tmp:
        paths = []
        for name, text in (("github.yaml", github), ("original.yaml", original), ("new.yaml", new)):
            path = Path(tmp) / name
            path.write_bytes(text.encode("utf-8"))
            paths.append(str(path))
        proc = git(["merge-file", "-p", "-q", *paths], check=False)
    return proc.stdout if proc.returncode == 0 else None


def updated_config_text(original: str, github: str, new: str) -> str | None:
    """The new config.yaml with the user's changes from GitHub's copy carried over, or None.

    A three-way merge (original -> GitHub's copy, original -> new version). The niche, the
    value the wizard itself edits, often sits right below a comment that a new version
    rewrote, which stops a line-based merge; so the merge is tried again with the user's
    niche already written into the original and the new file. A candidate is only used if
    every value the user changed on GitHub is in it.
    """
    candidates = [_merge_text(github, original, new)]
    key = ("channel", "niche")
    niche = (_flat_yaml(github) or {}).get(key)
    if isinstance(niche, str) and niche != (_flat_yaml(original) or {}).get(key):
        new_with_niche = _replace_niche(new, niche) or new
        candidates.append(_merge_text(github, _replace_niche(original, niche) or original, new_with_niche))
        candidates.append(new_with_niche)  # enough when the niche is all the user changed
    candidates.append(new)  # enough when only comments or spacing were changed on GitHub
    return next((text for text in candidates if text is not None and _keeps_changes(original, github, text)), None)


def _choose_config_for_update() -> None:
    """Pick config.yaml for an update of an earlier installation (after ``reset --soft``).

    Untouched on GitHub (same as the installed version shipped it): the new version's file. Changed
    there (the user or the niche step edited it): GitHub's copy, with the new version's other
    changes merged in when that is possible without losing anything. On any doubt: GitHub's.
    """
    try:
        github_blob = _blob_id(REMOTE_REF, CONFIG_FILE)
        if github_blob is None:
            return  # GitHub has no config.yaml: the new one is used
        original_blob = _original_config_blob()
        if original_blob == github_blob:
            info("config.yaml GitHub'da hiç değiştirilmemiş; yeni sürümdeki kullanılıyor.")
            return
        if original_blob is None:
            raise SetupError("no original config.yaml on GitHub")
        github = _blob_text(github_blob)
        new = config_path().read_bytes().decode("utf-8").replace("\r\n", "\n")
        updated = updated_config_text(_blob_text(original_blob), github, new)
        if updated is not None:
            config_path().write_bytes(updated.encode("utf-8"))
            ok("config.yaml: yeni sürüm kullanılıyor; GitHub'da yaptığınız değişiklikler (ör. kanal konusu) korundu.")
            return
        git(["checkout", REMOTE_REF, "--", CONFIG_FILE])
        warn("config.yaml GitHub'da değiştirilmiş; ayarlarınız kaybolmasın diye GitHub'daki hâli olduğu gibi")
        warn("korundu (yeni sürümdeki config.yaml kullanılmadı).")
    except Exception:  # never lose the user's settings because of a comparison problem
        git(["checkout", REMOTE_REF, "--", CONFIG_FILE], check=False)
        warn("config.yaml karşılaştırılamadı; GitHub'daki hâli olduğu gibi korundu.")


def adopt_remote_history(*, update: bool = False) -> bool:
    """Make the local project the new content of the (unrelated) remote branch.

    The new commit is placed on top of the remote history, so the push is a normal
    fast-forward (no force push): the old files stay recoverable in the repository's
    history, and the channel's video history file (if it has one) is kept. With ``update``
    (the remote is an earlier ytauto installation) config.yaml is chosen by
    _choose_config_for_update. Returns False when nothing differs from GitHub (no commit).
    """
    git(["reset", "-q", "--soft", REMOTE_REF])
    if update:
        _choose_config_for_update()  # first: config.yaml says where the history file is
    if _remote_history_json() is not None:
        git(["checkout", REMOTE_REF, "--", history_file()])
    if update:
        return commit_all("ytauto güncellendi (yeni sürüm; video geçmişi ve ayarlar korundu)")
    return commit_all("ytauto kurulumu (repo içeriği bu projeyle değiştirildi)")


def detach_origin(url: str) -> None:
    warn(f"Bu klasörün 'origin' bağlantısı ({safe_url(url)}) sizin yönetebildiğiniz bir GitHub")
    warn("reposu değil; kendi hesabınızda bir repo kullanılacak.")
    remotes = git(["remote"]).stdout.split()
    if "upstream" not in remotes:
        git(["remote", "rename", "origin", "upstream"])
        info("Eski bağlantı 'upstream' adıyla saklandı.")
    else:
        git(["remote", "remove", "origin"])


def connect_existing(repo: RepoInfo) -> bool:
    """Push to an existing repo that 'origin' already points to. False = choose another name.

    A non-empty repo whose history is unrelated to this folder is only used after the user
    types its name, because its current files are replaced by this project.
    """
    name = repo.full_name.split("/", 1)[1]
    if repo.is_empty:
        info("Repo boş; kod yükleniyor...")
        sync_and_push(repo.full_name)
        return True
    has_main = fetch_main()
    if not has_main or (repo.default_branch and repo.default_branch != BRANCH):
        fail(f"{repo.full_name} reposunun ana dalı '{BRANCH}' değil ({repo.default_branch or '-'}).")
        info("Bu repoya dokunulmadı. Lütfen farklı bir repo adı seçin.")
        remove_origin()
        return False
    if shares_history():
        sync_and_push(repo.full_name)
        return True
    if remote_is_ytauto():
        return update_earlier_setup(repo)
    blank()
    warn(f"DİKKAT: GitHub'daki '{repo.full_name}' reposu dolu ve bu projeyle ilgisi yok.")
    warn("Bu repoyu kullanırsanız içindeki TÜM dosyalar bu projenin dosyalarıyla DEĞİŞTİRİLİR")
    warn("(eski hâli yalnızca repo geçmişinde kalır). Emin değilseniz yeni bir ad seçin.")
    answer = ask(f"Yine de bu repoyu kullanmak için adını aynen yazın ({name}); "
                 "yeni bir ad seçmek için yalnızca Enter")
    if answer != name:
        info("Bu repoya dokunulmadı.")
        remove_origin()
        return False
    adopt_remote_history()
    sync_and_push(repo.full_name)
    return True


def update_earlier_setup(repo: RepoInfo) -> bool:
    """Bring a repo that an earlier run of this wizard set up to this folder's version.

    The repo's history is kept (a new commit on top, no force push), and with it the
    channel's video history and the user's settings in config.yaml. False = left untouched.
    """
    blank()
    info(f"'{repo.full_name}' reposu daha önce bu sihirbazla kurulmuş.")
    info("Repo bu klasördeki (yeni) sürüme güncellenecek. Kanalın video geçmişi ve ayarlarınız")
    info("(config.yaml, ör. kanal konusu) korunur; GitHub'a kaydettiğiniz anahtarlar olduğu gibi kalır.")
    info("Eski sürüm repo geçmişinde durmaya devam eder.")
    if not ask_yes("Güncellensin mi?", True):
        info("Bu repoya dokunulmadı.")
        remove_origin()
        return False
    if not adopt_remote_history(update=True):
        ok("GitHub'daki repo zaten bu sürümde.")
    sync_and_push(repo.full_name)
    return True


def create_repo(login: str, name: str) -> str:
    full = f"{login}/{name}"
    blank()
    info("Repo herkese açık (public) mı, gizli (private) mi olsun?")
    info("- Public: GitHub Actions dakikaları ücretsiz ve sınırsız. Anahtarlarınız yine de gizli")
    info("  kalır; ama kod, kanal konusu ve video başlıkları listesi herkese görünür.")
    info("- Private: ayda yaklaşık 2.000 ücretsiz dakika; günde 4 video bu sınıra yaklaşır.")
    public = ask_yes("Public olsun mu? (önerilen)", default=True)
    proc = gh(["repo", "create", name, "--public" if public else "--private",
               "--description", REPO_DESCRIPTION,
               "--source", str(ROOT), "--remote", "origin", "--push"], check=False)
    if proc.returncode != 0:
        out = _output(proc)
        if repo_info(full) is None:
            raise SetupError(f"Repo oluşturulamadı:\n{_tail(out)}")
        # The repo was created but adding the remote or the push failed: finish it here.
        set_origin(full)
        sync_and_push(full)
    ok(f"Repo oluşturuldu ve kod yüklendi: https://github.com/{full}")
    return full


def _looks_like_ytauto(description: str) -> bool:
    return description.strip() == REPO_DESCRIPTION or "ytauto" in description.lower()


def earlier_setups(login: str) -> list[str]:
    """Names of the user's repos that this wizard created before, most recently pushed first.

    Recognised by the description the wizard gives a new repo. Forks and archived repos are
    left out; any problem just means no suggestion.
    """
    proc = gh(["repo", "list", login, "--json", "name,description,isFork,isArchived,pushedAt",
               "--limit", "200"], check=False)
    if proc.returncode != 0:
        return []
    try:
        items = json.loads(proc.stdout or "[]")
    except ValueError:
        return []
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    found: list[tuple[datetime, str]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("isFork") or item.get("isArchived"):
            continue
        name, description = item.get("name"), item.get("description")
        if isinstance(name, str) and name and isinstance(description, str) and _looks_like_ytauto(description):
            pushed = _parse_time(item.get("pushedAt")) if item.get("pushedAt") else None
            found.append((pushed or oldest, name))
    found.sort(key=lambda entry: entry[0], reverse=True)
    return [name for _, name in found]


def setup_repo(login: str) -> str:
    step_title(3, "GitHub deposu (repo)")
    ensure_git_repo(login)
    url = origin_url()
    declined: set[str] = set()  # repos the user did not want to use (not suggested again)
    if url is not None:
        full = parse_github_repo(url)
        existing = repo_info(full) if full else None
        if existing is not None and existing.permission == "ADMIN":
            set_origin(existing.full_name)  # https (gh's login) even if it was an ssh URL
            ok(f"Bu klasör GitHub'daki repoya bağlı: {existing.full_name}")
            if connect_existing(existing):
                return existing.full_name
            declined.add(existing.full_name.split("/", 1)[1])
        else:
            detach_origin(url)

    earlier = [name for name in earlier_setups(login) if name not in declined]
    if len(earlier) == 1:
        info(f"Daha önce kurduğunuz repo bulundu: {login}/{earlier[0]}")
        info("Onu güncellemek için yalnızca Enter'a basın; yeni bir repo için başka bir ad yazın.")
    elif earlier:
        info("Daha önce kurduğunuz repolar bulundu (en son kullanılan en üstte):")
        for item in earlier:
            info(f"  - {login}/{item}")
        info(f"En son kullanılanı ({earlier[0]}) güncellemek için yalnızca Enter'a basın; başka biri için")
        info("adını, yeni bir repo için yeni bir ad yazın.")
    while True:
        default = next((item for item in earlier if item not in declined), DEFAULT_REPO_NAME)
        name = ask("Repo adı", default)
        if name.lower().endswith(".git"):
            name = name[:-4]
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", name) or name in (".", ".."):
            fail("Repo adı yalnızca İngilizce harf, rakam, '-', '_' ve '.' içerebilir (boşluk olmaz).")
            continue
        full = f"{login}/{name}"
        existing = repo_info(full)
        if existing is None:
            return create_repo(login, name)
        if existing.permission != "ADMIN":
            fail(f"{full} reposunda yönetici yetkiniz yok. Başka bir ad seçin.")
            continue
        info(f"GitHub'da {existing.full_name} adında bir repo zaten var.")
        set_origin(existing.full_name)
        if connect_existing(existing):
            return existing.full_name
        declined.add(name)


# --------------------------------------------------------------------------- secrets
def existing_secrets(repo: str) -> set[str]:
    proc = gh(["secret", "list", "--repo", repo, "--app", "actions", "--json", "name"], check=False)
    if proc.returncode != 0:
        warn("Kayıtlı anahtarların listesi alınamadı; hepsi yeniden sorulacak.")
        return set()
    try:
        items = json.loads(proc.stdout or "[]")
        return {str(item["name"]) for item in items}
    except (ValueError, KeyError, TypeError):
        warn("Kayıtlı anahtarların listesi okunamadı; hepsi yeniden sorulacak.")
        return set()


def set_secret(repo: str, name: str, value: str, have: set[str]) -> None:
    """Store an Actions secret. The value goes through stdin, never the command line."""
    if not value:
        raise SetupError(f"{name} için boş değer kaydedilemez.")
    remember_secret(value)
    gh(["secret", "set", name, "--repo", repo, "--app", "actions"], input_text=value)
    have.add(name)
    ok(f"{name} GitHub'a şifreli kaydedildi")


def keep_existing(name: str, have: set[str], question: str = "Değiştirmek ister misiniz?") -> bool:
    """True when the secret is already set and the user does not want to replace it."""
    if name not in have:
        return False
    info(f"{name} zaten kayıtlı.")
    if ask_yes(question, default=False):
        return False
    ok(f"{name} olduğu gibi bırakıldı")
    return True


# --------------------------------------------------------------------------- key checks
KeyStatus = Literal["ok", "invalid", "unreachable", "no_quota", "location"]


@dataclass(frozen=True)
class KeyCheck:
    """Result of an online key check. Messages never contain the key or the request URL.

    ``ok`` may carry a note in ``message``. ``unreachable``: the key could not be checked.
    ``no_quota`` / ``location``: the key is valid but Google does not serve it for free / here.
    """

    status: KeyStatus
    message: str = ""


def _request_failure(service: str, exc: Exception) -> KeyCheck:
    # Never use str(exc): requests puts the full URL (with ?key=...) into its messages.
    import requests

    if isinstance(exc, requests.exceptions.SSLError):
        reason = "güvenli bağlantı kurulamadı (antivirüs veya kurumsal ağ engelliyor olabilir)"
    elif isinstance(exc, requests.exceptions.Timeout):
        reason = "zamanında yanıt vermedi"
    elif isinstance(exc, requests.exceptions.ConnectionError):
        reason = "bağlantı kurulamadı (internet bağlantınızı kontrol edin)"
    else:
        reason = f"istek başarısız oldu ({type(exc).__name__})"
    return KeyCheck("unreachable", f"{service}: {reason}.")


# What to ask when a key could not be accepted as it is: (question, default answer).
_SAVE_ANYWAY: dict[str, tuple[str, bool]] = {
    "unreachable": ("Anahtar doğrulanamadı. Yine de kaydedilsin mi?", False),
    "no_quota": ("Anahtar yine de kaydedilsin mi? (ücretsiz kullanım açılmazsa videolar yazılamaz)", False),
    "location": ("Anahtar yine de kaydedilsin mi?", True),
}


def _ask_and_store_key(repo: str, have: set[str], *, secret: str, service: str, prompt: str,
                       kind: SecretKind, validate: Callable[[str], KeyCheck], required: bool = False,
                       usual_prefixes: tuple[str, ...] = ()) -> bool:
    """Ask for a key until it validates (or, unless required, the user leaves it empty).

    True if a key was stored.
    """
    while True:
        key = ask_secret(prompt, kind)
        if not key:
            if not required:
                return False
            info(f"Bu anahtar zorunlu. {service} sayfasında anahtarı kopyalayın, sonra burada yapıştırıp "
                 "Enter'a basın (ya da kopyaladıktan sonra yalnızca Enter'a basın).")
            continue
        if _belongs_to_another_kind(key, kind):
            fail(f"Bu, başka bir hizmetin anahtarı (ör. Gemini anahtarı); burada {service} anahtarı gerekiyor.")
            info("Anahtar gönderilmedi. Doğru anahtarı kopyalayıp tekrar deneyin.")
            continue
        if usual_prefixes and not key.startswith(usual_prefixes):
            shown = " veya ".join(f"'{p}'" for p in usual_prefixes)
            warn(f"{service} anahtarları genellikle {shown} ile başlar; yine de deneniyor.")
        info("Anahtar test ediliyor...")
        result = validate(key)
        if result.status == "ok":
            ok(f"{service} anahtarı çalışıyor")
            if result.message:
                info(result.message)
            set_secret(repo, secret, key, have)
            return True
        fail(result.message)
        offer = _SAVE_ANYWAY.get(result.status)
        if offer is not None and ask_yes(*offer):
            set_secret(repo, secret, key, have)
            return True


# --------------------------------------------------------------------------- step 4: Gemini
@dataclass(frozen=True)
class GoogleError:
    """The parts of a Google API error body ({"error": {...}}) the key check looks at."""

    status: str = ""
    message: str = ""
    reasons: frozenset[str] = frozenset()
    quota_values: tuple[str, ...] = ()

    def text(self, key: str) -> str:
        """Google's message, safe to print: one short line, the key masked (it never holds it)."""
        line = " ".join(self.message.replace(key, "***").split())
        return line[:300] + ("..." if len(line) > 300 else "")


def _google_error(resp: Any) -> GoogleError:
    try:
        data = resp.json()
    except ValueError:
        return GoogleError()
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return GoogleError()
    reasons: set[str] = set()
    quota_values: list[str] = []
    for detail in error.get("details") or []:
        if not isinstance(detail, dict):
            continue
        if isinstance(detail.get("reason"), str):
            reasons.add(detail["reason"])
        for violation in detail.get("violations") or []:
            if isinstance(violation, dict) and violation.get("quotaValue") is not None:
                quota_values.append(str(violation["quotaValue"]))
    return GoogleError(str(error.get("status") or ""), str(error.get("message") or ""),
                       frozenset(reasons), tuple(quota_values))


# "limit: 0" (not "limit: 0.5" or "limit: 05") marks a model without any free quota for this
# project or region; the same test Google's gemini-cli uses.
_ZERO_LIMIT = re.compile(r"limit:\s*0(?!\d|\.\d)")

GEMINI_INVALID = ("Gemini anahtarı geçersiz. AI Studio'daki anahtarın TAMAMINI yeniden kopyalayıp "
                  "yapıştırın (baştan veya sondan bir parça eksik kalmış olabilir). Olmazsa orada yeni "
                  "bir anahtar oluşturun.")
GEMINI_NO_QUOTA = ("Anahtar doğru, ama Google bu hesaba ücretsiz kullanım hakkı vermiyor (Google'ın yanıtı: "
                   "'limit: 0'). Bu genelde hesabın veya bulunduğunuz ülkenin ücretsiz kullanıma uygun "
                   "olmamasından kaynaklanır. Yapabilecekleriniz: AI Studio'da anahtar oluştururken YENİ bir "
                   "proje seçip yeni bir anahtar alın; olmazsa başka bir Google hesabıyla deneyin. "
                   "Faturalandırma (billing) EKLEMEYİN: o zaman kullanım ücretli olur.")
GEMINI_LOCATION = ("Google, Gemini API'yi şu an bağlandığınız yerden kullandırmıyor ('User location is not "
                   "supported'). VPN veya proxy açıksa kapatıp tekrar deneyin. Videolar GitHub'ın "
                   "sunucularında yazıldığı için anahtar orada çalışabilir.")


def _gemini_trouble(error: GoogleError) -> KeyCheck | None:
    """no_quota / location for errors that do not depend on the request, else None."""
    lowered = error.message.lower()
    if (_ZERO_LIMIT.search(lowered) or "0" in error.quota_values
            or "free tier is not available" in lowered):
        return KeyCheck("no_quota", GEMINI_NO_QUOTA)
    if "location is not supported" in lowered:
        return KeyCheck("location", GEMINI_LOCATION)
    return None


def _gemini_headers(key: str) -> dict[str, str]:
    # The key goes in a header: a URL could end up in an error message or a log.
    return {"x-goog-api-key": key}


def _gemini_probe(key: str) -> KeyCheck | None:
    """One tiny generateContent call; a KeyCheck only for a problem it proves, else None.

    The model list shows that the key is valid, but not whether the account gets any free
    quota (then the answer is HTTP 429 with "limit: 0") or whether Google serves the API
    where the user is ("User location is not supported").
    """
    import requests

    body: dict[str, Any] = {"contents": [{"role": "user", "parts": [{"text": "Reply with one word: OK"}]}],
                            "generationConfig": {"maxOutputTokens": 16}}
    try:
        resp = requests.post(f"{URL_GEMINI_API}/models/{GEMINI_PROBE_MODEL}:generateContent",
                             headers=_gemini_headers(key), json=body, timeout=(10, 60))
    except Exception:  # never shown: a network problem here says nothing about the key
        return None
    if resp.status_code == 200:
        return None
    error = _google_error(resp)
    trouble = _gemini_trouble(error)
    if trouble is not None:
        return trouble
    if resp.status_code in (401, 403) or "API_KEY_INVALID" in error.reasons:
        return KeyCheck("invalid", GEMINI_INVALID)
    return None  # busy (429), server trouble (5xx), a renamed test model (404): the key is fine


def validate_gemini_key(key: str) -> KeyCheck:
    """Check a Gemini API key: list the models, then make one tiny request (no key in any URL)."""
    import requests

    try:
        resp = requests.get(f"{URL_GEMINI_API}/models", params={"pageSize": 1000},
                            headers=_gemini_headers(key), timeout=(10, 30))
    except Exception as exc:  # never show the exception text next to a key
        return _request_failure("Gemini", exc)
    if resp.status_code == 200:
        try:
            data = resp.json()
        except ValueError:
            data = None
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            return KeyCheck("unreachable", "Google'dan beklenmeyen bir yanıt geldi.")
        problem = _gemini_probe(key)
        if problem is not None:
            return problem
        names = {str(m.get("name", "")).removeprefix("models/") for m in models if isinstance(m, dict)}
        if GEMINI_PREFERRED_MODEL in names:
            return KeyCheck("ok")
        return KeyCheck("ok", f"Not: {GEMINI_PREFERRED_MODEL} modeli bu anahtarın model listesinde "
                              "görünmüyor; senaryolar başka bir Gemini modeliyle yazılabilir.")
    if resp.status_code == 429:
        return KeyCheck("ok", "Anahtar çalışıyor; Google şu an yoğun (veya dakikalık sınır doldu). Sorun değil.")
    error = _google_error(resp)
    trouble = _gemini_trouble(error)
    if trouble is not None:
        return trouble
    if resp.status_code in (401, 403) or (resp.status_code == 400 and (
            any(r.startswith("API_KEY_") for r in error.reasons) or "api key" in error.message.lower())):
        return KeyCheck("invalid", GEMINI_INVALID)
    if 400 <= resp.status_code < 500:
        detail = error.text(key)
        return KeyCheck("unreachable", f"Gemini anahtarı doğrulanamadı (HTTP {resp.status_code})"
                                       + (f": {detail}" if detail else "."))
    return KeyCheck("unreachable", f"Google şu an yanıt vermiyor (HTTP {resp.status_code}).")


def gemini_step(repo: str, have: set[str]) -> None:
    step_title(4, "Gemini API anahtarı (ücretsiz): senaryoları yazar")
    if not keep_existing(GEMINI_SECRET, have):
        info("Videoların metnini Google'ın yapay zekâsı Gemini yazar. Anahtar ÜCRETSİZDİR, kredi kartı gerekmez.")
        info("1) Açılan sayfada Google hesabınızla giriş yapın (YouTube kanalınızın hesabı da olabilir).")
        info("2) Kullanım şartlarını onaylamanız istenirse onaylayın.")
        info("3) API anahtarı oluşturan düğmeye basın ('Create API key' / 'API anahtarı oluştur'; yazısı")
        info("   biraz farklı olabilir). Proje sorulursa YENİ bir proje oluşturun (ör. 'ytauto-gemini').")
        warn("   Faturalandırması (billing) açık bir proje SEÇMEYİN (ör. daha önce Google Cloud deneme")
        warn("   sürümü veya ödeme için kullandığınız bir proje): o projede Gemini kullanımı ücretli olur.")
        info("4) Oluşan anahtarı kopyalayın (yanındaki kopyala simgesi) ve buraya yapıştırın.")
        warn("ÖNEMLİ: Faturalandırma hesabı (billing) EKLEMEYİN, 'Upgrade' / 'Set up billing' düğmelerine")
        warn("BASMAYIN. Eklenirse kullanım ücretli olabilir; eklemediğiniz sürece ücret çıkmaz.")
        info("Not: Ücretsiz kullanımda Google, gönderilen istekleri ve yanıtları ürünlerini geliştirmek için")
        info("kullanabilir. Herkese açık video metinleri için bu sorun değildir.")
        open_url(URL_GEMINI_KEYS)
        _ask_and_store_key(repo, have, secret=GEMINI_SECRET, service="Gemini", kind="gemini",
                           prompt="Gemini API anahtarı", validate=validate_gemini_key, required=True,
                           usual_prefixes=("AIza", "AQ."))
    claude_key_step(repo, have)


def claude_listed_in_config() -> bool:
    """Whether config.yaml lists "anthropic" in llm.providers (Claude is used only then).

    Without a readable list, ytauto's default applies: Gemini alone.
    """
    cfg = load_yaml(config_path())
    llm = cfg.get("llm") if isinstance(cfg, dict) else None
    providers = llm.get("providers") if isinstance(llm, dict) else None
    if isinstance(providers, str):
        providers = [providers]
    if not isinstance(providers, list):
        return False
    return any(isinstance(p, str) and p.strip().lower() == "anthropic" for p in providers)


def claude_key_step(repo: str, have: set[str]) -> None:
    """An old (paid) Claude key on GitHub: offer to delete it (the default answer is yes).

    Installations made before Gemini needed this key. Kept, it costs nothing as long as
    config.yaml does not list "anthropic"; it is still safest to delete it.
    """
    if ANTHROPIC_SECRET not in have:
        return
    blank()
    info(f"GitHub'da eski bir {ANTHROPIC_SECRET} (Claude) anahtarı kayıtlı. Claude ÜCRETLİDİR; senaryoları")
    info("artık ücretsiz Gemini yazdığı için bu anahtara gerek yok.")
    if ask_yes("Ücretli Claude anahtarı GitHub'dan silinsin mi?", True):
        proc = gh(["secret", "delete", ANTHROPIC_SECRET, "--repo", repo, "--app", "actions"], check=False)
        if proc.returncode == 0:
            have.discard(ANTHROPIC_SECRET)
            ok(f"{ANTHROPIC_SECRET} GitHub'dan silindi; Claude artık hiç kullanılamaz.")
            return
        fail(f"{ANTHROPIC_SECRET} silinemedi: {_tail(redact(_output(proc)), 300)}")
    claude_key_warning(repo)


def claude_key_warning(repo: str) -> None:
    """The old Claude key stays on GitHub: when it can cost money and how to delete it."""
    page = f"https://github.com/{repo}/settings/secrets/actions"
    if claude_listed_in_config():
        warn(f"{ANTHROPIC_SECRET} GitHub'da duruyor ve config.yaml'da llm.providers listesinde 'anthropic' var:")
        warn("Gemini bir videoyu yazamadığında (ör. günlük ücretsiz kota dolunca) senaryoyu Claude yazar ve")
        warn("bu ÜCRETLİDİR. Tamamen ücretsiz olsun istiyorsanız anahtarı silin (sihirbazı tekrar çalıştırıp")
        warn(f"'e' deyin ya da {page} sayfasında {ANTHROPIC_SECRET} satırındaki çöp kutusu simgesine basın).")
    else:
        info(f"{ANTHROPIC_SECRET} GitHub'da duruyor ama kullanılmıyor (config.yaml'da llm.providers listesinde")
        info("'anthropic' yok). Silmek isterseniz sihirbazı tekrar çalıştırıp 'e' deyin ya da")
        info(f"{page} sayfasında {ANTHROPIC_SECRET} satırındaki çöp kutusu simgesine basın.")


def claude_may_cost_money(have: set[str]) -> bool:
    """Whether the runs can call Claude (paid): its key is on GitHub and config.yaml lists it."""
    return ANTHROPIC_SECRET in have and claude_listed_in_config()


# --------------------------------------------------------------------------- step 5: stock footage
def validate_pixabay_key(key: str) -> KeyCheck:
    """Check a Pixabay key with one small image search (the key travels in the query string)."""
    import requests

    params: dict[str, str | int] = {"key": key, "q": "nature", "per_page": 3, "safesearch": "true"}
    try:
        resp = requests.get(URL_PIXABAY_API, params=params, timeout=(10, 30))
    except Exception as exc:  # the message would contain the URL, and so the key
        return _request_failure("Pixabay", exc)
    if resp.status_code in (400, 401, 403):
        return KeyCheck("invalid", "Pixabay anahtarı geçersiz. api/docs sayfasındaki 'key' değerini "
                                   "(yalnızca anahtarı, boşluksuz) kopyaladığınızdan emin olun.")
    if resp.status_code == 429:
        return KeyCheck("ok")  # valid key, only rate limited (100 requests / 60 s)
    if resp.status_code != 200:
        return KeyCheck("unreachable", f"Pixabay şu an yanıt vermiyor (HTTP {resp.status_code}).")
    try:
        data = resp.json()
    except ValueError:
        data = None
    if not isinstance(data, dict) or "totalHits" not in data:
        return KeyCheck("unreachable", "Pixabay'dan beklenmeyen bir yanıt geldi.")
    return KeyCheck("ok")


def validate_pexels_key(key: str) -> KeyCheck:
    import requests

    params: dict[str, str | int] = {"query": "nature", "per_page": 1}
    try:
        resp = requests.get(URL_PEXELS_SEARCH, params=params, headers={"Authorization": key}, timeout=(10, 30))
    except Exception as exc:  # never show the exception text next to a key
        return _request_failure("Pexels", exc)
    if resp.status_code in (401, 403):
        return KeyCheck("invalid", "Pexels anahtarı geçersiz.")
    if resp.status_code in (200, 429):
        return KeyCheck("ok")
    return KeyCheck("unreachable", f"Pexels şu an yanıt vermiyor (HTTP {resp.status_code}).")


def pixabay_step(repo: str, have: set[str]) -> None:
    if keep_existing(PIXABAY_SECRET, have):
        return
    info("Videolardaki görüntüler Pixabay'den (ücretsiz, telifsiz) gelir. Anahtar olmadan")
    info("videolarda yalnızca renkli arka planlar olur; bu yüzden ŞİDDETLE önerilir.")
    info("1) Açılan sayfada ücretsiz hesap açın ve e-postanıza gelen onay bağlantısına tıklayın.")
    info("   Pixabay hesabınız zaten varsa yalnızca giriş yapın.")
    open_url(URL_PIXABAY_REGISTER)
    wait_enter("Giriş yapmış olunca Enter")
    info("2) Şimdi açılan API sayfasında aşağı inin: 'Parameters' tablosunda 'key (required)'")
    info("   satırında size özel anahtarınız yazar (rakam, tire ve harflerden oluşan uzun bir değer).")
    info("   Yalnızca o değeri kopyalayın. Görmüyorsanız sayfanın üstünden giriş yapıp sayfayı yenileyin.")
    open_url(URL_PIXABAY_API_DOCS)
    while True:
        if _ask_and_store_key(repo, have, secret=PIXABAY_SECRET, service="Pixabay", kind="pixabay",
                              prompt="Pixabay API anahtarı (atlamak için boş bırakıp Enter)",
                              validate=validate_pixabay_key):
            return
        warn("Pixabay olmadan videolarda stok görüntü yerine renkli arka plan kullanılır.")
        if ask_yes("Pixabay adımını atlamak istediğinize emin misiniz?", default=False):
            warn("Pixabay atlandı. Sonra eklemek için sihirbazı tekrar çalıştırın.")
            return


def pexels_step(repo: str, have: set[str]) -> None:
    blank()
    info("Pexels (isteğe bağlı, ek görüntü kaynağı): Pexels yeni API anahtarı vermeyi şimdilik")
    info("durdurdu. Yalnızca DAHA ÖNCE aldığınız bir Pexels anahtarınız varsa ekleyin; yoksa geçin.")
    if keep_existing(PEXELS_SECRET, have):
        return
    if PEXELS_SECRET not in have and not ask_yes("Elinizde eski bir Pexels API anahtarı var mı?", default=False):
        info("Pexels atlandı (sorun değil; Pixabay yeterli).")
        return
    if not _ask_and_store_key(repo, have, secret=PEXELS_SECRET, service="Pexels", kind="pexels",
                              prompt="Pexels API anahtarı (vazgeçmek için boş bırakıp Enter)",
                              validate=validate_pexels_key):
        info("Pexels atlandı.")


def stock_footage_step(repo: str, have: set[str]) -> None:
    step_title(5, "Stok görüntüler: Pixabay (ücretsiz)")
    pixabay_step(repo, have)
    pexels_step(repo, have)


# --------------------------------------------------------------------------- step 6: YouTube
_TOKEN_HELPER: ModuleType | None = None


def load_token_helper() -> ModuleType:
    """scripts/get_refresh_token.py (shared SCOPES and client-secret checks)."""
    global _TOKEN_HELPER
    if _TOKEN_HELPER is None:
        spec = importlib.util.spec_from_file_location("ytauto_get_refresh_token", SCRIPTS / "get_refresh_token.py")
        if spec is None or spec.loader is None:
            raise SetupError(f"{SCRIPTS / 'get_refresh_token.py'} yüklenemedi.")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _TOKEN_HELPER = module
    return _TOKEN_HELPER


def download_dirs() -> list[Path]:
    """Folders where a browser puts the Google client JSON (plus the project folder)."""
    home = Path.home()
    dirs = [home / "Downloads", home / "İndirilenler", home / "Desktop", home / "Masaüstü",
            home / "OneDrive" / "Desktop", home / "OneDrive" / "Masaüstü"]
    user_dirs = home / ".config" / "user-dirs.dirs"  # Linux desktops may use a translated name
    try:
        for line in user_dirs.read_text(encoding="utf-8").splitlines():
            m = re.match(r'\s*XDG_DOWNLOAD_DIR="(.+)"\s*$', line)
            if m:
                dirs.append(Path(m.group(1).replace("$HOME", str(home))))
    except (OSError, UnicodeDecodeError):
        pass
    dirs.append(ROOT)
    unique: list[Path] = []
    for d in dirs:
        if d not in unique:
            unique.append(d)
    return unique


def find_client_secret(newer_than: float | None = None) -> Path | None:
    """Newest valid 'Desktop app' client secret JSON in the download folders, or None.

    'Web application' clients and unreadable files are ignored.
    """
    helper = load_token_helper()
    candidates: list[Path] = []
    for folder in download_dirs():
        try:
            # A folder the OS does not let us read (macOS privacy settings) yields nothing.
            if folder.is_dir():
                candidates.extend(folder.glob("client_secret*.json"))
        except OSError:
            continue
    good: list[tuple[float, str, Path]] = []
    for path in candidates:
        try:
            mtime = path.stat().st_mtime
            if newer_than is not None and mtime < newer_than:
                continue
            if path.is_file() and helper._check_client_secrets(path) is None:
                good.append((mtime, str(path), path))
        except OSError:
            continue
    return max(good)[2] if good else None


_MAC_NOTE_SHOWN = False


def mac_folder_access_note(system: str | None = None) -> None:
    """On macOS, say why a folder-access question may pop up (once per run)."""
    global _MAC_NOTE_SHOWN
    if (system or platform.system()) != "Darwin" or _MAC_NOTE_SHOWN:
        return
    _MAC_NOTE_SHOWN = True
    info("macOS 'Terminal, İndirilenler (Downloads) / Masaüstü (Desktop) klasöründeki dosyalara erişmek")
    info("istiyor' diye sorarsa izin verin (İzin Ver / OK). Sihirbaz orada yalnızca Google'dan indirdiğiniz")
    info("client_secret...json dosyasını arar.")


def unreadable_file_problem(path: Path, system: str | None = None) -> str | None:
    """A Turkish explanation when the OS refuses to let us read ``path`` (else None)."""
    try:
        with path.open("rb"):
            return None
    except PermissionError:
        pass
    except OSError:
        return None  # missing file etc.: the client-secret check explains it
    if (system or platform.system()) == "Darwin":
        return (f"macOS bu dosyayı okumaya izin vermedi: {path}\n"
                "  Sistem Ayarları > Gizlilik ve Güvenlik > Dosyalar ve Klasörler > Terminal altında\n"
                "  'İndirilenler Klasörü' ve 'Masaüstü Klasörü' anahtarlarını açın (System Settings > Privacy &\n"
                "  Security > Files and Folders > Terminal). Ya da JSON dosyasını Finder'da proje klasörüne\n"
                "  (KURULUM.command'ın bulunduğu klasör) taşıyıp burada yalnızca Enter'a basın.")
    return (f"Bu dosyayı okuma izni yok: {path}\n"
            "  JSON dosyasını proje klasörüne taşıyıp burada yalnızca Enter'a basın.")


def clean_dropped_path(text: str) -> Path:
    """A path typed or drag-and-dropped into the terminal (quotes, escapes, file:// URLs)."""
    value = text.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    if value.startswith("file://"):
        value = unquote(urlparse(value).path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", value):
            value = value[1:]
    elif os.name != "nt":
        value = re.sub(r"\\(.)", r"\1", value)  # macOS/Linux terminals escape spaces as "\ "
    return Path(value).expanduser()


def _project_picker_hint() -> None:
    info("   Önce sayfanın en üstündeki proje seçicide (Google Cloud yazısının yanındaki kutu)")
    info("   'ytauto' yazdığını kontrol edin; yazmıyorsa tıklayıp ytauto'yu seçin.")


def google_cloud_instructions() -> None:
    info("Google'ın kuralı gereği bu kısmı sizin hesabınızla tarayıcıda yapmak gerekiyor")
    info("(yaklaşık 5-10 dakika). Her adımın sayfasını sihirbaz açacak. Sayfalar İngilizce olabilir.")
    info("YouTube kanalınız hangi Google hesabındaysa o hesapla giriş yapın.")
    blank()
    info(_c("1", "A) Proje oluşturun:") + " 'Project name' kutusuna ytauto yazıp 'Create' deyin.")
    info("   10-20 saniye bekleyin. Sonra sayfanın en üstündeki proje seçicide 'ytauto' seçili olsun")
    info("   (değilse tıklayıp ytauto'yu seçin). Sonraki TÜM adımlar bu projede yapılmalı.")
    open_url(URL_GCP_NEW_PROJECT)
    wait_enter("Proje oluşunca Enter")
    blank()
    info(_c("1", "B) YouTube Data API v3'ü açın:"))
    _project_picker_hint()
    info("   Sonra 'Enable' (Etkinleştir) düğmesine basın. ('Manage' yazıyorsa zaten açıktır.)")
    open_url(URL_GCP_YOUTUBE_API)
    wait_enter("Etkinleştirince Enter")
    blank()
    info(_c("1", "C) İzin ekranı (Google Auth Platform):"))
    _project_picker_hint()
    info("   'Get started' -> App name: ytauto, User support email: e-postanız -> Next")
    info("   -> Audience: External -> Next -> Contact information: e-postanız -> Next")
    info("   -> 'I agree...' kutusunu işaretleyin -> Continue -> Create.")
    info("   ('Get started' yerine bir özet sayfası görüyorsanız bu adım zaten yapılmış.)")
    open_url(URL_GCP_AUTH)
    wait_enter("Bitince Enter")
    blank()
    info(_c("1", "D) Uygulamayı yayınlayın (ÇOK ÖNEMLİ):"))
    _project_picker_hint()
    info("   'Publishing status' altında 'Publish app' -> 'Confirm'. Durum 'In production' olmalı.")
    info("   NEDEN: Google, 'Testing' durumundaki (External) uygulamaların YouTube iznini 7 gün sonra")
    info("   iptal eder ve yüklemeler durur. 'In production' yapınca izin süresiz olur. Testing'deyken")
    info("   alınan izin yayınladıktan sonra da 7 günde biter; bu yüzden ÖNCE yayınlıyoruz, SONRA izin")
    info("   alıyoruz. Google doğrulaması gerekmez (uygulamayı yalnızca siz kullanıyorsunuz);")
    info("   'verification' ile ilgili uyarıları geçebilirsiniz.")
    info(f"   'Publish app' düğmesi gri (basılamıyor) ise: {URL_GCP_BRANDING} sayfasını açın,")
    info("   App name, User support email ve en alttaki Developer contact information e-postasını")
    info("   doldurup 'Save' deyin; sonra bu sayfaya dönüp 'Publish app' deyin.")
    open_url(URL_GCP_AUDIENCE)
    wait_enter("Durum 'In production' olunca Enter")
    blank()
    info(_c("1", "E) İstemci (client) oluşturun:"))
    _project_picker_hint()
    info("   Application type: Desktop app -> Name: ytauto -> Create.")
    info("   Açılan pencerede 'Download JSON' deyin. ÖNEMLİ: Google bu dosyayı yalnızca bu")
    info("   pencerede verir; pencereyi kapattıysanız yeni bir istemci oluşturun.")
    info("   Dosya İndirilenler (Downloads) klasörüne iner; sihirbaz onu kendisi bulur.")
    open_url(URL_GCP_NEW_CLIENT)
    wait_enter("JSON dosyasını indirince Enter")


def choose_client_secret(*, offer_found: bool = True, renewing: bool = False) -> Path:
    """The 'Desktop app' client JSON to use, after the Google Cloud steps if needed.

    A JSON already on disk is offered; it is the default answer only when an existing
    permission is being renewed (on a first setup it may belong to an unrelated project).
    """
    helper = load_token_helper()
    mac_folder_access_note()
    found = find_client_secret() if offer_found else None
    if found is not None:
        when = time.strftime("%d.%m.%Y %H:%M", time.localtime(found.stat().st_mtime))
        info(f"Daha önce indirilmiş bir Google istemci dosyası bulundu ({when}): {found}")
        info("Bunu bu kurulum için Google Cloud adımlarını (proje, Publish app, Desktop app")
        info("istemcisi) tamamlayarak siz indirdiyseniz kullanabilirsiniz; emin değilseniz 'h' deyin.")
        if ask_yes("Bu dosya kullanılsın mı?", renewing):
            return found
    started = time.time()
    google_cloud_instructions()
    newest = find_client_secret(newer_than=started - 5)
    if newest is not None:
        return newest
    while True:
        info("İndirdiğiniz JSON dosyası bulunamadı.")
        answer = ask("JSON dosyasını bu pencereye sürükleyip bırakın (veya tam yolunu yazın) ve Enter'a "
                     "basın; Google Cloud adımlarını tekrar görmek için 't' yazın")
        if answer.lower() == "t":
            started = time.time()
            google_cloud_instructions()
            newest = find_client_secret(newer_than=started - 5)
            if newest is not None:
                return newest
            continue
        if not answer:
            newest = find_client_secret()
            if newest is not None and ask_yes(f"Bu dosya kullanılsın mı? {newest}", True):
                return newest
            continue
        candidate = clean_dropped_path(answer)
        try:
            problem = unreadable_file_problem(candidate) or helper._check_client_secrets(candidate)
        except OSError as exc:  # e.g. the OS refuses even to look at the file
            problem = f"Dosya okunamadı ({candidate}): {exc}"
        if problem:
            fail(problem)
            continue
        return candidate


_API_ENABLE_URL_RE = re.compile(r"https://console\.(?:developers|cloud)\.google\.com/apis/[^\s\"'<>]*project=[\w-]+")


def oauth_hint(text: str) -> str:
    lowered = text.lower()
    if ("accessnotconfigured" in lowered or "service_disabled" in lowered
            or "has not been used in project" in lowered):
        # channels.list: YouTube Data API v3 is off in the Google Cloud project of this client.
        m = _API_ENABLE_URL_RE.search(text)
        where = (f"Şu adresi açıp 'Enable' (Etkinleştir) deyin: {m.group(0)}" if m else
                 f"{URL_GCP_YOUTUBE_API} sayfasında, üstteki proje seçicide JSON'u indirdiğiniz projeyi "
                 "seçip 'Enable' (Etkinleştir) deyin.")
        return ("YouTube Data API v3, bu JSON dosyasının ait olduğu Google Cloud projesinde açık değil "
                "(B adımı başka bir projede yapılmış olabilir). " + where +
                " Sonra 1-2 dakika bekleyip '1' (tekrar dene) yazın.")
    if "access_denied" in lowered:
        return ("İzin verilmedi. Uygulama hâlâ 'Testing' durumunda olabilir: D adımındaki "
                f"'Publish app'i yapın ({URL_GCP_AUDIENCE}). İzin ekranında 'İptal' dediyseniz tekrar deneyin.")
    if "deleted_client" in lowered or "invalid_client" in lowered or "unauthorized_client" in lowered:
        return ("Bu JSON dosyası silinmiş veya eski bir istemciye ait. E adımındaki gibi yeni bir "
                "'Desktop app' istemcisi oluşturup JSON'unu indirin.")
    if "redirect_uri_mismatch" in lowered:
        return "İstemci türü 'Desktop app' olmalı. Yeni bir 'Desktop app' istemcisi oluşturun."
    if "timed out" in lowered or "timeout" in lowered:
        return "Tarayıcıda 10 dakika içinde izin verilmedi. Tekrar deneyin."
    return ""


def _remember_client_secret_file(path: Path) -> None:
    """Mask the client secret from the downloaded JSON in everything printed afterwards."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        secret = data["installed"]["client_secret"]
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError):
        return
    if isinstance(secret, str):
        remember_secret(secret)


def youtube_authorize(client_secret: Path) -> tuple[str, str, str]:
    """Run Google's consent flow in the browser; returns (client id, client secret, refresh token)."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    helper = load_token_helper()
    _remember_client_secret_file(client_secret)
    info("Tarayıcıda YouTube kanalınızın bağlı olduğu Google hesabını seçin (marka hesabı")
    info("kullanıyorsanız doğru kanalı seçin).")
    info("'Google bu uygulamayı doğrulamadı' uyarısı çıkarsa bu normaldir (uygulama sizin):")
    info("'Gelişmiş' (Advanced) -> 'ytauto (güvenli değil) sayfasına git' -> izin ekranında")
    info("'Tümünü seç' ile TÜM kutuları işaretleyip 'Devam' (Continue).")
    info("'Erişim engellendi' (Access blocked) yazarsa uygulama hâlâ 'Testing' durumundadır:")
    info("D adımını (Publish app) yapın, bu pencerede Ctrl+C'ye basın ve sihirbazı tekrar çalıştırın.")
    wait_enter("Tarayıcıyı açmak için Enter")
    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    flow = InstalledAppFlow.from_client_secrets_file(str(client_secret), scopes=helper.SCOPES)
    open_browser = browser_available()
    # The local server waits for Google's redirect for up to OAUTH_TIMEOUT_SECONDS; when
    # Google shows "Access blocked" it never comes. run_interruptibly keeps Ctrl+C working
    # meanwhile (on Windows it would otherwise do nothing until the timeout).
    creds = run_interruptibly(lambda: flow.run_local_server(
        port=0,
        open_browser=open_browser,
        authorization_prompt_message="  Tarayıcı açılmazsa bu adresi kopyalayıp tarayıcıda açın:\n  {url}\n",
        success_message="Tamam! Bu sekmeyi kapatıp kurulum penceresine dönebilirsiniz.",
        timeout_seconds=OAUTH_TIMEOUT_SECONDS,
        access_type="offline",
        prompt="consent",
    ), name="ytauto-google-izni")
    if not creds.refresh_token:
        raise SetupError(f"Google yenileme anahtarı vermedi. {URL_GOOGLE_PERMISSIONS} adresinden "
                         "ytauto erişimini kaldırıp tekrar deneyin.")
    granted = helper._granted(creds.granted_scopes)
    missing = sorted(set(helper.SCOPES) - granted) if granted is not None else []
    if missing:
        raise SetupError("Bazı izinler verilmedi. Tekrar deneyin ve izin ekranındaki TÜM kutuları işaretleyin.")
    remember_secret(creds.client_secret)
    remember_secret(creds.refresh_token)
    return creds.client_id, creds.client_secret, creds.refresh_token


def youtube_channel(client_id: str, client_secret: str, refresh_token: str) -> tuple[str, str]:
    """(channel title, channel id) for the authorized account (costs 1 quota unit)."""
    import google.auth.transport.requests
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    helper = load_token_helper()
    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        client_id=client_id,
        client_secret=client_secret,
        token_uri="https://oauth2.googleapis.com/token",
        scopes=helper.SCOPES,
    )
    creds.refresh(google.auth.transport.requests.Request())
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    resp = youtube.channels().list(part="snippet", mine=True).execute()
    items = resp.get("items") or []
    if not items:
        raise SetupError(f"Bu Google hesabında YouTube kanalı yok. Önce {URL_YT_CREATE_CHANNEL} "
                         "adresinden kanal açın, sonra sihirbazı tekrar çalıştırın.")
    return str(items[0]["snippet"]["title"]), str(items[0]["id"])


def youtube_step(repo: str, have: set[str]) -> None:
    step_title(6, "YouTube izni: videoları kanalınıza yükler")
    if set(YOUTUBE_SECRETS) <= have:
        info("YouTube izni zaten kayıtlı.")
        if not ask_yes("Yenilemek ister misiniz? (izin çalışmıyorsa veya kanal değişecekse 'e')", False):
            ok("YouTube izni olduğu gibi bırakıldı")
            return
    client_secret = choose_client_secret(renewing=set(YOUTUBE_SECRETS) <= have)
    ok(f"İstemci dosyası: {client_secret}")
    while True:
        try:
            client_id, secret, refresh = youtube_authorize(client_secret)
            channel, channel_id = youtube_channel(client_id, secret, refresh)
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # OAuth, browser and network failures: explain and offer options
            text = f"{type(exc).__name__}: {exc}"
            fail(str(exc) if isinstance(exc, SetupError) else f"YouTube izni alınamadı: {text}")
            hint = oauth_hint(text)
            if hint:
                info(hint)
            choice = ask("Ne yapalım? 1 = tekrar dene, 2 = başka bir JSON dosyası / Google Cloud adımları, "
                         "3 = vazgeç", "1")
            if choice == "3":
                raise SetupError("YouTube izni alınamadı.") from exc
            if choice == "2":
                client_secret = choose_client_secret(offer_found=False)
            continue
        ok(f"Kanal bulundu: {channel}  (https://www.youtube.com/channel/{channel_id})")
        if ask_yes("Videolar bu kanala yüklensin mi?", True):
            break
        info("Tekrar denerken tarayıcıda doğru Google hesabını / kanalı seçin.")
    set_secret(repo, "YT_CLIENT_ID", client_id, have)
    set_secret(repo, "YT_CLIENT_SECRET", secret, have)
    set_secret(repo, "YT_REFRESH_TOKEN", refresh, have)


# --------------------------------------------------------------------------- step 7: niche
_NICHE_LINE = re.compile(r'^(?P<head>[ \t]+niche:[ \t]*)(?P<value>"(?:[^"\\]|\\.)*"|\'(?:[^\']|\'\')*\'|[^#]*?)'
                         r'(?P<tail>[ \t]+#.*)?$')


def current_niche() -> str:
    cfg = load_yaml(config_path())
    channel = cfg.get("channel") if isinstance(cfg, dict) else None
    niche = channel.get("niche") if isinstance(channel, dict) else None
    return str(niche) if niche is not None else ""


def clean_niche(text: str) -> str:
    """One line of plain text that is safe inside a YAML double-quoted string."""
    value = "".join(ch if ch.isprintable() else " " for ch in text)
    value = value.replace("\\", " ").replace('"', "'")
    return re.sub(r"\s+", " ", value).strip()[:200]


def set_niche(niche: str, path: Path | None = None) -> bool:
    """Replace channel.niche in config.yaml, leaving every other byte of the file untouched.

    Returns False (and changes nothing) if the value is empty, unchanged, or the file does
    not have the expected shape.
    """
    path = path or config_path()
    new_text = _replace_niche(path.read_bytes().decode("utf-8"), niche)
    if new_text is None:
        return False
    path.write_bytes(new_text.encode("utf-8"))
    return True


def _replace_niche(raw: str, niche: str) -> str | None:
    """``raw`` (config.yaml text) with channel.niche set to ``niche``; None if not possible or unchanged."""
    value = clean_niche(niche)
    if not value:
        return None
    lines = raw.splitlines(keepends=True)
    section = None
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        if body and not body[0].isspace() and not body.startswith("#"):
            section = body.split(":", 1)[0].strip()
            continue
        if section != "channel":
            continue
        m = _NICHE_LINE.match(body)
        if not m:
            continue
        new_body = f'{m.group("head")}"{value}"{m.group("tail") or ""}'
        if new_body == body:
            return None
        new_text = "".join(lines[:index]) + new_body + ending + "".join(lines[index + 1:])
        return new_text if _niche_edit_is_safe(raw, new_text, value) else None
    return None


def _niche_edit_is_safe(old_text: str, new_text: str, niche: str) -> bool:
    """The edited YAML must parse and differ from the original only in channel.niche."""
    try:
        import yaml
    except ImportError:
        return True  # the edit is a single, quoted line; PyYAML is in the wizard's .venv
    try:
        old = yaml.safe_load(old_text)
        new = yaml.safe_load(new_text)
    except yaml.YAMLError:
        return False
    if not isinstance(old, dict) or not isinstance(new, dict) or not isinstance(new.get("channel"), dict):
        return False
    if new["channel"].get("niche") != niche:
        return False
    expected = json.loads(json.dumps(old, default=str))
    expected["channel"]["niche"] = niche
    return bool(json.loads(json.dumps(new, default=str)) == expected)


def niche_step(repo: str) -> None:
    step_title(7, "Kanal konusu ve deneme videosu")
    niche = current_niche()
    info(f"Şu anki kanal konusu (İngilizce): {niche or '-'}")
    info("Değiştirmek isterseniz İngilizce yazın, ör. 'ancient history mysteries', 'space and astronomy'.")
    answer = ask("Yeni kanal konusu (aynı kalsın diye yalnızca Enter)", "")
    if not answer:
        return
    if fetch_main():
        integrate_remote()  # edit the newest config.yaml (it may have been changed on GitHub)
        niche = current_niche()
    if set_niche(answer):
        commit_all(f"Kanal konusu: {clean_niche(answer)[:60]}")
        sync_and_push(repo)
        if current_niche() == clean_niche(answer):
            ok(f"Kanal konusu güncellendi: {clean_niche(answer)}")
        else:  # the user chose GitHub's version of a conflicting config.yaml
            warn("Kanal konusu değiştirilmedi (GitHub'daki config.yaml kullanıldı). Sihirbazı tekrar")
            warn("çalıştırıp konuyu yeniden yazabilir veya GitHub'da config.yaml içindeki 'niche:' satırını")
            warn("değiştirebilirsiniz.")
    elif clean_niche(answer) == niche:
        ok("Kanal konusu zaten bu.")
    else:
        warn("config.yaml otomatik değiştirilemedi. Konuyu GitHub'da config.yaml içindeki")
        warn("'niche:' satırından elle değiştirebilirsiniz.")


# --------------------------------------------------------------------------- test run
def _parse_time(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _newest_dispatch_run(repo: str, started: datetime) -> str | None:
    listing = gh(["run", "list", "--repo", repo, "--workflow", WORKFLOW_FILE,
                  "--event", "workflow_dispatch", "--branch", BRANCH, "--limit", "10",
                  "--json", "databaseId,createdAt"], check=False)
    if listing.returncode != 0:
        return None
    try:
        runs = json.loads(listing.stdout or "[]")
    except ValueError:
        return None
    fresh: list[tuple[datetime, int, str]] = []
    for item in runs if isinstance(runs, list) else []:
        if not isinstance(item, dict):
            continue
        created = _parse_time(item.get("createdAt"))
        run_id = item.get("databaseId")
        if created is not None and isinstance(run_id, int) and created >= started:
            fresh.append((created, run_id, str(run_id)))
    return max(fresh)[2] if fresh else None


def dispatch_test_run(repo: str, started: datetime) -> str:
    """Start a dry-run Short on GitHub and return its run id."""
    last = ""
    proc: subprocess.CompletedProcess[str] | None = None
    for _ in range(12):  # a freshly pushed workflow needs a few seconds before it can be run
        proc = gh(["workflow", "run", WORKFLOW_FILE, "--repo", repo, "--ref", BRANCH,
                   "-f", "format=short", "-f", "dry_run=true"], check=False)
        if proc.returncode == 0:
            break
        last = _output(proc)
        time.sleep(5)
    else:
        raise SetupError(f"Deneme çalıştırması başlatılamadı:\n{_tail(last, 800)}")
    assert proc is not None
    # Newer gh versions print the new run's URL; otherwise find the run in the list.
    m = re.search(r"/actions/runs/(\d+)", _output(proc))
    if m:
        return m.group(1)
    for _ in range(40):
        time.sleep(3)
        run_id = _newest_dispatch_run(repo, started)
        if run_id is not None:
            return run_id
    raise SetupError(f"Deneme çalıştırması GitHub'da görünmedi. Kontrol edin: https://github.com/{repo}/actions")


def run_details(repo: str, run_id: str) -> dict[str, Any]:
    proc = gh(["run", "view", run_id, "--repo", repo, "--json", "status,conclusion,url,jobs"], check=False)
    if proc.returncode != 0:
        return {}
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def failed_steps(details: Mapping[str, Any]) -> list[str]:
    names: list[str] = []
    for job in details.get("jobs") or []:
        if not isinstance(job, dict):
            continue
        steps = [s for s in job.get("steps") or [] if isinstance(s, dict) and s.get("conclusion") == "failure"]
        names.extend(f"{job.get('name', 'job')} > {s.get('name', '?')}" for s in steps)
        if not steps and job.get("conclusion") in ("failure", "timed_out", "cancelled"):
            names.append(f"{job.get('name', 'job')} ({job.get('conclusion')})")
    return names


def open_file(path: Path) -> None:
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif platform.system() == "Darwin":
            subprocess.run(["open", str(path)], check=False)
        else:
            subprocess.run(["xdg-open", str(path)], check=False, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
    except OSError:
        pass


def download_and_open(repo: str, run_id: str) -> Path:
    """Download the run's files (the video and run.log) and open the video. Returns the folder."""
    dest = ROOT / "output" / f"deneme-{run_id}"
    videos = sorted(dest.rglob("*.mp4")) if dest.is_dir() else []
    for attempt in range(1, 4):
        if videos:
            break
        if attempt > 1:
            time.sleep(10)  # the artifacts of a just-finished run can take a moment to appear
        shutil.rmtree(dest, ignore_errors=True)  # a half-finished earlier download
        dest.mkdir(parents=True, exist_ok=True)
        gh(["run", "download", run_id, "--repo", repo, "--dir", str(dest)], check=False)
        videos = sorted(dest.rglob("*.mp4"))
    if videos:
        ok(f"Deneme videosu hazır: {videos[0]}")
        info(f"Senaryo, altyazılar ve run.log da aynı klasörde: {dest}")
        open_file(videos[0])
    else:
        warn("Video indirilemedi. Çalıştırma sayfasının altındaki 'Artifacts' bölümünden indirebilirsiniz")
        warn("(video dosyası 1 gün saklanır).")
    return dest


# What ytauto writes when a paid provider (Claude) answered: result.json's "script_paid"
# and, in run.log, the line of the finished script ("Script ready (Claude, ...").
PAID_SCRIPT_LOG_MARKER = "Script ready (Claude,"


def paid_script_used(folder: Path) -> bool:
    """Whether the downloaded files of a run show that Claude (paid) wrote a script."""
    if not folder.is_dir():
        return False
    for result in folder.rglob("result.json"):
        try:
            data = json.loads(result.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("script_paid") is True:
            return True
    for log in folder.rglob("run.log"):
        try:
            if PAID_SCRIPT_LOG_MARKER in log.read_text(encoding="utf-8", errors="replace"):
                return True
        except OSError:
            continue
    return False


def _watch_run(repo: str, run_id: str) -> tuple[int, dict[str, Any]]:
    """Follow the run until it finishes. Returns (watch exit code, final run details).

    `gh run watch` is restarted if it stops before the run is over (e.g. a dropped
    connection); a run that GitHub reports as finished is never watched again.
    """
    code = 1
    details: dict[str, Any] = {}
    for attempt in range(1, WATCH_ATTEMPTS + 1):
        code = gh_interactive(["run", "watch", run_id, "--repo", repo, "--exit-status", "--interval", "10"])
        details = run_details(repo, run_id)
        if code == 0 or details.get("status") == "completed":
            return code, details
        if attempt < WATCH_ATTEMPTS:
            warn("Takip bağlantısı koptu; yeniden bağlanılıyor...")
            time.sleep(15)
    return code, details


def test_run(repo: str) -> TrialOutcome:
    """Make a Short on GitHub without uploading it, then download and open the video."""
    blank()
    info("Şimdi GitHub'da bir deneme Shorts videosu üretilecek (YouTube'a YÜKLENMEZ).")
    info("5-10 dakika sürer ve ücretsizdir; bitince video bilgisayarınıza inip açılır.")
    if not ask_yes("Deneme videosu üretilsin mi?", True):
        return "skipped"
    # Runs created after this moment are ours; 60 s of slack for clock differences.
    started = datetime.now(timezone.utc) - timedelta(seconds=60)
    run_id = dispatch_test_run(repo, started)
    url = f"https://github.com/{repo}/actions/runs/{run_id}"
    info(f"Çalıştırma: {url}")
    info("Bekleniyor; bu pencereyi kapatmayın. (Başka bir çalıştırma sürüyorsa önce o biter.)")
    try:
        code, details = _watch_run(repo, run_id)
    except KeyboardInterrupt:
        blank()
        warn(f"Takip durduruldu; çalıştırma GitHub'da devam ediyor: {url}")
        raise
    conclusion = details.get("conclusion")
    if code == 0 or conclusion == "success":
        folder = download_and_open(repo, run_id)
        if paid_script_used(folder):
            blank()
            fail("Deneme videosu üretildi ama senaryosunu Gemini değil, ÜCRETLİ Claude yazdı: Gemini çalışmadı")
            fail("ve bu deneme ücretlendirildi.")
            info(f"Nedenini {folder} klasöründeki run.log dosyasında 'Gemini' geçen satırlarda görebilirsiniz.")
            info("Sihirbazı tekrar çalıştırıp Gemini anahtarını değiştirin ve ücretli Claude anahtarını silin.")
            info("Ekran görüntüsünü Claude'a gönderirseniz ne yapmanız gerektiğini söyler.")
            return "failed"
        ok("Deneme çalıştırması başarılı.")
        return "passed"
    blank()
    if details.get("status") != "completed":
        warn("Çalıştırmanın sonucu burada takip edilemedi. Sonucu bu sayfadan izleyin:")
        info(url)
        return "unknown"
    fail(f"Deneme çalıştırması başarısız oldu (sonuç: {conclusion or '?'}).")
    info(f"Ayrıntılar: {url}")
    steps = failed_steps(details)
    if steps:
        info("Hata veren adım(lar): " + "; ".join(steps))
    info("Sayfada kırmızı (X) işaretli adıma tıklayın; hatanın ekran görüntüsünü Claude'a gönderirseniz")
    info("ne yapmanız gerektiğini söyler. Sorunu giderince sihirbazı tekrar çalıştırabilirsiniz.")
    return "failed"


# --------------------------------------------------------------------------- summary
def cron_minutes() -> dict[int, int]:
    """UTC hour -> minute of the cron lines in the workflow (commented-out lines excluded)."""
    data = load_yaml(workflow_path())
    if not isinstance(data, dict):
        return {}
    on = data.get("on", data.get(True))  # YAML 1.1 reads the key "on" as True
    schedule = on.get("schedule") if isinstance(on, dict) else None
    minutes: dict[int, int] = {}
    for item in schedule if isinstance(schedule, list) else []:
        cron = item.get("cron") if isinstance(item, dict) else None
        parts = str(cron or "").split()
        if len(parts) == 5 and parts[0].isdigit() and parts[1].isdigit():
            minutes[int(parts[1])] = int(parts[0])
    return minutes


def schedule_slots() -> list[tuple[int, int | None, str]]:
    """(UTC hour, minute or None, format) from config.yaml's schedule, sorted by hour."""
    cfg = load_yaml(config_path())
    schedule = cfg.get("schedule") if isinstance(cfg, dict) else None
    minutes = cron_minutes()
    slots: list[tuple[int, int | None, str]] = []
    for key, fmt in (schedule or {}).items() if isinstance(schedule, dict) else []:
        try:
            hour = int(key)
        except (TypeError, ValueError):
            continue
        if 0 <= hour <= 23 and fmt in ("long", "short"):
            slots.append((hour, minutes.get(hour), str(fmt)))
    return sorted(slots, key=lambda s: s[0])


def schedule_lines(slots: Iterable[tuple[int, int | None, str]]) -> list[str]:
    lines = []
    for hour, minute, fmt in slots:
        mm = f"{minute:02d}" if minute is not None else "00"
        local = (hour + TURKEY_UTC_OFFSET) % 24
        kind = "uzun video" if fmt == "long" else "Shorts"
        lines.append(f"{local:02d}:{mm} Türkiye saati  ({hour:02d}:{mm} UTC)  {kind}")
    return lines


def summary(repo: str, outcome: TrialOutcome, have: set[str]) -> None:
    if outcome in ("passed", "skipped"):
        title("Kurulum tamamlandı")
    else:
        title("Kurulum bitti (deneme videosunun sonucunu kontrol edin)")
    ok(f"Repo: https://github.com/{repo}")
    ok(f"Çalıştırmalar (Actions): https://github.com/{repo}/actions")
    slots = schedule_slots()
    if slots:
        n_long = sum(1 for s in slots if s[2] == "long")
        n_short = len(slots) - n_long
        ok(f"Her gün otomatik: {n_long} uzun video + {n_short} Shorts. Saatler:")
        for line in schedule_lines(slots):
            info(f"   {line}")
        info("   (GitHub zamanlanmış çalıştırmaları bazen birkaç dakika ile yarım saat geç başlatır.)")
    else:
        ok("Videolar config.yaml içindeki 'schedule' saatlerinde (UTC) otomatik üretilir.")
    if outcome != "passed":
        info("Elle deneme videosu için: Actions -> 'YouTube video' -> Run workflow -> format: short,")
        info("dry_run işaretli -> Run workflow.")
    if PIXABAY_SECRET not in have and PEXELS_SECRET not in have:
        warn("Stok görüntü anahtarı yok: videolarda renkli arka plan kullanılacak. Pixabay")
        warn("anahtarı eklemek için sihirbazı tekrar çalıştırın.")
    blank()
    if claude_may_cost_money(have):
        warn("MALİYET: Ücret çıkabilir. Ücretli Claude anahtarı GitHub'da duruyor ve config.yaml onu yedek")
        warn("     olarak kullanıyor: Gemini bir videoyu yazamazsa senaryoyu Claude yazar ve bu ücretlendirilir.")
        claude_key_warning(repo)
        info("     Geri kalanı ücretsiz: Gemini'nin ücretsiz kullanımı, Pixabay ve public repoda GitHub Actions.")
    else:
        ok("MALİYET: Bu kurulumla aylık ücret 0: Gemini'nin ücretsiz kullanımı, Pixabay (ücretsiz) ve")
        info("     public repoda GitHub Actions (ücretsiz; private repoda ayda yaklaşık 2.000 dakika ücretsiz).")
        if ANTHROPIC_SECRET in have:
            claude_key_warning(repo)
    info("     Google AI Studio'da faturalandırma (billing) EKLEMEYİN; eklerseniz kullanım ücretli olabilir.")
    info("     Ücretsiz kullanımda Google, gönderilen istekleri ve yanıtları ürünlerini geliştirmek için")
    info("     kullanabilir (herkese açık video metinleri için sorun değil).")
    blank()
    warn("ÖNEMLİ: Google, yeni API projelerinden yüklenen videoları, proje denetimden geçene kadar")
    warn("'Gizli' (private) olarak kilitler; bu kilit YouTube Studio'dan kaldırılamaz. Kilidi kaldırmak")
    warn(f"için denetim (audit) başvurusu yapın: {URL_YT_AUDIT}")
    warn("Denetim haftalar sürebilir ve Google başvuruyu reddedebilir.")
    warn("Denetim onaylanana kadar zamanlama çalışmaya devam eder: videolar üretilir ama kimse göremez.")
    warn("Bunu istemezseniz GitHub'da Actions -> 'YouTube video' -> '...' -> 'Disable workflow' ile durdurun.")
    warn("Ne yapabileceğiniz README'de, 'KRİTİK UYARILAR' bölümünde anlatılıyor.")
    warn(f"Özel küçük resimler ve 15 dakikadan uzun videolar için kanalınızı telefonla doğrulayın: {URL_YT_VERIFY}")
    blank()
    info("YouTube iznini ileride yenilemek (ör. yüklemeler 'invalid_grant' hatası verirse) veya bir")
    info("anahtarı değiştirmek için sihirbazı tekrar çalıştırın; ilgili soruya 'e' deyin.")
    info("Tamamlanmış adımlar atlanır.")


# --------------------------------------------------------------------------- main
def main(argv: Sequence[str] | None = None) -> int:
    _configure_console()
    parser = argparse.ArgumentParser(description="ytauto kurulum sihirbazı")
    parser.add_argument("--no-venv", action="store_true", help="mevcut Python'u kullan (.venv kurma)")
    parser.add_argument("--skip-test", action="store_true", help="deneme videosunu atla")
    args = parser.parse_args(argv)

    if sys.version_info < MIN_PYTHON:
        fail(f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} veya yenisi gerekli (sizdeki: {platform.python_version()}).")
        info(f"{URL_PYTHON_DOWNLOAD} adresinden yeni sürümü kurup tekrar deneyin.")
        return 1
    try:
        if not args.no_venv:
            code = ensure_venv_and_reexec(list(argv) if argv is not None else sys.argv[1:])
            if code is not None:
                return code
        _print(_c("1", "\n  ytauto: otomatik YouTube kanalı kurulumu"))
        info("Sihirbaz her şeyi kendisi yapar; sizden yalnızca giriş yapmanız ve anahtarları")
        info("yapıştırmanız istenir. Gereken her şey ücretsizdir; hiçbir yere kredi kartı girmeyeceksiniz.")
        info("İstediğiniz an Ctrl+C ile çıkabilir, sonra sihirbazı tekrar çalıştırıp kaldığınız yerden")
        info("devam edebilirsiniz.")
        check_tools()
        login = github_login()
        repo = setup_repo(login)
        have = existing_secrets(repo)
        gemini_step(repo, have)
        stock_footage_step(repo, have)
        youtube_step(repo, have)
        niche_step(repo)
        outcome: TrialOutcome = "skipped" if args.skip_test else test_run(repo)
        summary(repo, outcome, have)
        return 1 if outcome == "failed" else 0
    except KeyboardInterrupt:
        blank()
        warn("Kurulum durduruldu. Kaldığınız yerden devam etmek için sihirbazı tekrar çalıştırın.")
        return 130
    except SetupError as exc:
        blank()
        fail(str(exc))
        info("Sorunu giderdikten sonra sihirbazı tekrar çalıştırın; tamamlanan adımlar atlanır.")
        return 1
    except Exception as exc:  # last resort: a readable message instead of a bare traceback
        blank()
        fail(f"Beklenmeyen hata: {type(exc).__name__}: {exc}")
        _print(traceback.format_exc(), err=True)
        info("Bu pencerenin ekran görüntüsünü Claude'a gönderin. Sihirbazı tekrar çalıştırmak güvenlidir.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
