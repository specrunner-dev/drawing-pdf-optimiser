"""Visual verification and page fallback."""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import numpy as np
import pikepdf
import pytest

from drawing_pdf_optimiser.fallback import restore_original_pages
from drawing_pdf_optimiser.visual_verify import (
    _compare_grey,
    check_page_visual,
    limits_for_preset,
    render_grey_safe,
)


def test_compare_identical():
    a = np.full((100, 100), 200, dtype=np.uint8)
    c = _compare_grey(a, a)
    assert c["px_not_explained_by_1px_shift"] == 0


def test_page_visual_identical(synthetic_vector_pdf):
    with tempfile.TemporaryDirectory() as tmp:
        copy = os.path.join(tmp, "copy.pdf")
        with pikepdf.open(synthetic_vector_pdf) as pdf:
            pdf.save(copy)
        r = check_page_visual(
            synthetic_vector_pdf, copy, 1, limits_for_preset("good")
        )
        assert r.ok
        assert r.text_same


def test_oversized_page_render_skip_fails_closed(fixtures_dir: Path):
    path = fixtures_dir / "huge_page.pdf"
    if not path.exists():
        pdf = pikepdf.new()
        page = pdf.add_blank_page(page_size=(612, 792))
        page.MediaBox = pikepdf.Array([0, 0, 50000, 50000])
        pdf.save(path)
        pdf.close()
    r = check_page_visual(str(path), str(path), 1, limits_for_preset("good"))
    assert r.skipped_render
    assert not r.ok


@pytest.mark.needs_spawn
def test_spawn_render_returns_pixels(synthetic_vector_pdf):
    """From-source path must read the pipe before joining the helper."""
    arr = render_grey_safe(str(synthetic_vector_pdf), 0, 100)
    assert arr is not None
    assert arr.ndim == 2
    assert arr.size > 0


@pytest.mark.needs_spawn
def test_render_dispatches_spawn_worker(monkeypatch, synthetic_vector_pdf):
    """Without DPO_INPROCESS_RENDER, rendering must use the isolated worker."""
    monkeypatch.delenv("DPO_INPROCESS_RENDER", raising=False)
    calls: list[str] = []

    def fake_run(target, args, *, timeout_s: int):
        calls.append(target.__name__)
        return np.zeros((32, 32), dtype=np.uint8)

    import drawing_pdf_optimiser.visual_verify as vv

    monkeypatch.setattr(vv, "_run_spawn_job", fake_run)
    arr = render_grey_safe(str(synthetic_vector_pdf), 0, 100)
    assert calls == ["_render_worker"]
    assert arr is not None


def test_better_displacement_cap_below_269mm():
    lim = limits_for_preset("better")
    assert lim.max_dark_displacement_mm == 2.5
    assert 2.69 > lim.max_dark_displacement_mm


def test_restore_preserves_exotic_filter_stream(tmp_path: Path):
    import base64
    import zlib

    from tests.test_cadcomp_filters import _page_contents_fingerprint

    plain = b"2 w 1 0 0 RG 20 20 m 200 200 l S\n"
    exotic = zlib.compress(plain)
    exotic = base64.a85encode(exotic, adobe=True)
    ref = tmp_path / "ref.pdf"
    edited = tmp_path / "edited.pdf"
    out = tmp_path / "restored.pdf"
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(400, 400))
    st = pdf.make_stream(exotic)
    st.Filter = pikepdf.Array(
        [pikepdf.Name.ASCII85Decode, pikepdf.Name.FlateDecode]
    )
    page.obj.Contents = st
    pdf.save(ref)
    pdf.close()
    with pikepdf.open(ref) as src:
        ref_sig = _page_contents_fingerprint(src.pages[0])
    shutil.copy(ref, edited)
    with pikepdf.open(edited, allow_overwriting_input=True) as cand:
        cand.pages[0].obj.Contents = cand.make_stream(b"1 w 0 0 0 RG 0 0 m 1 1 l S\n")
    restore_original_pages(str(ref), str(edited), str(out), [1])
    with pikepdf.open(out) as got:
        assert _page_contents_fingerprint(got.pages[0]) == ref_sig


def test_restore_page_produces_original_bytes(
    synthetic_vector_pdf, tmp_path
):
    edited = tmp_path / "edited.pdf"
    out = tmp_path / "out.pdf"
    with pikepdf.open(synthetic_vector_pdf) as pdf:
        stream = b"1 w 10 10 m 400 400 l S\n"
        pdf.pages[0].obj.Contents = pdf.make_stream(stream)
        pdf.save(edited)
    restore_original_pages(
        str(synthetic_vector_pdf), str(edited), str(out), [1]
    )
    def _contents_bytes(page: pikepdf.Page) -> bytes:
        c = page.obj.Contents
        if isinstance(c, pikepdf.Array):
            return b"".join(s.read_bytes() for s in c)
        return c.read_bytes()

    with pikepdf.open(synthetic_vector_pdf) as ref, pikepdf.open(out) as got:
        assert _contents_bytes(ref.pages[0]) == _contents_bytes(got.pages[0])

def test_render_failure_reason_is_not_page_too_large(synthetic_vector_pdf, monkeypatch):
    import drawing_pdf_optimiser.visual_verify as vv

    monkeypatch.setattr(vv, "render_grey_safe", lambda *a, **k: None)
    r = check_page_visual(
        str(synthetic_vector_pdf),
        str(synthetic_vector_pdf),
        1,
        limits_for_preset("good"),
        compare_sample_text=False,
    )
    assert not r.ok
    assert r.reason == "render failed"
