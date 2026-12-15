"""Command line: ``python -m ytauto run|check`` (or the ``ytauto`` console script).

``run --format {long,short,auto} [--dry-run] [--config config.yaml]``
    Produce one video and upload it (unless ``--dry-run``). ``auto`` picks the format
    from the ``schedule`` in the config file: the slot whose UTC hour is nearest to the
    current time. The :class:`RunResult` is printed to stdout as JSON; logs go to stderr.

``check [--config config.yaml] [--skip-gemini] [--skip-youtube]``
    Verify the setup: config file, secrets (which script writer - Gemini, free; Claude,
    optional and paid - and which stock footage providers have a key), ffmpeg (with
    libass), fonts, music and, with two cheap API calls, the Gemini key and models (the
    model list; no generation quota is used) and the YouTube credentials (1 quota unit).

``merge-history TARGET RUN_FILE [--base BASE]``
    Copy the history entries a run added to ``RUN_FILE`` (those not in ``BASE``) into
    ``TARGET``. The GitHub workflow uses it to commit the history without git conflicts
    when another run pushed its own entries in the meantime.

Exit codes: 0 success, 1 failure, 2 invalid configuration or usage, 130 interrupted.
On GitHub Actions, ``run`` also writes step outputs (``GITHUB_OUTPUT``) and a job
summary (``GITHUB_STEP_SUMMARY``). A script written by a paid provider (Claude) is
reported there and as a ``::warning::`` annotation on the run.

Relative paths in the config file (``history_path``, ``output_dir``,
``render.music_dir``, ``render.font_file``, ``media.cache_dir``) are resolved against
the folder that contains the config file.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from . import __version__, ffmpeg_utils, gemini, history, llm, pipeline, thumbnail, uploader
from .config import LLM_KEY_ENV, STOCK_KEY_ENV, Config, StockProvider
from .media import PROVIDER_NAMES
from .models import Format, RunResult

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2
EXIT_INTERRUPTED = 130

DEFAULT_CONFIG = "config.yaml"
# Used by ``--format auto`` when the config file has no ``schedule``; matches the
# default config.yaml and the cron entries of .github/workflows/youtube.yml.
DEFAULT_SCHEDULE: dict[int, Format] = {6: "short", 11: "long", 15: "short", 19: "long"}
NOISY_LOGGERS = ("httpx", "httpx2", "httpcore", "urllib3", "PIL", "asyncio", "aiohttp", "googleapiclient")
MUSIC_EXTENSIONS = frozenset({".mp3", ".m4a", ".aac", ".wav", ".ogg", ".oga", ".opus", ".flac"})


class ConfigError(Exception):
    """The configuration file or the schedule is invalid."""


# --------------------------------------------------------------------------- config
def load_config(path: str | Path | None) -> tuple[Config, dict[str, Any]]:
    """Load ``path`` (default ``config.yaml``) as :class:`Config` plus the raw YAML mapping.

    A missing default ``config.yaml`` means built-in defaults (with a warning); a missing
    file that was named explicitly is an error. Relative paths in the config are
    resolved against the config file's folder.

    Raises:
        ConfigError: the file cannot be read or parsed, or a value is invalid.
    """
    explicit = path is not None
    config_path = Path(path if path is not None else DEFAULT_CONFIG).expanduser()
    raw: dict[str, Any] = {}
    if config_path.is_file():
        try:
            loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"cannot read {config_path}: {exc}") from exc
        except yaml.YAMLError as exc:
            raise ConfigError(f"{config_path} is not valid YAML: {exc}") from exc
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict):
            raise ConfigError(f"{config_path} must contain a YAML mapping (key: value lines) at the top level")
        raw = loaded
    elif explicit or config_path.exists():
        raise ConfigError(f"config file {config_path} not found (or not a file)")
    else:
        logger.warning("%s not found; using the built-in defaults", config_path)

    try:
        cfg = Config.load(config_path)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}" for err in exc.errors()[:10]
        )
        raise ConfigError(f"invalid settings in {config_path}: {problems}") from exc
    except (OSError, yaml.YAMLError) as exc:  # raced with the checks above
        raise ConfigError(f"cannot load {config_path}: {exc}") from exc

    if config_path.is_file():
        _resolve_relative_paths(cfg, config_path.absolute().parent)
    return cfg, raw


def _resolve_relative_paths(cfg: Config, base: Path) -> None:
    def resolve(p: Path) -> Path:
        p = Path(p).expanduser()
        return p if p.is_absolute() else base / p

    cfg.history_path = resolve(cfg.history_path)
    cfg.output_dir = resolve(cfg.output_dir)
    cfg.render.music_dir = resolve(cfg.render.music_dir)
    if cfg.render.font_file is not None:
        cfg.render.font_file = resolve(cfg.render.font_file)
    cfg.media.cache_dir = resolve(cfg.media.cache_dir)


def parse_schedule(raw: Any) -> dict[int, Format]:
    """Validate the ``schedule`` mapping (UTC hour -> ``long``/``short``).

    Hours may be written as integers or digit strings (``6`` or ``"06"``). ``None``
    (no ``schedule`` key) gives :data:`DEFAULT_SCHEDULE`.

    Raises:
        ConfigError: not a mapping, empty, or an invalid hour or format.
    """
    if raw is None:
        logger.warning("config has no 'schedule'; using the default %s", _describe_schedule(DEFAULT_SCHEDULE))
        return dict(DEFAULT_SCHEDULE)
    if not isinstance(raw, Mapping) or not raw:
        raise ConfigError("'schedule' must map UTC hours to formats, e.g. {6: short, 11: long}")
    schedule: dict[int, Format] = {}
    for key, value in raw.items():
        hour: int | None = None
        if isinstance(key, int) and not isinstance(key, bool):
            hour = key
        elif isinstance(key, str) and key.strip().isdigit():
            hour = int(key.strip())
        if hour is None or not 0 <= hour <= 23:
            raise ConfigError(f"schedule hour {key!r} is invalid: use a UTC hour from 0 to 23")
        fmt = value.strip().lower() if isinstance(value, str) else value
        if fmt not in ("long", "short"):
            raise ConfigError(f"schedule entry {key!r}: {value!r} is not a format (use 'long' or 'short')")
        if hour in schedule:
            raise ConfigError(f"schedule hour {hour} is listed twice")
        schedule[hour] = "long" if fmt == "long" else "short"
    return schedule


def choose_format(schedule: Mapping[int, Format], now: datetime) -> tuple[Format, int]:
    """Pick the schedule slot whose hour is nearest to ``now`` (UTC, across midnight).

    Scheduled GitHub workflows start late, never early, so on a tie the slot that has
    already passed wins. Returns ``(format, slot_hour)``.

    Raises:
        ConfigError: the schedule is empty.
    """
    if not schedule:
        raise ConfigError("the schedule is empty")
    utc = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    minute_of_day = utc.hour * 60 + utc.minute + utc.second / 60
    day = 24 * 60

    def key(hour: int) -> tuple[float, int, int]:
        since = (minute_of_day - hour * 60) % day  # minutes since the slot's time
        distance = min(since, day - since)
        passed = 0 if since <= day / 2 else 1
        return (distance, passed, hour)

    hour = min(schedule, key=key)
    return schedule[hour], hour


def _describe_schedule(schedule: Mapping[int, Format]) -> str:
    return ", ".join(f"{hour:02d}:00 {fmt}" for hour, fmt in sorted(schedule.items()))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- run
def _cmd_run(args: argparse.Namespace) -> int:
    try:
        cfg, raw = load_config(args.config)
        fmt: Format
        if args.format == "auto":
            now = _utcnow()
            fmt, slot = choose_format(parse_schedule(raw.get("schedule")), now)
            print(
                f"Format 'auto': chose '{fmt}' (schedule slot {slot:02d}:00 UTC, now {now:%H:%M} UTC)",
                file=sys.stderr,
            )
        else:
            fmt = "long" if args.format == "long" else "short"
    except ConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        _write_step_summary(_failure_summary(None, args.dry_run, exc))
        _write_github_output({"status": "failed"})
        return EXIT_CONFIG

    try:
        result = pipeline.run(fmt, cfg, dry_run=args.dry_run)
    except Exception as exc:
        print(f"ERROR: the {fmt} run failed: {type(exc).__name__}: {_first_line(exc)}", file=sys.stderr)
        _write_step_summary(_failure_summary(fmt, args.dry_run, exc))
        _write_github_output({"status": "failed", "format": fmt, "dry_run": str(args.dry_run).lower()})
        return EXIT_FAILURE

    print(result.model_dump_json(indent=2))
    _write_github_output(
        {
            "status": "dry_run" if result.dry_run else "uploaded",
            "run_id": result.run_id,
            "format": result.format,
            "dry_run": str(result.dry_run).lower(),
            "title": result.title,
            "url": result.url or "",
            "video_id": result.video_id or "",
            "script_writer": result.script_writer or "",
            "script_paid": str(result.script_paid).lower(),
        }
    )
    _write_step_summary(_success_summary(result))
    if result.script_paid:
        _warn(PAID_SCRIPT_WARNING.format(writer=result.script_writer or "a paid provider"), title="Paid script")
    return EXIT_OK


PAID_SCRIPT_WARNING = (
    "The script was written by {writer}, which costs money. To keep the channel free (Gemini "
    "alone), remove 'anthropic' from llm.providers in config.yaml and delete the ANTHROPIC_API_KEY "
    "secret."
)


def _warn(message: str, *, title: str) -> None:
    """A warning on stderr; on GitHub Actions also an annotation shown on the run's page."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning title={title}::{' '.join(message.split())}", file=sys.stderr)
    else:
        print(f"WARNING: {message}", file=sys.stderr)


