"""User-facing kept-original lines always include a plain reason."""
from __future__ import annotations

from pathlib import Path

import pikepdf
import pytest

from drawing_pdf_optimiser import pipeline
from drawing_pdf_optimiser.errors import (
    _generic_message,
    format_kept_original_result,
    kept_original_reason,
    user_message,
    while_step_message,
)
from drawing_pdf_optimiser.pipeline import OptimiseResult

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "drawing_pdf_optimiser"


def _kept_original_sites() -> list[tuple[str, int]]:
    sites: list[tuple[str, int]] = []
    for path in SRC.rglob("*.py"):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "kept original" in line.lower():
                rel = path.relative_to(ROOT).as_posix()
                sites.append((rel, lineno))
    return sites


def test_only_formatters_emit_kept_original_literal():
    allowed = {
        "src/drawing_pdf_optimiser/errors.py",
    }
    for rel, lineno in _kept_original_sites():
        assert rel in allowed, f"unexpected 'kept original' at {rel}:{lineno}"


def test_format_kept_original_never_ends_without_reason():
    bare = OptimiseResult(
        success=False,
        kept_original=True,
        in_path="x.pdf",
        out_path=None,
        preset="good",
        bytes_in=1,
        bytes_out=None,
        percent_saved=None,
        seconds=0.0,
        message="",
        verify_ok=False,
    )
    line = format_kept_original_result("x.pdf", bare)
    assert line.startswith("x.pdf: kept original. ")
    assert len(line.split("kept original.", 1)[1].strip()) > 10


def test_not_smaller_message_has_no_step_prefix():
    r = OptimiseResult(
        success=False,
        kept_original=True,
        in_path="plans.pdf",
        out_path=None,
        preset="good",
        bytes_in=1000,
        bytes_out=1000,
        percent_saved=None,
        seconds=1.0,
        message=(
            "The optimised file is not smaller than the original. "
            "The original was not changed."
        ),
        verify_ok=True,
        failure_step=None,
    )
    line = format_kept_original_result("plans.pdf", r)
    assert "while " not in line.lower()
    assert "not smaller" in line.lower()
    assert "the original was not changed" in line.lower()


def test_password_protected_message_has_no_step_prefix():
    msg = "This PDF is password-protected, so it could not be opened."
    assert while_step_message("opening the file", msg) == msg
    line = format_kept_original_result(
        "secret.pdf",
        OptimiseResult(
            success=False,
            kept_original=True,
            in_path="secret.pdf",
            out_path=None,
            preset="good",
            bytes_in=1,
            bytes_out=None,
            percent_saved=None,
            seconds=0.0,
            message=msg,
            verify_ok=False,
            failure_step="opening the file",
        ),
    )
    assert "while " not in line.lower()
    assert msg in line


def test_could_not_replace_message_has_no_step_prefix():
    msg = (
        "Could not replace plans-optimised.pdf. If it is open in another program, "
        "close it and try again."
    )
    assert while_step_message("saving the finished file", msg) == msg
    assert (
        kept_original_reason(message=msg, failure_step="saving the finished file")
        == msg
    )


@pytest.fixture
def locked_pdf_path(synthetic_vector_pdf, tmp_path) -> Path:
    path = tmp_path / "locked.pdf"
    with pikepdf.open(synthetic_vector_pdf) as pdf:
        pdf.save(
            path,
            encryption=pikepdf.Encryption(
                user="",
                owner="owner-pw",
                R=6,
                allow=pikepdf.Permissions(extract=False, modify_other=False),
            ),
        )
    return path


def test_encrypt_save_failure_message_is_plain(locked_pdf_path, tmp_path, monkeypatch):
    from drawing_pdf_optimiser.pipeline import optimise
    def boom(*_a, **_k):
        raise RuntimeError("save failed")

    monkeypatch.setattr(pipeline, "apply_output_encryption", boom)
    r = optimise(
        str(locked_pdf_path),
        str(tmp_path / "o.pdf"),
        preset="good",
        continue_on_locked=lambda _n: True,
    )
    assert not r.success
    line = format_kept_original_result("locked.pdf", r)
    assert "kept original." in line
    assert "encrypted file" in line.lower()
    assert "same protection" in line.lower()
    assert "pikepdf" not in line.lower()
    assert "lxml" not in line.lower()
    assert "while preparing the finished file" in line.lower()


def test_on_screen_messages_redact_network_paths_but_keep_local_ones():
    bs = chr(92)
    unc = bs * 2 + "srv" + bs + "share" + bs + "out folder"
    token = bs * 2 + "<network-folder>"
    built_msg = (
        f"The save folder {token} could not be written to "
        "(Access is denied). Choose another folder and try again."
    )
    shown = while_step_message("saving the finished file", built_msg)
    assert shown == built_msg

    local = "C:" + bs + "Users" + bs + "me" + bs + "out"
    local_msg = (
        f"The save folder {local} could not be used because a file is "
        "already there instead of a folder."
    )
    shown_local = while_step_message("saving the finished file", local_msg)
    assert local in shown_local

    exc = RuntimeError("boom")
    exc.dpo_step = "saving the finished file"  # type: ignore[attr-defined]
    exc._dpo_log_path = unc + bs + "drawing-pdf-optimiser.log"  # type: ignore[attr-defined]
    generic = _generic_message(exc)
    assert "srv" not in generic
    assert "<network-folder>" in generic

    exc._dpo_log_path = local + bs + "drawing-pdf-optimiser.log"  # type: ignore[attr-defined]
    generic_local = _generic_message(exc)
    assert local in generic_local

    limit_exc = ValueError(f"the limit is 5 for {bs * 2}srv{bs}share{bs}f.pdf")
    shown_limit = user_message(limit_exc)
    assert "srv" not in shown_limit
    assert "<network-folder>" in shown_limit