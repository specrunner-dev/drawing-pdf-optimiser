"""Plain per-page reasons for pages left as the original."""
from __future__ import annotations

from pathlib import Path

import pytest

import drawing_pdf_optimiser.__main__ as cli
from drawing_pdf_optimiser import pipeline, run_log
from drawing_pdf_optimiser.pipeline import (
    OptimiseResult,
    fallback_reason_pairs,
    format_fallback_reason_lines,
)
from drawing_pdf_optimiser.visual_verify import PageVisualResult, user_fallback_reason


def _detail(page=1, reason="", **kw):
    base = {
        "page": page,
        "ok": False,
        "text_same": True,
        "px_not_explained": 0,
        "max_px_diff": 0,
        "max_disp_mm": None,
        "reason": reason,
        "skipped_render": False,
        "text_ink_lost": False,
        "text_ink_partly_checked": False,
        "text_ink_check_failed": False,
    }
    base.update(kw)
    return base


@pytest.mark.parametrize(
    "raw,plain",
    [
        ("text differs", "text changed"),
        ("render beyond 1 px tolerance", "image changed"),
        ("linework displacement 3.10 mm", "lines moved"),
        ("text ink lost", "text ink lost"),
        ("page check timed out", "page check timed out"),
        ("check worker crashed", "check worker crashed"),
        ("render failed", "render failed"),
        ("render skipped (page too large)", "page too large to check"),
        ("render size mismatch", "page size changed"),
        ("invalid check result", "page check failed"),
    ],
)
def test_user_fallback_reason_mapping(raw, plain):
    assert user_fallback_reason(_detail(reason=raw)) == plain
    assert "\u2014" not in plain


def test_ink_check_flags_take_precedence_over_internal_reason():
    # Both ink outcomes carry the internal reason "text ink lost"; the
    # user must see the real reason instead.
    failed = _detail(reason="text ink lost", text_ink_lost=True, text_ink_check_failed=True)
    assert user_fallback_reason(failed) == "text check could not finish"
    partly = _detail(reason="text ink lost", text_ink_lost=True, text_ink_partly_checked=True)
    assert user_fallback_reason(partly) == "too much text to check"
    # A genuinely lost ink result (neither flag) still reads as ink lost.
    assert user_fallback_reason(_detail(reason="text ink lost", text_ink_lost=True)) == "text ink lost"
    # Object form behaves the same.
    result = PageVisualResult(
        page=2, ok=False, text_same=True, px_not_explained=0,
        max_px_diff=0, max_disp_mm=None, reason="text ink lost",
        text_ink_lost=True, text_ink_check_failed=True,
    )
    assert user_fallback_reason(result) == "text check could not finish"
    result_partly = PageVisualResult(
        page=2, ok=False, text_same=True, px_not_explained=0,
        max_px_diff=0, max_disp_mm=None, reason="text ink lost",
        text_ink_lost=True, text_ink_partly_checked=True,
    )
    assert user_fallback_reason(result_partly) == "too much text to check"


def test_user_fallback_reason_from_object_and_flags():
    result = PageVisualResult(
        page=4, ok=False, text_same=False, px_not_explained=0,
        max_px_diff=0, max_disp_mm=None, reason="something new",
    )
    assert user_fallback_reason(result) == "text changed"
    assert user_fallback_reason(_detail(reason="", text_ink_lost=True)) == "text ink lost"
    assert user_fallback_reason(_detail(reason="", skipped_render=True)) == "render failed"
    assert user_fallback_reason(_detail(reason="")) == "page looks different"
    # Free text from a result is never passed through to the user or the log.
    assert "C:" not in user_fallback_reason(_detail(reason="C:\\secret\\x.pdf broke"))


def test_reason_lines_are_capped():
    details = [_detail(page=p, reason="text differs") for p in range(100, 125)]
    lines = format_fallback_reason_lines(details, list(range(100, 125)))
    assert len(lines) == 21
    assert "Page 100: text changed" in lines[0]
    assert "Page 119: text changed" in lines[19]
    assert "Page 120:" not in lines[20]
    assert "5 more" in lines[20]
    pairs = fallback_reason_pairs(details, [102, 100, 102])
    assert pairs == [(100, "text changed"), (102, "text changed")]


def _result(*, success=True, pages=(2, 3)):
    reasons = {2: "text differs", 3: "text ink lost"}
    return OptimiseResult(
        success=success,
        kept_original=not success,
        in_path="plans.pdf",
        out_path="plans-optimised.pdf" if success else None,
        preset="good",
        bytes_in=2_000_000,
        bytes_out=1_000_000 if success else None,
        percent_saved=50.0 if success else None,
        seconds=1.0,
        message="Done." if success else "Could not optimise this file.",
        verify_ok=success,
        fallback_pages=list(pages),
        details={
            "visual_check": [
                _detail(page=p, reason=reasons.get(p, "render failed")) for p in pages
            ]
        },
    )