def _success_summary(result: RunResult) -> str:
    duration = f"{int(result.duration // 60)}:{int(result.duration % 60):02d}" if result.duration else "?"
    url = result.url or "not uploaded (dry run): download the workflow artifact to review the video"
    rows = [
        ("Run", result.run_id),
        ("Format", result.format),
        ("Title", result.title),
        ("Topic", result.topic),
        ("Duration", duration),
        ("URL", url),
    ]
    if result.script_writer:
        rows.append(("Script written by", result.script_writer))
    heading = "Dry run finished" if result.dry_run else "Video uploaded"
    table = "\n".join(f"| {name} | {_md_cell(value)} |" for name, value in rows)
    text = f"### ytauto: {heading}\n\n| | |\n|---|---|\n{table}\n"
    if result.script_paid:
        warning = PAID_SCRIPT_WARNING.format(writer=result.script_writer or "a paid provider")
        text += f"\n> [!WARNING]\n> {warning}\n"
    return text


def _failure_summary(fmt: str | None, dry_run: bool, exc: BaseException) -> str:
    what = f"{fmt} run" if fmt else "run"
    mode = " (dry run)" if dry_run else ""
    message = str(exc).strip() or type(exc).__name__
    return (
        f"### ytauto: {what}{mode} failed\n\n"
        f"**{type(exc).__name__}**\n\n```\n{message[:3000]}\n```\n\n"
        "See the job log (and run.log in the workflow artifact) for details.\n"
    )


