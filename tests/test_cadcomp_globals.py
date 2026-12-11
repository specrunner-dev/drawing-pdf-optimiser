"""cadcomp module globals must not leak from one run into the next."""
from __future__ import annotations

import sys
import types
import zlib

import pikepdf

from drawing_pdf_optimiser import cadcomp


def test_legacy_brotli_run_restores_module_globals(
    synthetic_vector_pdf, tmp_path, monkeypatch
):
    fake_brotli = types.ModuleType("brotli")
    fake_brotli.compress = lambda b, quality=11, lgwin=24: zlib.compress(b)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "brotli", fake_brotli)
    before = (cadcomp.z, cadcomp.GRID, cadcomp.DASH_SAFE, cadcomp.KEEP_QQ)
    legacy_out = tmp_path / "legacy.pdf"
    cadcomp.run_cadcomp(
        str(synthetic_vector_pdf),
        str(legacy_out),
        brotli=True,
        grid="0.02",
        dashdots=True,
        keep_qq=False,
    )
    after = (cadcomp.z, cadcomp.GRID, cadcomp.DASH_SAFE, cadcomp.KEEP_QQ)
    assert after == before
    assert legacy_out.is_file()

    normal_out = tmp_path / "normal.pdf"
    info = cadcomp.run_cadcomp(str(synthetic_vector_pdf), str(normal_out))
    assert info["size"] > 0
    with pikepdf.open(normal_out) as pdf:
        assert len(pdf.pages) == 2
