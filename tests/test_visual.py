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
import drawing_pdf_optimiser.visual_verify as vv
from drawing_pdf_optimiser.visual_verify import (
    _approx_max_displacement_mm,
    _compare_grey,
    _text_ink_check,
    _text_ink_lost,
    _validate_rects_payload,
    check_page_visual,
    limits_for_preset,
    render_grey_safe,
    sample_page_numbers,
    text_page_numbers,
    text_rects_safe,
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


def test_sample_checks_all_pages_up_to_cap():
    assert sample_page_numbers(60) == list(range(1, 61))
    assert sample_page_numbers(24) == list(range(1, 25))


def test_sample_on_large_set_is_capped_and_covers_range():
    sample = sample_page_numbers(449)
    assert len(sample) == 120
    assert sample[0] == 1
    assert sample[-1] == 449
    assert sample == sorted(set(sample))


def test_sample_always_includes_text_pages():
    text_pages = [400, 401, 449]
    sample = sample_page_numbers(449, text_pages=text_pages)
    assert len(sample) <= 120
    for page in text_pages:
        assert page in sample


def test_sample_text_pages_spread_when_many():
    text_pages = list(range(200, 449))
    sample = sample_page_numbers(449, text_pages=text_pages)
    assert len(sample) == 120
    sampled_text = [p for p in sample if p in text_pages]
    assert len(sampled_text) >= 40
    assert sampled_text[0] >= 200
    assert sampled_text[-1] == 448 or sampled_text[-1] == 449


def test_displacement_trips_beyond_limit():
    ref = np.full((100, 100), 255, dtype=np.uint8)
    ref[10:20, 10:20] = 0
    cand = np.full((100, 100), 255, dtype=np.uint8)
    cand[10:20, 25:35] = 0
    assert _approx_max_displacement_mm(ref, cand, 100, limit_mm=2.5) > 2.5


def test_displacement_zero_when_identical_or_close():
    ref = np.full((100, 100), 255, dtype=np.uint8)
    ref[10:20, 10:20] = 0
    assert _approx_max_displacement_mm(ref, ref, 100, limit_mm=2.5) == 0.0
    close = np.full((100, 100), 255, dtype=np.uint8)
    close[10:20, 12:22] = 0
    assert _approx_max_displacement_mm(ref, close, 100, limit_mm=2.5) == 0.0


def _text_pdf(path, *, white: bool) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 100))
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type1,
            BaseFont=pikepdf.Name.Helvetica,
            Encoding=pikepdf.Name.WinAnsiEncoding,
        )
    )
    page.obj.Resources = pikepdf.Dictionary(
        Font=pikepdf.Dictionary(F1=font),
        ProcSet=pikepdf.Array([pikepdf.Name.PDF, pikepdf.Name.Text]),
    )
    colour = b"1 1 1 rg " if white else b"0 g "
    page.obj.Contents = pdf.make_stream(colour + b"BT /F1 20 Tf 10 50 Td (HELLO) Tj ET\n")
    pdf.save(path)
    pdf.close()


def test_text_ink_lost_fails_even_when_pixel_diff_is_small(tmp_path):
    ref = tmp_path / "ref.pdf"
    cand = tmp_path / "white_text.pdf"
    _text_pdf(ref, white=False)
    _text_pdf(cand, white=True)
    # The text is still present in the file, only painted in the page colour, so a
    # text extraction compare sees no difference. The pixel diff is a few hundred,
    # under even the tightest budget, let alone the old Best budget of 20,000.
    for preset in ("good", "best"):
        r = check_page_visual(
            str(ref), str(cand), 1, limits_for_preset(preset), compare_sample_text=False
        )
        assert r.px_not_explained < 20_000
        assert not r.ok
        assert r.text_ink_lost
        if preset == "good":
            assert r.reason == "text ink lost"
    same = check_page_visual(
        str(ref), str(ref), 1, limits_for_preset("good"), compare_sample_text=False
    )
    assert same.ok
    assert not same.text_ink_lost


