"""Public copy wording and CI workflow guards for the shipped smoke tests."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EM_DASH = "\u2014"


def test_readme_uses_gui_preset_names():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "**High Quality**" in readme
    assert "**Balanced** (default)" in readme
    assert "**Smallest Size**" in readme
    assert "lossless" not in readme.lower()
    assert "no quality loss" not in readme.lower()
    assert "\n| **Good**" not in readme
    assert "\n| **Better**" not in readme
    assert "\n| **Best**" not in readme


def test_readme_size_figures_are_labelled_prototype_results():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "private beta" in readme.lower()
    assert "5 and 6 November 2026" in readme
    assert "33.1 MB" in readme
    assert "38% smaller with High Quality" in readme
    assert "48% smaller with Balanced" in readme
    assert "50% smaller with Smallest Size" in readme
    assert "23.8%" in readme
    assert "not typical or guaranteed" in readme.lower()


def test_public_copy_has_no_em_dashes():
    for rel in ("README.md", "SECURITY.md", "src/drawing_pdf_optimiser/gui.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert EM_DASH not in text, f"em dash found in {rel}"


def test_security_supported_versions():
    text = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    assert "1.1.x" in text


def test_ci_tag_guard_runs_for_every_tag():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "if: startsWith(github.ref, 'refs/tags/')" in ci
    assert 'expected="v${ver}"' in ci
    assert "a tag without the leading 'v' is not accepted" in ci


def test_ci_smoke_handles_are_touched_before_waiting():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    shipped_handle = ci.index("$null = $p.Handle")
    shipped_wait = ci.index("$p.WaitForExit(5000)")
    assert shipped_handle < shipped_wait
    locked_handle = ci.index("$null = $proc.Handle")
    locked_wait = ci.index("$proc.WaitForExit()")
    assert locked_handle < locked_wait
    assert "-Wait -PassThru" not in ci


def test_ci_locked_smoke_version_check_is_anchored():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert '"^$([regex]::Escape($expectedVer))$"' in ci
    assert 'version=(?<v>\\S+)' in ci
