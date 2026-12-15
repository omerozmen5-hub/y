"""Tests for ytauto.cli: schedule selection, config loading, the run/check commands, and the
consistency of config.yaml and the GitHub workflow. The pipeline and YouTube are mocked."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from ytauto import cli, gemini, pipeline, uploader
from ytauto.config import Config
from ytauto.models import Format, RunResult

REPO = Path(__file__).resolve().parents[1]
SCHEDULE: dict[int, Format] = {6: "short", 11: "long", 15: "short", 19: "long"}


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 14, hour, minute, tzinfo=timezone.utc)


# --------------------------------------------------------------------------- schedule
@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (at(6, 7), ("short", 6)),     # on time
        (at(7, 40), ("short", 6)),    # a late start still makes the 06:00 slot
        (at(10, 52), ("long", 11)),
        (at(13, 0), ("long", 11)),    # exactly between 11 and 15: the slot that has passed wins
        (at(13, 1), ("short", 15)),
        (at(17, 0), ("short", 15)),   # tie between 15 and 19
        (at(23, 30), ("long", 19)),   # 4.5 h after 19:00, 6.5 h before 06:00
        (at(1, 0), ("short", 6)),     # 5 h before 06:00, 6 h after 19:00 (across midnight)
    ],
)
def test_choose_format_nearest_slot(now: datetime, expected: tuple[str, int]) -> None:
    assert cli.choose_format(SCHEDULE, now) == expected


def test_choose_format_wraps_around_midnight() -> None:
    schedule: dict[int, Format] = {1: "short", 12: "long", 22: "long"}
    assert cli.choose_format(schedule, at(23, 50)) == ("short", 1)
    assert cli.choose_format(schedule, at(23, 20)) == ("long", 22)


def test_choose_format_converts_to_utc() -> None:
    from datetime import timedelta

    istanbul = timezone(timedelta(hours=3))
    assert cli.choose_format(SCHEDULE, datetime(2026, 12, 14, 14, 10, tzinfo=istanbul)) == ("long", 11)


def test_parse_schedule_accepts_ints_and_digit_strings() -> None:
    assert cli.parse_schedule({6: "short", "07": " Long ", "23": "short"}) == {6: "short", 7: "long", 23: "short"}


def test_parse_schedule_default_when_missing() -> None:
    assert cli.parse_schedule(None) == cli.DEFAULT_SCHEDULE


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({24: "long"}, "0 to 23"),
        ({-1: "long"}, "0 to 23"),
        ({"six": "long"}, "0 to 23"),
        ({True: "long"}, "0 to 23"),
        ({6: "medium"}, "not a format"),
        ({6: None}, "not a format"),
        ({6: "long", "06": "short"}, "twice"),
        ({}, "must map"),
        (["6: long"], "must map"),
    ],
)
def test_parse_schedule_rejects_invalid(raw: Any, message: str) -> None:
    with pytest.raises(cli.ConfigError, match=message):
        cli.parse_schedule(raw)


# --------------------------------------------------------------------------- repository files
def test_repo_config_has_every_key_with_default_values() -> None:
    raw = yaml.safe_load((REPO / "config.yaml").read_text(encoding="utf-8"))
    defaults = Config()
    assert set(Config.model_fields) - {"secrets"} <= set(raw)
    for section in ("channel", "llm", "tts", "long", "short", "render", "media"):
        assert set(type(getattr(defaults, section)).model_fields) == set(raw[section]), section
    for sub in ("gemini", "anthropic"):  # the llm section has nested provider sections
        assert set(type(getattr(defaults.llm, sub)).model_fields) == set(raw["llm"][sub]), sub
    assert raw["llm"]["providers"] == ["gemini"]  # free only; paid Claude is opt-in
    loaded = Config.load(REPO / "config.yaml").model_dump()
    expected = defaults.model_dump()
    assert loaded["channel"].pop("niche") == "mind-blowing science, space and history facts"
    expected["channel"].pop("niche")
    assert loaded == expected
    assert cli.parse_schedule(raw["schedule"]) == SCHEDULE == cli.DEFAULT_SCHEDULE


def test_workflow_cron_hours_match_the_schedule() -> None:
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "youtube.yml").read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))  # YAML 1.1 reads the key `on` as True
    hours = set()
    for entry in triggers["schedule"]:
        minute, hour, *rest = entry["cron"].split()
        assert minute == "7" and rest == ["*", "*", "*"]
        hours.add(int(hour))
    schedule = cli.parse_schedule(yaml.safe_load((REPO / "config.yaml").read_text(encoding="utf-8"))["schedule"])
    assert hours == set(schedule)
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert inputs["format"]["options"] == ["auto", "long", "short"]
    assert inputs["dry_run"]["type"] == "boolean"


# --------------------------------------------------------------------------- config loading
def write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "conf" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_load_config_resolves_paths_against_the_config_folder(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        "history_path: data/h.json\noutput_dir: /abs/out\nrender:\n  music_dir: music\n  font_file: fonts/f.ttf\n",
    )
    cfg, raw = cli.load_config(path)
    base = path.parent.absolute()
    assert cfg.history_path == base / "data" / "h.json"
    assert cfg.output_dir == Path("/abs/out")
    assert cfg.render.music_dir == base / "music"
    assert cfg.render.font_file == base / "fonts" / "f.ttf"
    assert cfg.media.cache_dir == base / ".cache" / "stock"  # the default, resolved too
    assert raw["history_path"] == "data/h.json"


def test_media_section(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIXABAY_API_KEY", "  pix-key  ")
    path = write_config(
        tmp_path, "media:\n  providers: [Pexels, ' pixabay', pexels]\n  cache_dir: /tmp/x\n  cache_ttl_hours: 0\n"
    )
    cfg, _ = cli.load_config(path)
    assert cfg.media.providers == ["pexels", "pixabay"]  # normalized, duplicates dropped, order kept
    assert cfg.media.cache_dir == Path("/tmp/x") and cfg.media.cache_ttl_hours == 0
    assert cfg.secrets.pixabay_api_key == "pix-key" and cfg.secrets.stock_api_key("pixabay") == "pix-key"
    assert Config().media.providers == ["pixabay", "pexels"]
    single, _ = cli.load_config(write_config(tmp_path, "media:\n  providers: pixabay\n"))
    assert single.media.providers == ["pixabay"]


def test_load_config_ignores_secrets_in_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PEXELS_API_KEY", "from-env")
    path = write_config(tmp_path, "secrets:\n  pexels_api_key: from-file\n")
    cfg, _ = cli.load_config(path)
    assert cfg.secrets.pexels_api_key == "from-env"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("channel: [unclosed\n", "not valid YAML"),
        ("- a\n- b\n", "YAML mapping"),
        ("llm:\n  effort: extreme\n", "llm.anthropic.effort"),  # old flat key, now Claude's
        ("llm:\n  anthropic:\n    effort: extreme\n", "llm.anthropic.effort"),
        ("llm:\n  providers: [gemini, openai]\n", "llm.providers"),
        ("llm:\n  providers: []\n", "llm.providers"),
        ("llm:\n  gemini:\n    models: []\n", "llm.gemini.models"),
        ("llm:\n  gemini:\n    models: [\"gemini/../x\"]\n", "llm.gemini.models"),
        ("llm:\n  gemini:\n    max_output_tokens: 10\n", "llm.gemini.max_output_tokens"),
        # a non-streaming answer is capped at 32768 tokens: a higher value would do nothing
        ("llm:\n  gemini:\n    max_output_tokens: 65536\n", "llm.gemini.max_output_tokens"),
        ("llm:\n  gemini:\n    max_output_tokens: 32769\n", "llm.gemini.max_output_tokens"),
        ("render:\n  crf: lots\n", "render.crf"),
        ("media:\n  providers: [pixabay, flickr]\n", "media.providers"),
        ("media:\n  cache_ttl_hours: -1\n", "media.cache_ttl_hours"),
    ],
)
def test_load_config_errors(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(cli.ConfigError, match=message):
        cli.load_config(write_config(tmp_path, text))


def test_load_config_accepts_the_old_flat_llm_section(tmp_path: Path) -> None:
    # config.yaml of an existing user, from when Claude was the only script writer.
    old = "llm:\n  model: \"claude-old-model\"\n  effort: \"medium\"\n  max_tokens: 16000\n"
    cfg, _ = cli.load_config(write_config(tmp_path, old))
    assert cfg.llm.providers == ["gemini"]  # the old Claude settings do not opt into paid Claude
    assert cfg.llm.gemini.models == ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"]
    assert (cfg.llm.anthropic.model, cfg.llm.anthropic.effort, cfg.llm.anthropic.max_tokens) == (
        "claude-old-model", "medium", 16000,
    )
    mixed = "llm:\n  model: flat\n  effort: low\n  anthropic:\n    model: nested\n"
    cfg, _ = cli.load_config(write_config(tmp_path, mixed))
    assert (cfg.llm.anthropic.model, cfg.llm.anthropic.effort) == ("nested", "low")  # the section wins


def test_load_config_llm_providers_and_gemini_models_are_normalized(tmp_path: Path) -> None:
    text = "llm:\n  providers: Gemini\n  gemini:\n    models: [\" models/gemini-3.8-flash \", gemini-3.8-flash]\n"
    cfg, _ = cli.load_config(write_config(tmp_path, text))
    assert cfg.llm.providers == ["gemini"]
    assert cfg.llm.gemini.models == ["gemini-3.8-flash"]


def test_secrets_read_the_gemini_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "  gemini-from-env  ")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg, _ = cli.load_config(write_config(tmp_path, ""))
    assert cfg.secrets.gemini_api_key == "gemini-from-env"
    assert cfg.secrets.llm_api_key("gemini") == "gemini-from-env"
    assert cfg.secrets.anthropic_api_key is None


def test_load_config_explicit_missing_file_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(cli.ConfigError, match="not found"):
        cli.load_config(tmp_path / "nope.yaml")


def test_load_config_missing_default_uses_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    cfg, raw = cli.load_config(None)
    assert raw == {} and cfg.channel.niche == Config().channel.niche


# --------------------------------------------------------------------------- run command
@pytest.fixture
def gh_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    output, summary = tmp_path / "gh_output", tmp_path / "gh_summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    return output, summary


def gh_outputs(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines())


def test_run_auto_picks_the_format_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    gh_files: tuple[Path, Path],
) -> None:
    config = write_config(tmp_path, "schedule:\n  6: short\n  11: long\n")
    monkeypatch.setattr(cli, "_utcnow", lambda: at(10, 58))
    calls: list[dict[str, Any]] = []

    def fake_run(fmt: Format, cfg: Config, dry_run: bool = False, workdir_root: Path | None = None) -> RunResult:
        calls.append({"fmt": fmt, "dry_run": dry_run, "output_dir": cfg.output_dir})
        return RunResult(run_id="20261214-105800-long", format=fmt, title="Why | Pipes Matter", topic="pipes",
                         video_path=tmp_path / "v.mp4", duration=421.5, dry_run=dry_run)

    monkeypatch.setattr(pipeline, "run", fake_run)

    code = cli.main(["run", "--format", "auto", "--dry-run", "--config", str(config)])

    assert code == cli.EXIT_OK
    assert calls == [{"fmt": "long", "dry_run": True, "output_dir": config.parent.absolute() / "output"}]
    out, err = capsys.readouterr()
    assert "chose 'long'" in err and "11:00 UTC" in err
    printed = RunResult.model_validate_json(out)  # stdout is exactly the RunResult JSON
    assert printed.format == "long" and printed.dry_run
    outputs = gh_outputs(gh_files[0])
    assert outputs["status"] == "dry_run" and outputs["format"] == "long" and outputs["url"] == ""
    assert outputs["title"] == "Why | Pipes Matter" and outputs["dry_run"] == "true"
    summary = gh_files[1].read_text(encoding="utf-8")
    assert "Dry run finished" in summary and "Why \\| Pipes Matter" in summary and "7:01" in summary


def test_run_explicit_format_uploaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    gh_files: tuple[Path, Path],
) -> None:
    config = write_config(tmp_path, "schedule:\n  6: long\n")
    url = "https://youtube.com/shorts/abc"

    def fake_run(fmt: Format, cfg: Config, dry_run: bool = False, workdir_root: Path | None = None) -> RunResult:
        return RunResult(run_id="r", format=fmt, title="T #Shorts", topic="t", video_id="abc", url=url)

    monkeypatch.setattr(pipeline, "run", fake_run)
    assert cli.main(["run", "--format", "short", "--config", str(config)]) == cli.EXIT_OK
    assert json.loads(capsys.readouterr().out)["url"] == url
    outputs = gh_outputs(gh_files[0])
    assert outputs["status"] == "uploaded" and outputs["url"] == url and outputs["video_id"] == "abc"
    assert "Video uploaded" in gh_files[1].read_text(encoding="utf-8")


@pytest.mark.parametrize("on_github", [True, False])
def test_run_reports_a_paid_script_writer_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    gh_files: tuple[Path, Path], on_github: bool,
) -> None:
    if on_github:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    else:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    config = write_config(tmp_path, "")

    def fake_run(fmt: Format, cfg: Config, dry_run: bool = False, workdir_root: Path | None = None) -> RunResult:
        return RunResult(run_id="r", format=fmt, title="T", topic="t", video_id="abc", url="https://youtu.be/abc",
                         script_writer="Claude (claude-opus-5-5), PAID", script_paid=True)

    monkeypatch.setattr(pipeline, "run", fake_run)
    assert cli.main(["run", "--format", "long", "--config", str(config)]) == cli.EXIT_OK
    out, err = capsys.readouterr()
    assert RunResult.model_validate_json(out).script_paid  # stdout stays exactly the JSON
    prefix = "::warning title=Paid script::" if on_github else "WARNING: "
    assert f"{prefix}The script was written by Claude (claude-opus-5-5), PAID, which costs money." in err
    assert "remove 'anthropic' from llm.providers" in err
    outputs = gh_outputs(gh_files[0])
    assert outputs["script_paid"] == "true" and outputs["script_writer"] == "Claude (claude-opus-5-5), PAID"
    summary = gh_files[1].read_text(encoding="utf-8")
    assert "| Script written by | Claude (claude-opus-5-5), PAID |" in summary
    assert "> [!WARNING]" in summary and "which costs money" in summary


def test_run_with_a_free_script_writer_has_no_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    gh_files: tuple[Path, Path],
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    def fake_run(fmt: Format, cfg: Config, dry_run: bool = False, workdir_root: Path | None = None) -> RunResult:
        return RunResult(run_id="r", format=fmt, title="T", topic="t", script_writer="Gemini (gemini-4-hydrogen), free")

    monkeypatch.setattr(pipeline, "run", fake_run)
    assert cli.main(["run", "--format", "short", "--dry-run", "--config", str(write_config(tmp_path, ""))]) == 0
    assert "warning" not in capsys.readouterr().err.lower()
    assert gh_outputs(gh_files[0])["script_paid"] == "false"
    summary = gh_files[1].read_text(encoding="utf-8")
    assert "| Script written by | Gemini (gemini-4-hydrogen), free |" in summary and "WARNING" not in summary


def test_run_failure_exit_code_and_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    gh_files: tuple[Path, Path],
) -> None:
    config = write_config(tmp_path, "")

    def failing_run(*args: Any, **kwargs: Any) -> RunResult:
        raise uploader.QuotaExceeded("The YouTube Data API daily quota is used up.\nmore detail")

    monkeypatch.setattr(pipeline, "run", failing_run)
    assert cli.main(["run", "--format", "long", "--config", str(config)]) == cli.EXIT_FAILURE
    out, err = capsys.readouterr()
    assert out == ""
    assert "ERROR: the long run failed: QuotaExceeded: The YouTube Data API daily quota is used up." in err
    assert gh_outputs(gh_files[0])["status"] == "failed"
    summary = gh_files[1].read_text(encoding="utf-8")
    assert "long run failed" in summary and "QuotaExceeded" in summary and "more detail" in summary


def test_run_invalid_schedule_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    config = write_config(tmp_path, "schedule:\n  25: long\n")
    monkeypatch.setattr(pipeline, "run", lambda *a, **k: pytest.fail("must not run"))
    assert cli.main(["run", "--config", str(config)]) == cli.EXIT_CONFIG
    assert "schedule hour 25" in capsys.readouterr().err


def test_usage_errors_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        cli.main(["run", "--format", "medium"])
    assert info.value.code == 2
    with pytest.raises(SystemExit) as info:
        cli.main([])
    assert info.value.code == 2


# --------------------------------------------------------------------------- check command
CREDENTIAL_ENV = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "PIXABAY_API_KEY", "PEXELS_API_KEY",
    "YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN", "GEMINI_API_KEY",
)


class FakeModelCheck:
    """Stands in for gemini.check_models (the live models.list call of `ytauto check`)."""

    def __init__(self, result: gemini.ModelCheck | Exception | None = None) -> None:
        self.result = result
        self.calls: list[tuple[str, list[str]]] = []

    def __call__(self, api_key: str, models: Any, **kwargs: Any) -> gemini.ModelCheck:
        self.calls.append((api_key, list(models)))
        if isinstance(self.result, Exception):
            raise self.result
        if self.result is None:
            return gemini.ModelCheck(available=list(models), missing=[], offered=list(models))
        return self.result


_REAL_CHECK_MODELS = gemini.check_models


@pytest.fixture
def clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeModelCheck:
    for name in CREDENTIAL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path / "no-anthropic-profile"))
    fake = FakeModelCheck()  # `check` never calls the real Gemini API in tests
    monkeypatch.setattr(gemini, "check_models", fake)
    return fake


def test_check_reports_missing_secrets(
    tmp_path: Path, clean_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_config(tmp_path, "schedule:\n  6: short\n")
    monkeypatch.setattr(uploader, "YouTubeUploader", lambda cfg: pytest.fail("no API call without secrets"))
    assert cli.main(["check", "--config", str(config)]) == cli.EXIT_FAILURE
    out = capsys.readouterr().out
    assert (
        "[FAIL] Gemini: GEMINI_API_KEY is not set (free key: https://aistudio.google.com/apikey; the setup "
        "wizard (KURULUM.bat, KURULUM.command or bash kurulum.sh) stores it for you)"
    ) in out
    assert (
        "[SKIP] Claude: not used: not listed in llm.providers (optional, paid; ANTHROPIC_API_KEY is not set)"
    ) in out
    assert "[FAIL] Claude" not in out and "Gemini API" not in out  # no live check without a key
    assert "[SKIP] Pixabay: PIXABAY_API_KEY is not set (free key: https://pixabay.com/api/docs/)" in out
    assert "[SKIP] Pexels: PEXELS_API_KEY is not set (optional: Pexels has paused new API keys" in out
    assert (
        "[WARN] stock footage: no API key is set (PIXABAY_API_KEY or PEXELS_API_KEY): "
        "videos will use generated backgrounds only"
    ) in out
    assert "[FAIL] YT_REFRESH_TOKEN: not set" in out
    assert "[SKIP] YouTube" in out
    assert "[OK  ] schedule: 06:00 short (UTC)" in out
    assert "check(s) failed" in out


def test_check_all_good(
    tmp_path: Path, clean_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    for name in CREDENTIAL_ENV[3:]:
        monkeypatch.setenv(name, f"value-{name}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-secret-value")
    music = tmp_path / "conf" / "music"
    music.mkdir(parents=True)
    (music / "calm.mp3").write_bytes(b"x")
    # Claude only when it is listed (opt-in, paid).
    config = write_config(tmp_path, "render:\n  music_dir: music\nllm:\n  providers: [gemini, anthropic]\n")

    class FakeUploader:
        def __init__(self, cfg: Config) -> None:
            assert cfg.secrets.yt_refresh_token == "value-YT_REFRESH_TOKEN"

        def check_credentials(self) -> str:
            return "My Channel"

    monkeypatch.setattr(uploader, "YouTubeUploader", FakeUploader)
    monkeypatch.setattr(cli.ffmpeg_utils, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(cli.ffmpeg_utils, "has_filter", lambda name: True)
    code = cli.main(["check", "--config", str(config)])
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK, out
    assert (
        "[OK  ] Gemini: GEMINI_API_KEY is set (free; models: gemini-4-hydrogen, gemini-3.8-flash, "
        "gemini-3.5-flash-lite)"
    ) in out
    assert "[OK  ] Claude: credentials from ANTHROPIC_API_KEY (optional, paid; used only when Gemini fails)" in out
    assert "[OK  ] script writer: uses Gemini (free) first, then Claude (paid)" in out
    assert (
        "[OK  ] Gemini API: key works; models available: gemini-4-hydrogen, gemini-3.8-flash, gemini-3.5-flash-lite"
    ) in out
    assert "gemini-secret-value" not in out and "sk-test" not in out
    assert "[OK  ] Pixabay: PIXABAY_API_KEY is set" in out and "[OK  ] Pexels: PEXELS_API_KEY is set" in out
    assert "[OK  ] stock footage: uses Pixabay first, then Pexels" in out
    assert "value-PIXABAY_API_KEY" not in out and "value-PEXELS_API_KEY" not in out  # keys are never printed
    assert "[OK  ] YouTube: credentials work; uploads go to channel 'My Channel'" in out
    assert "[OK  ] music: 1 track(s)" in out
    assert "All checks passed." in out


def test_check_youtube_and_ffmpeg_failures(
    tmp_path: Path, clean_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    for name in CREDENTIAL_ENV:
        monkeypatch.setenv(name, "x")
    config = write_config(tmp_path, "")

    class RejectingUploader:
        def __init__(self, cfg: Config) -> None:
            pass

        def check_credentials(self) -> str:
            raise uploader.AuthError("Google rejected the YouTube refresh token (invalid_grant)")

    monkeypatch.setattr(uploader, "YouTubeUploader", RejectingUploader)
    monkeypatch.setattr(cli.ffmpeg_utils, "has_filter", lambda name: name != "ass")
    monkeypatch.setattr(cli.ffmpeg_utils, "ffmpeg_available", lambda: True)
    assert cli.main(["check", "--config", str(config)]) == cli.EXIT_FAILURE
    out = capsys.readouterr().out
    assert "[FAIL] YouTube: AuthError: Google rejected the YouTube refresh token (invalid_grant)" in out
    assert "[FAIL] ffmpeg ass filter" in out
    assert "[WARN] ffmpeg perspective filter" not in out


def test_check_warns_about_missing_perspective_filter(
    tmp_path: Path, clean_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli.ffmpeg_utils, "has_filter", lambda name: name != "perspective")
    monkeypatch.setattr(cli.ffmpeg_utils, "ffmpeg_available", lambda: True)
    cli.main(["check", "--skip-youtube", "--config", str(write_config(tmp_path, ""))])
    out = capsys.readouterr().out
    assert "[WARN] ffmpeg perspective filter: missing (not a GPL build)" in out
    assert "[OK  ] ffmpeg ass filter" in out


def test_check_claude_only_warns_that_gemini_would_be_free(
    tmp_path: Path, clean_env: FakeModelCheck, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    # The default config does not use Claude at all: without a Gemini key nothing can write.
    assert cli.main(["check", "--skip-youtube", "--config", str(write_config(tmp_path, ""))]) == cli.EXIT_FAILURE
    out = capsys.readouterr().out
    assert "[FAIL] Gemini: GEMINI_API_KEY is not set" in out
    assert "[SKIP] Claude: not used: not listed in llm.providers (optional, paid; ANTHROPIC_API_KEY is set)" in out
    assert "script writer" not in out
    config = write_config(tmp_path, "llm:\n  providers: [gemini, anthropic]\n")
    cli.main(["check", "--skip-youtube", "--config", str(config)])
    out = capsys.readouterr().out
    assert "[WARN] Gemini: GEMINI_API_KEY is not set, so scripts are written by Claude, which is paid" in out
    assert "[OK  ] Claude: credentials from ANTHROPIC_API_KEY (optional, paid; writes the scripts)" in out
    assert "[OK  ] script writer: uses Claude (paid)" in out
    assert "[FAIL] Gemini" not in out and "[FAIL] Claude" not in out
    assert clean_env.calls == []


def test_check_providers_not_listed_are_skipped(
    tmp_path: Path, clean_env: FakeModelCheck, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "g-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    cli.main(["check", "--skip-youtube", "--config", str(write_config(tmp_path, "llm:\n  providers: [gemini]\n"))])
    out = capsys.readouterr().out
    assert "[SKIP] Claude: not used: not listed in llm.providers (optional, paid; ANTHROPIC_API_KEY is set)" in out
    assert "[OK  ] script writer: uses Gemini (free)\n" in out
    assert clean_env.calls == [("g-key", ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"])]


def test_check_live_gemini_check_can_be_skipped(
    tmp_path: Path, clean_env: FakeModelCheck, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "g-key")
    cli.main(["check", "--skip-gemini", "--skip-youtube", "--config", str(write_config(tmp_path, ""))])
    out = capsys.readouterr().out
    assert "[SKIP] Gemini API: live check skipped (--skip-gemini)" in out
    assert clean_env.calls == []


@pytest.mark.parametrize(
    ("result", "expected", "code"),
    [
        (
            gemini.ModelCheck(
                available=["gemini-4-hydrogen", "gemini-3.5-flash-lite"], missing=["gemini-3.8-flash"],
                offered=["gemini-4-hydrogen", "gemini-3.5-flash-lite", "gemma-4-31b-it"],
            ),
            [
                "[WARN] Gemini models: not offered to this key (retired or misspelt): gemini-3.8-flash; check "
                "llm.gemini.models in config.yaml (offered, e.g.: gemini-4-hydrogen, gemini-3.5-flash-lite)",
                "[OK  ] Gemini API: key works; models available: gemini-4-hydrogen, gemini-3.5-flash-lite",
            ],
            cli.EXIT_OK,
        ),
        (
            gemini.ModelCheck(available=[], missing=["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"],
                              offered=["gemini-9-flash"]),
            ["[FAIL] Gemini models: not offered to this key (retired or misspelt): gemini-4-hydrogen, "
             "gemini-3.8-flash, gemini-3.5-flash-lite; check llm.gemini.models in config.yaml (offered, e.g.: "
             "gemini-9-flash)"],
            cli.EXIT_FAILURE,
        ),
        (
            gemini.GeminiAuthError("Google rejected the Gemini API key (HTTP 400 INVALID_ARGUMENT: API key not "
                                   "valid). Create a new free key at https://aistudio.google.com/apikey"),
            ["[FAIL] Gemini API: Google rejected the Gemini API key (HTTP 400 INVALID_ARGUMENT: API key not valid). "
             "Create a new free key at https://aistudio.google.com/apikey"],
            cli.EXIT_FAILURE,
        ),
        (
            gemini.GeminiError("could not reach the Gemini API (ConnectionError: reset)"),
            ["[WARN] Gemini API: could not check the key and models now: could not reach the Gemini API "
             "(ConnectionError: reset)"],
            cli.EXIT_OK,
        ),
    ],
)
def test_check_live_gemini_results(
    tmp_path: Path, clean_env: FakeModelCheck, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    result: Any, expected: list[str], code: int,
) -> None:
    clean_env.result = result
    monkeypatch.setenv("GEMINI_API_KEY", "g-key")
    monkeypatch.setattr(cli.ffmpeg_utils, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(cli.ffmpeg_utils, "has_filter", lambda name: True)
    monkeypatch.setattr(cli.thumbnail, "find_font", lambda cfg: Path("/fonts/DejaVuSans-Bold.ttf"))
    for name in ("YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN"):
        monkeypatch.setenv(name, "x")
    assert cli.main(["check", "--skip-youtube", "--config", str(write_config(tmp_path, ""))]) == code
    out = capsys.readouterr().out
    for line in expected:
        assert line in out


def test_check_live_gemini_check_with_real_http_code(
    tmp_path: Path, clean_env: FakeModelCheck, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """The real gemini.check_models against a fake HTTP session: an invalid key is a [FAIL] with the fix."""
    from gemini_fakes import API_KEY_INVALID, FakeSession, make_response

    session = FakeSession([make_response(400, API_KEY_INVALID)])
    monkeypatch.setattr(gemini.requests, "Session", lambda: session)
    monkeypatch.setattr(gemini, "check_models", _REAL_CHECK_MODELS)
    monkeypatch.setenv("GEMINI_API_KEY", "AQ.not-a-real-key-123456")
    assert cli.main(["check", "--skip-youtube", "--config", str(write_config(tmp_path, ""))]) == cli.EXIT_FAILURE
    out = capsys.readouterr().out
    assert "[FAIL] Gemini API: Google rejected the Gemini API key (HTTP 400 INVALID_ARGUMENT: API key not valid." in out
    assert "https://aistudio.google.com/apikey" in out and "Do not enable billing" in out
    assert "AQ.not-a-real-key-123456" not in out
    assert session.calls[0]["headers"] == {"x-goog-api-key": "AQ.not-a-real-key-123456"}


PEXELS_NOT_SET = (
    "[SKIP] Pexels: PEXELS_API_KEY is not set (optional: Pexels has paused new API keys, "
    "so only an existing key can be used)"
)


@pytest.mark.parametrize(
    ("config_text", "env", "expected"),
    [
        ("", {"PIXABAY_API_KEY": "k"}, [
            "[OK  ] Pixabay: PIXABAY_API_KEY is set",
            PEXELS_NOT_SET,
            "[OK  ] stock footage: uses Pixabay",
        ]),
        ("", {"PEXELS_API_KEY": "k"}, [
            "[SKIP] Pixabay: PIXABAY_API_KEY is not set (free key: https://pixabay.com/api/docs/)",
            "[OK  ] Pexels: PEXELS_API_KEY is set",
            "[OK  ] stock footage: uses Pexels",
        ]),
        ("media:\n  providers: [pexels, pixabay]\n", {"PIXABAY_API_KEY": "k", "PEXELS_API_KEY": "k"}, [
            "[OK  ] Pexels: PEXELS_API_KEY is set",
            "[OK  ] Pixabay: PIXABAY_API_KEY is set",
            "[OK  ] stock footage: uses Pexels first, then Pixabay",
        ]),
        ("media:\n  providers: [pexels]\n", {"PIXABAY_API_KEY": "k"}, [
            PEXELS_NOT_SET,
            "[SKIP] Pixabay: not used: not listed in media.providers (PIXABAY_API_KEY is set)",
            "[WARN] stock footage: no API key is set (PEXELS_API_KEY): videos will use generated backgrounds only",
        ]),
        ("media:\n  providers: []\n", {"PIXABAY_API_KEY": "k"}, [
            "[WARN] stock footage: media.providers is empty: videos will use generated backgrounds only",
        ]),
    ],
)
def test_check_reports_stock_providers(
    tmp_path: Path, clean_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    config_text: str, env: dict[str, str], expected: list[str],
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(cli.ffmpeg_utils, "has_filter", lambda name: True)
    monkeypatch.setattr(cli.ffmpeg_utils, "ffmpeg_available", lambda: True)
    cli.main(["check", "--skip-youtube", "--config", str(write_config(tmp_path, config_text))])
    lines = capsys.readouterr().out.splitlines()
    stock = [line for line in lines if line[7:].startswith(("Pixabay:", "Pexels:", "stock footage:"))]
    assert stock[-len(expected):] == expected
    if len(expected) == 1:
        assert len(stock) == 3


def test_check_skip_youtube(
    tmp_path: Path, clean_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    for name in CREDENTIAL_ENV:
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr(uploader, "YouTubeUploader", lambda cfg: pytest.fail("--skip-youtube must not call YouTube"))
    cli.main(["check", "--skip-youtube", "--config", str(write_config(tmp_path, ""))])
    assert "[SKIP] YouTube: credential check skipped (--skip-youtube)" in capsys.readouterr().out


# --------------------------------------------------------------------------- python -m ytauto
def test_module_entry_point(tmp_path: Path) -> None:
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}
    proc = subprocess.run(
        [sys.executable, "-m", "ytauto", "--version"], capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().startswith("ytauto ")
    proc = subprocess.run(
        [sys.executable, "-m", "ytauto", "run", "--format", "long", "--config", str(tmp_path / "missing.yaml")],
        capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60, check=False,
    )
    assert proc.returncode == cli.EXIT_CONFIG
    assert "config file" in proc.stderr and "not found" in proc.stderr


def test_merge_history_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def write(path: Path, ids: list[str]) -> None:
        path.write_text(json.dumps({"version": 1, "entries": [{"run_id": i, "topic": i} for i in ids]}), "utf-8")

    target, run, base = tmp_path / "target.json", tmp_path / "run.json", tmp_path / "base.json"
    write(base, ["old"])
    write(run, ["old", "b"])
    write(target, ["old", "a"])
    assert cli.main(["merge-history", str(target), str(run), "--base", str(base)]) == cli.EXIT_OK
    assert "1 new history entry merged" in capsys.readouterr().out
    assert [e["run_id"] for e in json.loads(target.read_text("utf-8"))["entries"]] == ["old", "a", "b"]
    assert cli.main(["merge-history", str(target), str(run)]) == cli.EXIT_OK
    assert "0 new history entries merged" in capsys.readouterr().out


def test_merge_history_command_reports_write_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any, **kwargs: Any) -> int:
        raise PermissionError("read-only file system")

    monkeypatch.setattr(cli.history, "merge_history_files", fail)
    assert cli.main(["merge-history", str(tmp_path / "t.json"), str(tmp_path / "r.json")]) == cli.EXIT_FAILURE
    assert "could not update" in capsys.readouterr().err