def test_text_ink_caps_huge_rect_lists_fast():
    import time

    ref = np.full((200, 200), 255, dtype=np.uint8)
    ref[50:80, 50:150] = 0
    payload_page = {"rects": [[0, 0, 200, 200]], "crop": [0, 0, 200, 200], "rotation": 0}
    start = time.monotonic()
    # 50,000 copies of one page-sized box dedupe to one box and stay fast.
    dupes = {"rects": [[0, 0, 200, 200]] * 50_000, "crop": [0, 0, 200, 200], "rotation": 0}
    assert _text_ink_lost(ref, ref, dupes, 72) is False
    # Over the rect count cap a deterministic sample is checked, never skipped:
    # an identical candidate still passes, marked partly checked.
    many = {
        "rects": [[i % 190, (i // 190) % 190, (i % 190) + 5, ((i // 190) % 190) + 5] for i in range(6001)],
        "crop": [0, 0, 200, 200],
        "rotation": 0,
    }
    assert _text_ink_lost(ref, ref, many, 72) is False
    assert _text_ink_check(ref, ref, many, 72) == (False, True)
    assert _text_ink_check(ref, ref, payload_page, 72) == (False, False)
    wide = {
        "rects": [[i, 0, i + 100, 100] for i in range(100)],
        "crop": [0, 0, 200, 200],
        "rotation": 0,
    }
    assert _text_ink_lost(ref, ref, wide, 72) is False
    # A blank candidate over the cap is still flagged when sampled boxes cover
    # the lost ink (skipping the check over the cap was the gap this closes).
    # Boxes over the dark block (PDF y 120..150 is pixel rows 50..80 from the top)
    # come first, then filler boxes elsewhere to pass the cap.
    inside = [
        [55 + (k % 9) * 10, 122 + (k // 9) * 4, 60 + (k % 9) * 10, 127 + (k // 9) * 4]
        for k in range(27)
    ]
    blank_payload = {
        "rects": inside + many["rects"],
        "crop": [0, 0, 200, 200],
        "rotation": 0,
    }
    white = np.full((200, 200), 255, dtype=np.uint8)
    assert _text_ink_lost(ref, white, blank_payload, 72) is True
    assert _text_ink_check(ref, white, blank_payload, 72) == (True, True)
    assert _text_ink_lost(ref, ref, payload_page, 72) is False
    assert time.monotonic() - start < 5.0


def _dense_text_pdf(path, *, rows=80, cols=80, xstep=7.4, ystep=9.5, size=6) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type1,
            BaseFont=pikepdf.Name.Helvetica,
            Encoding=pikepdf.Name.WinAnsiEncoding,
        )
    )
    page.obj.Resources = pikepdf.Dictionary(
        Font=pikepdf.Dictionary(F1=font),
        ProcSet=pikepdf.Array([pikepdf.Name.PDF, pikepdf.Name.Text]),
    )
    parts = []
    for row in range(rows):
        for col in range(cols):
            x = 10 + col * xstep
            y = 760 - row * ystep
            parts.append(f"BT /F1 {size} Tf 1 0 0 1 {x:.2f} {y:.2f} Tm (x) Tj ET\n".encode())
    page.obj.Contents = pdf.make_stream(b"".join(parts))
    pdf.save(path)
    pdf.close()


def test_dense_text_page_over_rect_cap_does_not_fall_back(tmp_path):
    # Regression: pages with more text rects than the ink cap fell back with
    # "text ink lost" even when the output rendered identically.
    path = tmp_path / "dense.pdf"
    _dense_text_pdf(path)
    payload = text_rects_safe(str(path), 0)
    assert payload is not None
    assert len(payload["rects"]) > 5000
    r = check_page_visual(
        str(path), str(path), 1, limits_for_preset("best"), compare_sample_text=False
    )
    assert r.ok
    assert not r.text_ink_lost
    assert r.text_ink_partly_checked


def test_very_dense_text_page_over_rect_cap_still_passes(tmp_path):
    path = tmp_path / "very_dense.pdf"
    _dense_text_pdf(path, rows=125, cols=160, xstep=3.7, ystep=6.0, size=4)
    payload = text_rects_safe(str(path), 0)
    assert payload is not None
    assert len(payload["rects"]) > 15_000
    r = check_page_visual(
        str(path), str(path), 1, limits_for_preset("best"), compare_sample_text=False
    )
    assert r.ok
    assert not r.text_ink_lost
    assert r.text_ink_partly_checked


def _room_label_pdf(path, *, hide: bool) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type1,
            BaseFont=pikepdf.Name.Helvetica,
            Encoding=pikepdf.Name.WinAnsiEncoding,
        )
    )
    page.obj.Resources = pikepdf.Dictionary(
        Font=pikepdf.Dictionary(F1=font),
        ProcSet=pikepdf.Array([pikepdf.Name.PDF, pikepdf.Name.Text]),
    )
    parts = [b"BT /F1 9 Tf 50 700 Td (Room 101) Tj ET\n"]
    for row in range(80):
        for col in range(80):
            x = 10 + col * 7.4
            y = 640 - row * 7.5
            parts.append(f"BT /F1 4 Tf 1 0 0 1 {x:.2f} {y:.2f} Tm (x) Tj ET\n".encode())
    if hide:
        parts.append(b"1 1 1 rg 45 695 120 25 re f\n")
    page.obj.Contents = pdf.make_stream(b"".join(parts))
    pdf.save(path)
    pdf.close()


def test_hidden_label_over_rect_cap_is_flagged(tmp_path):
    # Repro shape: one small label hidden under a white rect on a page carrying
    # over 6000 text rects. The pixel loss is tiny, so only the ink check sees it,
    # and sampling over the cap must not skip the label box.
    ref = tmp_path / "room_ref.pdf"
    cand = tmp_path / "room_hidden.pdf"
    _room_label_pdf(ref, hide=False)
    _room_label_pdf(cand, hide=True)
    payload = text_rects_safe(str(ref), 0)
    assert payload is not None
    assert len(payload["rects"]) > 6000
    r = check_page_visual(
        str(ref), str(cand), 1, limits_for_preset("good"), compare_sample_text=False
    )
    assert r.px_not_explained < 500
    assert not r.ok
    assert r.text_ink_lost


def test_text_page_numbers_scan_is_time_bounded(tmp_path):
    import time

    pdf = pikepdf.new()
    form = pdf.make_indirect(
        pikepdf.Dictionary(
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 10, 10]),
            Resources=pikepdf.Dictionary(ProcSet=pikepdf.Array([pikepdf.Name.PDF])),
        )
    )
    for _ in range(100):
        page = pdf.add_blank_page(page_size=(200, 100))
        xobjects = pikepdf.Dictionary()
        for i in range(300):
            xobjects[f"/X{i}"] = form
        page.obj.Resources = pikepdf.Dictionary(
            XObject=xobjects,
            ProcSet=pikepdf.Array([pikepdf.Name.PDF]),
        )
    path = tmp_path / "xobjects.pdf"
    pdf.save(path)
    pdf.close()
    start = time.monotonic()
    assert text_page_numbers(str(path)) == []
    assert time.monotonic() - start < 5.0


