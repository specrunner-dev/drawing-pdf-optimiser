"""A successful run adds one summary line to the local log."""
from __future__ import annotations

import re
from pathlib import Path

from drawing_pdf_optimiser import __version__, run_log
from drawing_pdf_optimiser.pipeline import optimise


def _log_text() -> str:
    path = run_log.log_path()
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _success_lines() -> list[str]:
    return [line for line in _log_text().splitlines() if " success " in line]


def test_successful_run_writes_one_summary_line(compressible_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    r = optimise(str(compressible_pdf), str(out), preset="good")
    assert r.success
    lines = _success_lines()
    assert len(lines) == 1
    line = lines[0]
    assert "=== " in line
    assert f"version={__version__}" in line
    assert "preset=good" in line
    assert "checks=on" in line
    assert "pages_checked=3/3" in line
    assert "ink_partly_checked_pages=0" in line
    assert "ink_check_failed_pages=0" in line
    assert r.details["ink_check_failed_pages"] == 0
    assert r.details["ink_partly_checked_pages"] == 0
    assert f"size_in={r.bytes_in}" in line
    assert f"size_out={r.bytes_out}" in line
    assert re.search(r"elapsed_s=\d+\.\d", line)
    assert f"file={Path(compressible_pdf).name}" in line
    # File name only: no folder paths in the summary line.
    assert str(compressible_pdf.parent) not in line
    assert str(run_log.log_dir()) not in line


def test_successful_run_without_checks_says_checks_off(compressible_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    r = optimise(str(compressible_pdf), str(out), preset="better", verify=False)
    assert r.success
    lines = _success_lines()
    assert len(lines) == 1
    assert "preset=better" in lines[0]
    assert "checks=off" in lines[0]
    assert "pages_checked=0/3" in lines[0]


def test_log_success_line_shape_and_file_name_only(tmp_path):
    path = run_log.log_success(
        preset="best",
        checks_on=True,
        pages_checked=26,
        pages_total=449,
        bytes_in=33_100_000,
        bytes_out=16_500_000,
        elapsed_s=12.34,
        file_name=str(tmp_path / "secret folder" / "plans.pdf"),
        version="1.1.0b1",
    )
    assert path is not None
    lines = _success_lines()
    assert len(lines) == 1
    line = lines[0]
    assert "preset=best" in line
    assert "checks=on" in line
    assert "pages_checked=26/449" in line
    assert "size_in=33100000" in line
    assert "size_out=16500000" in line
    assert "elapsed_s=12.3" in line
    assert "file=plans.pdf" in line
    assert "secret folder" not in line
    assert str(tmp_path) not in line


def test_success_lines_respect_the_size_cap(monkeypatch):
    monkeypatch.setattr(run_log, "MAX_LOG_BYTES", 4000)
    for i in range(60):
        run_log.log_success(
            preset="good",
            checks_on=True,
            pages_checked=1,
            pages_total=1,
            bytes_in=1000 + i,
            bytes_out=500,
            elapsed_s=0.1,
            file_name="plans.pdf",
            version="1.1.0b1",
        )
    size = run_log.log_path().stat().st_size
    assert size <= 4000 + 2500
    assert "pages_checked=1/1" in _log_text()


def test_file_name_is_sanitised_in_success_and_failure_lines(tmp_path):
    bad_name = "bad" + chr(0x85) + "name" + chr(0x2028) + "plans" + chr(0x01) + ".pdf"
    run_log.log_success(
        preset="good",
        checks_on=True,
        pages_checked=1,
        pages_total=1,
        bytes_in=10,
        bytes_out=5,
        elapsed_s=0.1,
        file_name=str(tmp_path / bad_name),
        version="1.1.0b1",
    )
    text = _log_text()
    assert "file=bad?name?plans?.pdf" in text
    for ch in (chr(0x85), chr(0x2028), chr(0x2029), chr(0x01)):
        assert ch not in text

    run_log.log_failure(
        "saving the finished file",
        RuntimeError("boom"),
        file_name="evil" + chr(0x2029) + "plans.pdf",
    )
    text = _log_text()
    assert chr(0x2029) not in text
    assert "file: evil?plans.pdf" in text


def test_file_name_is_capped_in_log_lines():
    run_log.log_success(
        preset="good",
        checks_on=True,
        pages_checked=1,
        pages_total=1,
        bytes_in=10,
        bytes_out=5,
        elapsed_s=0.1,
        file_name="x" * 300 + ".pdf",
        version="1.1.0b1",
    )
    line = _success_lines()[0]
    token = re.search(r"file=(\S+)", line)
    assert token is not None
    assert len(token.group(1)) == 200


def test_bad_ink_partly_count_writes_question_mark_not_dropped():
    # A count that cannot be read as an int becomes "?" so the success line is
    # still written instead of the whole line being dropped.
    for bad in ("lots", None, object(), float("nan")):
        path = run_log.log_success(
            preset="good",
            checks_on=True,
            pages_checked=3,
            pages_total=3,
            pages_ink_partly_checked=bad,
            bytes_in=100,
            bytes_out=50,
            elapsed_s=0.1,
            file_name="plans.pdf",
            version="1.1.0b1",
        )
        assert path is not None
    lines = _success_lines()
    assert len(lines) == 4
    for line in lines:
        assert "ink_partly_checked_pages=?" in line
        assert "pages_checked=3/3" in line


def test_success_line_carries_failed_count_and_bounds_elapsed_and_counts():
    # ink_check_failed_pages is on the line; NaN/inf elapsed and unbounded
    # counts become "?" instead of writing nan/inf or a huge number.
    run_log.log_success(
        preset="good",
        checks_on=True,
        pages_checked=3,
        pages_total=3,
        pages_ink_partly_checked=1,
        pages_ink_check_failed=2,
        bytes_in=100,
        bytes_out=50,
        elapsed_s=float("nan"),
        file_name="plans.pdf",
        version="1.1.0b1",
    )
    line = _success_lines()[0]
    assert "ink_check_failed_pages=2" in line
    assert "ink_partly_checked_pages=1" in line
    assert "elapsed_s=? " in line

    run_log.log_success(
        preset="good",
        checks_on=True,
        pages_checked=10**30,
        pages_total=-1,
        pages_ink_partly_checked=10**30,
        pages_ink_check_failed=float("inf"),
        bytes_in=100,
        bytes_out=50,
        elapsed_s=float("inf"),
        file_name="plans.pdf",
        version="1.1.0b1",
    )
    line = _success_lines()[1]
    assert "pages_checked=?/?" in line
    assert "ink_partly_checked_pages=?" in line
    assert "ink_check_failed_pages=?" in line
    assert "elapsed_s=? " in line
    assert "nan" not in line
    assert "inf" not in line


def test_log_success_never_raises(monkeypatch, tmp_path):
    blocker = tmp_path / "file-not-folder"
    blocker.write_text("x")
    monkeypatch.setenv("DPO_LOG_DIR", str(blocker / "sub"))
    assert (
        run_log.log_success(
            preset="good",
            checks_on=True,
            pages_checked=1,
            pages_total=1,
            bytes_in=1,
            bytes_out=1,
            elapsed_s=0.1,
            file_name="plans.pdf",
        )
        is None
    )