def test_cli_shows_per_page_reasons_on_success(monkeypatch, capsys):
    monkeypatch.setattr(cli, "optimise", lambda *a, **k: _result())
    assert cli.main(["plans.pdf"]) == 0
    out = capsys.readouterr().out
    assert "Left as original on pages: 2, 3" in out
    assert "Page 2: text changed" in out
    assert "Page 3: text ink lost" in out
    assert "\u2014" not in out


def test_cli_shows_per_page_reasons_on_failure(monkeypatch, capsys):
    monkeypatch.setattr(cli, "optimise", lambda *a, **k: _result(success=False))
    assert cli.main(["plans.pdf"]) == 1
    err = capsys.readouterr().err
    assert "Page 2: text changed" in err
    assert "Page 3: text ink lost" in err


def test_log_success_writes_capped_fallback_reasons_file_name_only(tmp_path):
    path = run_log.log_success(
        preset="good",
        checks_on=True,
        pages_checked=25,
        pages_total=25,
        bytes_in=1000,
        bytes_out=500,
        elapsed_s=0.1,
        file_name=str(tmp_path / "secret folder" / "plans.pdf"),
        version="1.1.0b1",
        fallback_reasons=[(p, "text changed") for p in range(100, 125)],
    )
    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "fallback_reasons: page 100: text changed" in text
    assert "page 119: text changed" in text
    assert "page 120:" not in text
    assert "and 5 more" in text
    fallback_line = next(
        line for line in text.splitlines() if line.startswith("fallback_reasons:")
    )
    assert str(tmp_path) not in fallback_line
    assert "secret folder" not in fallback_line


def test_log_success_strips_unicode_format_chars(tmp_path):
    path = run_log.log_success(
        preset="good",
        checks_on=True,
        pages_checked=2,
        pages_total=2,
        bytes_in=1000,
        bytes_out=500,
        elapsed_s=0.1,
        file_name="plans.pdf",
        version="1.1.0b1",
        fallback_reasons=[(1, "text\u202e changed\u200f"), (2, "image changed")],
    )
    assert path is not None
    text = path.read_text(encoding="utf-8")
    line = next(
        item for item in text.splitlines() if item.startswith("fallback_reasons:")
    )
    assert "\u202e" not in line
    assert "\u200f" not in line
    assert "page 1: text changed" in line
    assert "page 2: image changed" in line


def test_log_success_strips_c1_control_chars(tmp_path):
    path = run_log.log_success(
        preset="good",
        checks_on=True,
        pages_checked=1,
        pages_total=1,
        bytes_in=1000,
        bytes_out=500,
        elapsed_s=0.1,
        file_name="plans.pdf",
        version="1.1.0b1",
        fallback_reasons=[(1, "text\x9b changed\x85 here")],
    )
    assert path is not None
    text = path.read_text(encoding="utf-8")
    line = next(
        item for item in text.splitlines() if item.startswith("fallback_reasons:")
    )
    assert "\x9b" not in line
    assert "\x85" not in line
    assert "page 1: text changed here" in line


def test_optimise_message_and_log_carry_reasons(compressible_pdf, tmp_path, monkeypatch):
    details = [
        PageVisualResult(
            page=1, ok=False, text_same=False, px_not_explained=0,
            max_px_diff=0, max_disp_mm=None, reason="text differs",
        ),
        PageVisualResult(
            page=2, ok=True, text_same=True, px_not_explained=0,
            max_px_diff=0, max_disp_mm=0.0, reason="",
        ),
        PageVisualResult(
            page=3, ok=True, text_same=True, px_not_explained=0,
            max_px_diff=0, max_disp_mm=0.0, reason="",
        ),
    ]

    def fake_find(ref, cand, limits, **kwargs):
        return [1], details

    monkeypatch.setattr(pipeline, "find_failing_pages", fake_find)
    out = tmp_path / "out.pdf"
    r = pipeline.optimise(str(compressible_pdf), str(out), preset="good")
    assert r.success, r.message
    assert r.fallback_pages == [1]
    assert "text changed" in r.message
    log_text = run_log.log_path().read_text(encoding="utf-8")
    assert "fallback_reasons: page 1: text changed" in log_text
    assert f"file={Path(compressible_pdf).name}" in log_text
    assert str(tmp_path) not in log_text.split("fallback_reasons:", 1)[1].splitlines()[0]