def test_nonfinite_rect_values_fail_closed_for_one_page(tmp_path, monkeypatch):
    import pytest as _pytest

    with _pytest.raises(RuntimeError):
        _validate_rects_payload(
            {"rects": [[0, 0, float("nan"), 1]], "crop": None, "rotation": 0}
        )
    with _pytest.raises(RuntimeError):
        _validate_rects_payload(
            {"rects": [[0, 0, 1, float("inf")]], "crop": None, "rotation": 0}
        )
    ref = np.full((50, 50), 255, dtype=np.uint8)
    ref[10:30, 10:30] = 0
    bad = {"rects": [[0, 0, float("nan"), 50]], "crop": [0, 0, 50, 50], "rotation": 0}
    assert _text_ink_lost(ref, ref, bad, 72) is True
    # Through check_page_visual the bad page fails closed instead of raising.
    text_pdf = tmp_path / "text.pdf"
    _text_pdf(text_pdf, white=False)
    monkeypatch.setattr(
        vv, "text_rects_safe", lambda *a, **k: {"rects": [[0, 0, float("inf"), 1]], "crop": None, "rotation": 0}
    )
    r = check_page_visual(
        str(text_pdf), str(text_pdf), 1, limits_for_preset("good"), compare_sample_text=False
    )
    assert not r.ok
    assert r.text_ink_lost


