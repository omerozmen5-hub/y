"""README.md stays in step with the code it documents.

The README is the user's manual (Turkish). These checks make sure that the secret names,
the setup wizard's questions and the runtime error messages it quotes still exist in the
code, that the cost story matches the default configuration (Gemini, free; Claude only as
an optional, paid extra) and that version pins agree with requirements.txt.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from ytauto.config import LLM_KEY_ENV, MAX_GEMINI_OUTPUT_TOKENS, STOCK_KEY_ENV, Config
from ytauto.gemini import GENERATE_DEADLINE_SECONDS

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
WIZARD = ROOT / "scripts" / "kurulum.py"
WORKFLOW = ROOT / ".github" / "workflows" / "youtube.yml"
SRC = ROOT / "src" / "ytauto"


def readme() -> str:
    return README.read_text(encoding="utf-8")


def flat(text: str) -> str:
    """``text`` with every run of whitespace as one space (the README wraps its lines)."""
    return " ".join(text.split())


def wizard_source() -> str:
    return WIZARD.read_text(encoding="utf-8")


def runtime_source() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(SRC.glob("*.py")))


def workflow_secrets() -> set[str]:
    data: Any = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    names: set[str] = set()
    for step in data["jobs"]["video"]["steps"]:
        for value in (step.get("env") or {}).values():
            names.update(re.findall(r"secrets\.([A-Z0-9_]+)", str(value)))
    return names


def secret_table_rows() -> dict[str, str]:
    """``{secret: 'Gerekli mi?' cell}`` from the manual-setup secrets table."""
    rows: dict[str, str] = {}
    for line in readme().splitlines():
        m = re.match(r"\s*\|\s*`([A-Z0-9_]+)`\s*\|([^|]*)\|", line)
        if m:
            rows[m.group(1)] = m.group(2).strip()
    return rows


def test_every_workflow_secret_is_in_the_readme_secret_table() -> None:
    rows = secret_table_rows()
    assert workflow_secrets() <= set(rows), sorted(workflow_secrets() - set(rows))
    assert set(LLM_KEY_ENV.values()) | set(STOCK_KEY_ENV.values()) <= set(rows)


def test_readme_says_gemini_is_required_and_claude_is_optional_and_paid() -> None:
    rows = secret_table_rows()
    assert rows["GEMINI_API_KEY"].startswith("Evet")
    claude = rows["ANTHROPIC_API_KEY"].lower()
    assert claude.startswith("hayır") and "ücretli" in claude
    text = readme()
    assert "gh secret set GEMINI_API_KEY" in text
    assert "gh secret set ANTHROPIC_API_KEY" not in text


def test_wizard_asks_for_gemini_and_never_for_the_paid_claude_key() -> None:
    wizard = wizard_source()
    assert 'GEMINI_SECRET = "GEMINI_API_KEY"' in wizard
    names = re.search(r"^SECRET_NAMES = \(([^)]*)\)", wizard, re.MULTILINE)
    assert names is not None
    assert "GEMINI_SECRET" in names.group(1)
    assert "ANTHROPIC" not in names.group(1)


def test_default_config_is_free() -> None:
    """The README's "0 $" promise: Gemini alone; Claude (paid) only when the user lists it."""
    cfg = Config.load(str(ROOT / "config.yaml"))
    assert cfg.llm.providers == ["gemini"]
    assert flat("(varsayılan `[\"gemini\"]`: yalnızca ücretsiz Gemini)") in flat(readme())
    for model in cfg.llm.gemini.models:
        assert f"`{model}`" in readme()
    assert "## Maliyet: varsayılan ayarlarla 0 $" in readme()


