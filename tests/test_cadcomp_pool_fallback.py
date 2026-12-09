"""Cadcomp pool stall fallback matches normal output on grid presets."""
from __future__ import annotations

import re
from pathlib import Path

import pikepdf
import pytest

import drawing_pdf_optimiser.cad_workers as cw
import drawing_pdf_optimiser.cadcomp as cadcomp_mod
from drawing_pdf_optimiser.errors import CadcompPoolSpawnStall
from drawing_pdf_optimiser.presets import PRESETS


def _mask_pdf_bytes(data: bytes) -> bytes:
    return re.sub(
        rb"/ID\s*\[<[0-9a-fA-F]+><[0-9a-fA-F]+>\]",
        b"/ID [<masked><masked>]",
        data,
    )


def _six_page_linework_pdf(tmp_path: Path, compressible_pdf: Path) -> Path:
    with pikepdf.open(compressible_pdf) as src:
        pdf = pikepdf.new()
        contents = src.pages[0].Contents
        if isinstance(contents, pikepdf.Array):
            raw = b"".join(s.read_raw_bytes() for s in contents)
        else:
            raw = contents.read_raw_bytes()
        for _ in range(6):
            page = pdf.add_blank_page(page_size=(612, 792))
            page.obj.Contents = pdf.make_stream(raw)
        out = tmp_path / "six_page_linework.pdf"
        pdf.save(out, compress_streams=False)
    return out


def _run_cadcomp_preset(
    monkeypatch: pytest.MonkeyPatch,
    src: Path,
    dst: Path,
    preset: str,
    *,
    workers: int,
    stall_phase2: bool,
) -> None:
    monkeypatch.setattr(cw, "choose_cadcomp_workers", lambda **_: workers)
    if stall_phase2:
        calls = {"n": 0}
        real_apply = cadcomp_mod._pool_apply_all

        def _apply(pool, func, tasks, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise CadcompPoolSpawnStall("unit-test phase-2 stall")
            return real_apply(pool, func, tasks, **kwargs)

        monkeypatch.setattr(cadcomp_mod, "_pool_apply_all", _apply)
    cc = PRESETS[preset].cadcomp  # type: ignore[index]
    cadcomp_mod.run_cadcomp(
        str(src),
        str(dst),
        preset=preset,
        elide=cc["elide"],
        share=cc["share"],
        K=cc["K"],
        keep_qq=cc["keep_qq"],
        dashdots=cc["dashdots"],
        grid=cc["grid"],
        dash_tol=cc["dash_tol"],
        dots=cc["dots"],
    )


@pytest.mark.parametrize("preset", ("better", "best"))
def test_phase2_stall_fallback_matches_pool_output(
    monkeypatch: pytest.MonkeyPatch,
    compressible_pdf: Path,
    tmp_path: Path,
    preset: str,
) -> None:
    src = _six_page_linework_pdf(tmp_path, compressible_pdf)
    baseline = tmp_path / f"{preset}-pool.pdf"
    fallback = tmp_path / f"{preset}-phase2-stall.pdf"
    _run_cadcomp_preset(
        monkeypatch, src, baseline, preset, workers=2, stall_phase2=False
    )
    _run_cadcomp_preset(
        monkeypatch, src, fallback, preset, workers=2, stall_phase2=True
    )
    assert _mask_pdf_bytes(baseline.read_bytes()) == _mask_pdf_bytes(
        fallback.read_bytes()
    )