def test_text_page_numbers_shared_resources_and_form_xobject(tmp_path):
    pdf = pikepdf.new()
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type1,
            BaseFont=pikepdf.Name.Helvetica,
            Encoding=pikepdf.Name.WinAnsiEncoding,
        )
    )
    shared = pdf.make_indirect(
        pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font),
            ProcSet=pikepdf.Array([pikepdf.Name.PDF, pikepdf.Name.Text]),
        )
    )
    # 130 pages share one indirect resources dictionary; a form XObject page has
    # its font only inside the form.
    form = pdf.make_indirect(
        pikepdf.Stream(
            pdf,
            b"",
            Resources=pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font)),
        )
    )
    form.Subtype = pikepdf.Name.Form
    form.BBox = pikepdf.Array([0, 0, 100, 100])
    found = []
    for i in range(130):
        page = pdf.add_blank_page(page_size=(200, 100))
        if i == 77:
            page.obj.Resources = pikepdf.Dictionary(
                XObject=pikepdf.Dictionary(Fm0=form),
                ProcSet=pikepdf.Array([pikepdf.Name.PDF]),
            )
        elif i == 78:
            page.obj.Resources = pikepdf.Dictionary(
                ProcSet=pikepdf.Array([pikepdf.Name.PDF])
            )
        else:
            page.obj.Resources = shared
        if i in (0, 77, 78):
            found.append(i + 1)
    path = tmp_path / "many.pdf"
    pdf.save(path)
    pdf.close()
    expected = [p for p in range(1, 131) if p != 79]
    assert text_page_numbers(str(path)) == expected


def test_text_page_numbers_wall_time_budget_falls_back(tmp_path):
    # A zero wall-time budget runs out as soon as the file is open, so the scan
    # gives up and returns no text pages (the caller then uses default sampling).
    path = tmp_path / "text.pdf"
    _text_pdf(path, white=False)
    assert text_page_numbers(str(path), time_budget_s=0.0) == []
    assert text_page_numbers(str(path)) == [1]


def test_text_page_numbers_budget_spreads_to_later_pages(tmp_path):
    # 150 pages with 300 XObjects each: an unspread budget is spent on the first
    # pages, but each page reserving an equal share still reaches the form text
    # at position 100 on the last pages.
    pdf = pikepdf.new()
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type1,
            BaseFont=pikepdf.Name.Helvetica,
            Encoding=pikepdf.Name.WinAnsiEncoding,
        )
    )
    dummy_form = pdf.make_indirect(
        pikepdf.Dictionary(
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 10, 10]),
            Resources=pikepdf.Dictionary(ProcSet=pikepdf.Array([pikepdf.Name.PDF])),
        )
    )
    text_form = pdf.make_indirect(
        pikepdf.Dictionary(
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 10, 10]),
            Resources=pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font)),
        )
    )
    for page_no in range(1, 151):
        page = pdf.add_blank_page(page_size=(200, 100))
        xobjects = pikepdf.Dictionary()
        for i in range(300):
            xobjects[f"/X{i:03d}"] = text_form if i == 100 else dummy_form
        resources = pikepdf.Dictionary(
            XObject=xobjects,
            ProcSet=pikepdf.Array([pikepdf.Name.PDF]),
        )
        if page_no <= 130:
            # Early pages carry no text form: swap every entry to the dummy form.
            xobjects = pikepdf.Dictionary()
            for i in range(300):
                xobjects[f"/X{i:03d}"] = dummy_form
            resources = pikepdf.Dictionary(
                XObject=xobjects,
                ProcSet=pikepdf.Array([pikepdf.Name.PDF]),
            )
        page.obj.Resources = resources
    path = tmp_path / "spread.pdf"
    pdf.save(path)
    pdf.close()
    assert text_page_numbers(str(path), time_budget_s=60.0) == list(range(131, 151))


@pytest.mark.needs_spawn
def test_text_rects_spawn_returns_boxes(tmp_path):
    ref = tmp_path / "ref.pdf"
    _text_pdf(ref, white=False)
    payload = text_rects_safe(str(ref), 0)
    assert payload is not None
    assert payload["rects"]
    assert text_page_numbers(str(ref)) == [1]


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