@pytest.mark.parametrize(
    "quote",
    [
        # questions and messages of the setup wizard (scripts/kurulum.py)
        "Panodaki bu anahtar kullanılsın mı?",
        "Daha önce kurduğunuz repo bulundu: ",
        "Güncellensin mi?",
        "Otomatik YouTube kanalı (ytauto)",
        "GitHub'daki repo zaten bu sürümde.",
        "config.yaml GitHub'da hiç değiştirilmemiş; yeni sürümdeki kullanılıyor.",
        "config.yaml karşılaştırılamadı; GitHub'daki hâli olduğu gibi korundu.",
        "Anahtar doğru, ama Google bu hesaba ücretsiz kullanım hakkı vermiyor",
        "Google, Gemini API'yi şu an bağlandığınız yerden kullandırmıyor",
        "Anahtar doğrulanamadı. Yine de kaydedilsin mi?",
        "Anahtar girilmedi (panoda da bu türde bir anahtar yok).",
        "Elinizde eski bir Pexels API anahtarı var mı?",
        "Deneme videosu üretilsin mi?",
        "MALİYET: Bu kurulumla aylık ücret 0",
        "MALİYET: Ücret çıkabilir",
        "Ücretli Claude anahtarı GitHub'dan silinsin mi?",
        "Deneme videosu üretildi ama senaryosunu Gemini değil, ÜCRETLİ Claude yazdı",
        "Bu, başka bir hizmetin anahtarı (ör. Gemini anahtarı)",
        "https://aistudio.google.com/apikey",
    ],
)
def test_wizard_texts_quoted_in_the_readme_exist(quote: str) -> None:
    assert flat(quote) in flat(readme())
    assert quote in wizard_source()


@pytest.mark.parametrize(
    "quote",
    [
        # runtime error messages and log lines (src/ytauto)
        "No API key for writing the scripts is set",
        "Google rejected the Gemini API key",
        "Gemini's free daily quota is used up for every configured model",
        "Google refused the Gemini request",
        "No Gemini model could write the script",
        "Google gives this Gemini key no free quota for any configured model",
        "no free quota at all ('limit: 0')",
        "contains characters that cannot be part of a key",
        "model not found",
        "server error",
        "no answer within",
        "could not reach the Gemini API",
        "still rate limited",
        "quota or capacity exhausted",
        "request rejected",
        "the answer was blocked",
        "the answer was cut off",
        "Gemini did not finish the script within",
        "This answer was written by",
        "Paid script",
        "Script written by",
        "not used: not listed in llm.providers",
        "Every script writer failed",
        "edge-tts failed for scene",
        "their timings were interpolated",
        "is not set (optional and paid; not needed)",
        "key works; models available: ",
        "--skip-gemini",
    ],
)
def test_runtime_texts_quoted_in_the_readme_exist(quote: str) -> None:
    assert flat(quote) in flat(readme())
    assert quote in runtime_source()


def test_wizard_step_count_matches_the_readme() -> None:
    total = re.search(r"^TOTAL_STEPS = (\d+)$", wizard_source(), re.MULTILINE)
    assert total is not None
    assert f"Sonra {total.group(1)} adımı sırayla yürütür." in readme()


def test_edge_tts_pin_in_the_readme_matches_requirements() -> None:
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    pin = re.search(r"^edge-tts(\S+)$", requirements, re.MULTILINE)
    assert pin is not None
    assert f"`edge-tts{pin.group(1)}`" in readme()


def test_numbers_in_the_readme_match_the_code() -> None:
    """The script time limit and the output token bound the README states."""
    text = flat(readme())
    minutes = round(GENERATE_DEADLINE_SECONDS / 60)
    assert f"Gemini did not finish the script within {minutes} minutes" in text
    assert f"en fazla {minutes} dakika" in text
    assert f"1024 ile {MAX_GEMINI_OUTPUT_TOKENS} arası" in text
    assert "65536" not in text  # a non-streaming answer is capped at 32768 tokens


def test_readme_states_the_edge_tts_breakage_correctly() -> None:
    """Versions before 7.3.0 stopped working; ytauto uses 7.4.2 or newer."""
    text = flat(readme())
    assert "7.3.0'dan eski sürümleri" in text
    assert "yalnızca **edge-tts 7.4.2 ve sonrası** çalışır" not in text