def _md_cell(value: str) -> str:
    return " ".join(value.split()).replace("|", "\\|")


def _write_github_output(values: Mapping[str, str]) -> None:
    """Append ``name=value`` lines to ``$GITHUB_OUTPUT`` (GitHub Actions only)."""
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            for name, value in values.items():
                fh.write(f"{name}={' '.join(str(value).split())}\n")  # values must be one line
    except OSError as exc:
        logger.warning("Could not write GITHUB_OUTPUT (%s): %s", path, exc)


def _write_step_summary(markdown: str) -> None:
    """Append ``markdown`` to ``$GITHUB_STEP_SUMMARY`` (GitHub Actions only)."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(markdown + "\n")
    except OSError as exc:
        logger.warning("Could not write GITHUB_STEP_SUMMARY (%s): %s", path, exc)


# --------------------------------------------------------------------------- check
class _Report:
    def __init__(self) -> None:
        self.failed = 0

    def line(self, status: str, name: str, detail: str) -> None:
        if status == "FAIL":
            self.failed += 1
        print(f"[{status:<4}] {name}: {detail}")


def _cmd_check(args: argparse.Namespace) -> int:
    report = _Report()
    try:
        cfg, raw = load_config(args.config)
    except ConfigError as exc:
        report.line("FAIL", "config", str(exc))
        print("\n1 check failed.")
        return EXIT_FAILURE
    config_path = Path(args.config or DEFAULT_CONFIG)
    if config_path.is_file():
        report.line("OK", "config", f"{config_path} (niche: {cfg.channel.niche!r})")
    else:
        report.line("WARN", "config", f"{config_path} not found: using the built-in defaults")

    try:
        schedule = parse_schedule(raw.get("schedule"))
        report.line("OK", "schedule", f"{_describe_schedule(schedule)} (UTC)")
    except ConfigError as exc:
        report.line("FAIL", "schedule", str(exc))

    _check_llm(report, cfg, live=not args.skip_gemini)
    _check_stock_providers(report, cfg)

    secrets = cfg.secrets
    youtube_values = {
        "YT_CLIENT_ID": secrets.yt_client_id,
        "YT_CLIENT_SECRET": secrets.yt_client_secret,
        "YT_REFRESH_TOKEN": secrets.yt_refresh_token,
    }
    for name, value in youtube_values.items():
        report.line("OK" if value else "FAIL", name, "set" if value else "not set (needed for uploads)")

    _check_ffmpeg(report)
    _check_assets(report, cfg)

    if args.skip_youtube:
        report.line("SKIP", "YouTube", "credential check skipped (--skip-youtube)")
    elif not all(youtube_values.values()):
        report.line("SKIP", "YouTube", "credential check skipped: YouTube secrets are missing")
    else:
        try:
            channel = uploader.YouTubeUploader(cfg).check_credentials()
        except Exception as exc:
            report.line("FAIL", "YouTube", f"{type(exc).__name__}: {exc}")
        else:
            report.line("OK", "YouTube", f"credentials work; uploads go to channel {channel!r}")

    if report.failed:
        print(f"\n{report.failed} check(s) failed.")
        return EXIT_FAILURE
    print("\nAll checks passed.")
    return EXIT_OK


WIZARD_HINT = "the setup wizard (KURULUM.bat, KURULUM.command or bash kurulum.sh) stores it for you"


def _check_llm(report: _Report, cfg: Config, *, live: bool) -> None:
    """The script writers: Gemini (free; key and, with ``live``, its models) and Claude (optional, paid)."""
    configured = list(cfg.llm.providers)
    gemini_key = (cfg.secrets.gemini_api_key or "").strip()
    claude_source = llm.describe_credentials(cfg) if "anthropic" in configured else None
    usable = [p for p in configured if (p == "gemini" and gemini_key) or (p == "anthropic" and claude_source)]
    env = LLM_KEY_ENV["gemini"]

    if "gemini" not in configured:
        report.line(
            "SKIP", "Gemini",
            f"not used: not listed in llm.providers ({env} is {'set' if gemini_key else 'not set'})",
        )
    elif gemini_key:
        report.line("OK", "Gemini", f"{env} is set (free; models: {', '.join(cfg.llm.gemini.models)})")
    elif usable:
        report.line(
            "WARN", "Gemini",
            f"{env} is not set, so scripts are written by Claude, which is paid (free key: "
            f"{gemini.KEY_PAGE_URL}; {WIZARD_HINT})",
        )
    else:
        report.line("FAIL", "Gemini", f"{env} is not set (free key: {gemini.KEY_PAGE_URL}; {WIZARD_HINT})")

    claude_env = LLM_KEY_ENV["anthropic"]
    if "anthropic" not in configured:
        state = "set" if (cfg.secrets.anthropic_api_key or "").strip() else "not set"
        report.line("SKIP", "Claude", f"not used: not listed in llm.providers (optional, paid; {claude_env} is {state})")
    elif claude_source:
        role = "used only when Gemini fails" if usable and usable[0] != "anthropic" else "writes the scripts"
        report.line("OK", "Claude", f"credentials from {claude_source} (optional, paid; {role})")
    else:
        report.line("SKIP", "Claude", f"{claude_env} is not set (optional and paid; not needed)")

    if usable:
        names = {"gemini": "Gemini (free)", "anthropic": "Claude (paid)"}
        report.line("OK", "script writer", f"uses {' first, then '.join(names[p] for p in usable)}")

    if "gemini" not in configured or not gemini_key:
        return
    if not live:
        report.line("SKIP", "Gemini API", "live check skipped (--skip-gemini)")
        return
    try:
        found = gemini.check_models(gemini_key, cfg.llm.gemini.models)
    except (gemini.GeminiAuthError, gemini.GeminiLocationError) as exc:
        report.line("FAIL", "Gemini API", str(exc))
        return
    except gemini.GeminiError as exc:
        report.line("WARN", "Gemini API", f"could not check the key and models now: {exc}")
        return
    if found.missing:
        report.line(
            "WARN" if found.available else "FAIL", "Gemini models",
            f"not offered to this key (retired or misspelt): {', '.join(found.missing)}; "
            "check llm.gemini.models in config.yaml"
            + (f" (offered, e.g.: {', '.join(_suggest_gemini_models(found.offered))})" if found.offered else ""),
        )
    if found.available:
        report.line("OK", "Gemini API", f"key works; models available: {', '.join(found.available)}")


def _suggest_gemini_models(offered: Sequence[str], limit: int = 5) -> list[str]:
    preferred = [m for m in offered if m.startswith("gemini-") and "preview" not in m and "exp" not in m]
    return (preferred or list(offered))[:limit]


# Shown when a stock footage key is missing: where to get one.
STOCK_KEY_HINTS: dict[StockProvider, str] = {
    "pixabay": "free key: https://pixabay.com/api/docs/",
    "pexels": "optional: Pexels has paused new API keys, so only an existing key can be used",
}


def _check_stock_providers(report: _Report, cfg: Config) -> None:
    """One line per stock footage provider, then which ones the runs will use (in order)."""
    configured = list(cfg.media.providers)
    for provider in [*configured, *(p for p in PROVIDER_NAMES if p not in configured)]:
        name, env = PROVIDER_NAMES[provider], STOCK_KEY_ENV[provider]
        has_key = bool((cfg.secrets.stock_api_key(provider) or "").strip())
        if provider not in configured:
            state = "set" if has_key else "not set"
            report.line("SKIP", name, f"not used: not listed in media.providers ({env} is {state})")
        elif has_key:
            report.line("OK", name, f"{env} is set")
        else:
            report.line("SKIP", name, f"{env} is not set ({STOCK_KEY_HINTS[provider]})")
    active = [PROVIDER_NAMES[p] for p in configured if (cfg.secrets.stock_api_key(p) or "").strip()]
    if active:
        report.line("OK", "stock footage", f"uses {' first, then '.join(active)}")
    elif configured:
        report.line(
            "WARN", "stock footage",
            f"no API key is set ({' or '.join(STOCK_KEY_ENV[p] for p in configured)}): "
            "videos will use generated backgrounds only",
        )
    else:
        report.line("WARN", "stock footage", "media.providers is empty: videos will use generated backgrounds only")


def _check_ffmpeg(report: _Report) -> None:
    if not ffmpeg_utils.ffmpeg_available():
        report.line("FAIL", "ffmpeg", "ffmpeg/ffprobe not found on PATH (Ubuntu: sudo apt-get install ffmpeg)")
        return
    report.line("OK", "ffmpeg", "ffmpeg and ffprobe found")
    if ffmpeg_utils.has_filter("ass"):
        report.line("OK", "ffmpeg ass filter", "libass available for burned-in captions")
    else:
        report.line("FAIL", "ffmpeg ass filter", "this ffmpeg has no 'ass' filter (built without libass)")
    if not ffmpeg_utils.has_filter("gradients"):
        report.line("WARN", "ffmpeg gradients filter", "missing: generated backgrounds use a plain colour")
    if not ffmpeg_utils.has_filter("perspective"):
        report.line(
            "WARN", "ffmpeg perspective filter",
            "missing (not a GPL build): photo scenes fall back to zoompan, whose slow zoom jitters",
        )


def _check_assets(report: _Report, cfg: Config) -> None:
    font = thumbnail.find_font(cfg)
    if font is not None:
        report.line("OK", "thumbnail font", str(font))
    else:
        report.line("WARN", "thumbnail font", "DejaVu Sans Bold not found (Ubuntu: apt-get install fonts-dejavu-core)")

    music_dir = Path(cfg.render.music_dir)
    if cfg.render.music_volume <= 0:
        report.line("OK", "music", "background music disabled (render.music_volume is 0)")
    elif not music_dir.is_dir():
        report.line("WARN", "music", f"{music_dir} does not exist: videos have no background music")
    else:
        tracks = [p for p in music_dir.iterdir() if p.is_file() and p.suffix.lower() in MUSIC_EXTENSIONS]
        if tracks:
            report.line("OK", "music", f"{len(tracks)} track(s) in {music_dir}")
        else:
            report.line("WARN", "music", f"no audio files in {music_dir}: videos have no background music")


# --------------------------------------------------------------------------- merge-history
def _cmd_merge_history(args: argparse.Namespace) -> int:
    try:
        added = history.merge_history_files(args.target, args.run_file, base=args.base)
    except OSError as exc:
        print(f"ERROR: could not update {args.target}: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    print(f"{added} new history entr{'y' if added == 1 else 'ies'} merged into {args.target}")
    return EXIT_OK


# --------------------------------------------------------------------------- entry point
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ytauto", description="Automated faceless YouTube channel: script, voice, footage, render, upload."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    run = commands.add_parser("run", help="produce one video and upload it")
    run.add_argument(
        "--format", choices=("long", "short", "auto"), default="auto",
        help="video format; 'auto' picks it from the schedule in the config (default: auto)",
    )
    run.add_argument("--dry-run", action="store_true", help="make the video but do not upload it or record it")
    run.add_argument("--config", default=None, help=f"config file (default: {DEFAULT_CONFIG})")
    run.set_defaults(handler=_cmd_run)

    check = commands.add_parser("check", help="verify secrets, ffmpeg, the Gemini key and YouTube credentials")
    check.add_argument("--config", default=None, help=f"config file (default: {DEFAULT_CONFIG})")
    check.add_argument("--skip-gemini", action="store_true", help="do not call the Gemini API")
    check.add_argument("--skip-youtube", action="store_true", help="do not call the YouTube API")
    check.set_defaults(handler=_cmd_check)

    merge = commands.add_parser(
        "merge-history",
        help="add a run's new history entries to another copy of the history file (used by the workflow)",
    )
    merge.add_argument("target", type=Path, help="history file to update (e.g. the newest one from the repository)")
    merge.add_argument("run_file", type=Path, help="history file written by the run")
    merge.add_argument(
        "--base", type=Path, default=None,
        help="the history file the run started from: only entries that are not in it are copied",
    )
    merge.set_defaults(handler=_cmd_merge_history)
    return parser


def setup_logging(verbose: bool = False) -> None:
    """INFO (or DEBUG) logging to stderr with UTC timestamps."""
    level = logging.DEBUG if verbose else logging.INFO
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(pipeline.utc_formatter())
    logging.basicConfig(level=level, handlers=[handler])  # no-op if logging is configured already
    logging.getLogger().setLevel(level)
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.DEBUG if verbose else logging.WARNING)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(args.verbose)
    handler: Callable[[argparse.Namespace], int] = args.handler
    try:
        return handler(args)
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return EXIT_INTERRUPTED


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return text.splitlines()[0] if text else type(exc).__name__


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
