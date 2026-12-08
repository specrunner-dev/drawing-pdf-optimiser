"""Cadcomp v2 identity, parser equivalence, cancel, and worker sizing."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pikepdf
import pytest

from drawing_pdf_optimiser import cadcomp
from drawing_pdf_optimiser.cad_workers import choose_cadcomp_workers
from drawing_pdf_optimiser.errors import OptimiseCancelled
from drawing_pdf_optimiser.fastparse import parse_page_fast


def _mask_pdf_id(data: bytes) -> bytes:
    return re.sub(
        rb"/ID\s*\[<[0-9a-fA-F]+><[0-9a-fA-F]+>\]",
        b"/ID [<masked><masked>]",
        data,
    )


def _args_for(pdf_in: str, pdf_out: str) -> SimpleNamespace:
    return SimpleNamespace(
        src=pdf_in,
        dst=pdf_out,
        no_elide=False,
        no_share=False,
        K=16,
        round=None,
        stream_overhead=150,
        no_keep_qq=False,
        unsafe_dash=False,
        brotli=False,
        dashdots=False,
        grid=None,
        dash_tol=0.005,
        dots=False,
        zlib=False,
        progress=None,
        cancel=None,
    )


def test_cadcomp_v2_matches_legacy_bytes(synthetic_vector_pdf, tmp_path: Path):
    legacy_out = tmp_path / "legacy.pdf"
    v2_out = tmp_path / "v2.pdf"
    a = _args_for(str(synthetic_vector_pdf), str(legacy_out))
    cadcomp._cadcomp_body_legacy(a)
    a.dst = str(v2_out)
    cadcomp._cadcomp_body(a)
    assert _mask_pdf_id(legacy_out.read_bytes()) == _mask_pdf_id(v2_out.read_bytes())


def test_fastparse_matches_pikepdf_on_fixture(synthetic_vector_pdf):
    with pikepdf.open(synthetic_vector_pdf) as pdf:
        for page in pdf.pages:
            assert parse_page_fast(page) == cadcomp.parse_page(page)


@pytest.mark.parametrize("cancel_after", [0, 1])
def test_cancel_mid_cadcomp(synthetic_vector_pdf, tmp_path: Path, cancel_after: int):
    out = tmp_path / "cancelled.pdf"
    calls = {"n": 0}

    def cancel() -> bool:
        return calls["n"] >= cancel_after

    def progress(_frac: float, _step: str) -> None:
        calls["n"] += 1

    with pytest.raises(OptimiseCancelled):
        cadcomp.run_cadcomp(
            str(synthetic_vector_pdf),
            str(out),
            progress=progress,
            cancel=cancel,
        )
    assert not out.exists()


def test_worker_count_respects_floor_and_cap(monkeypatch):
    monkeypatch.setattr(cadcomp.os, "cpu_count", lambda: 4)
    monkeypatch.setattr(
        "drawing_pdf_optimiser.cad_workers.available_memory_mb",
        lambda: 3000,
    )
    assert choose_cadcomp_workers(mb_per_worker=600) == 2
    monkeypatch.setattr(cadcomp.os, "cpu_count", lambda: 2)
    assert choose_cadcomp_workers() == 0
    monkeypatch.setattr(
        "drawing_pdf_optimiser.cad_workers.available_memory_mb",
        lambda: 250,
    )
    monkeypatch.setattr(cadcomp.os, "cpu_count", lambda: 16)
    assert choose_cadcomp_workers() == 0