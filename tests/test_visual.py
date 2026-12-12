"""Visual verification and page fallback."""
from __future__ import annotations

import os
import shutil
import sys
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
        if preset == "good":
            # Good has no displacement limit, so the ink check runs and trips.
            assert r.text_ink_lost
            assert r.reason == "text ink lost"
        else:
            # Best trips displacement first (white text has no dark ink within
            # 2.5 mm), so the page already falls back and the ink check is
            # short-circuited: same fail result and reason, ink flag not set.
            assert r.reason.startswith("linework displacement")
            assert not r.text_ink_lost
    same = check_page_visual(
        str(ref), str(ref), 1, limits_for_preset("good"), compare_sample_text=False
    )
    assert same.ok
    assert not same.text_ink_lost


def test_text_ink_checks_every_distinct_box():
    import time

    ref = np.full((200, 200), 255, dtype=np.uint8)
    ref[50:80, 50:150] = 0
    payload_page = {"rects": [[0, 0, 200, 200]], "crop": [0, 0, 200, 200], "rotation": 0}
    start = time.monotonic()
    # 50,000 copies of one page-sized box dedupe to one box and stay fast.
    dupes = {"rects": [[0, 0, 200, 200]] * 50_000, "crop": [0, 0, 200, 200], "rotation": 0}
    assert _text_ink_lost(ref, ref, dupes, 72) is False
    # Over the old 5,000 sampling cap every box is still checked (no sampling,
    # no partly-checked flag): an identical candidate passes fully checked.
    many = {
        "rects": [[i % 190, (i // 190) % 190, (i % 190) + 5, ((i // 190) % 190) + 5] for i in range(6001)],
        "crop": [0, 0, 200, 200],
        "rotation": 0,
    }
    assert _text_ink_lost(ref, ref, many, 72) is False
    assert _text_ink_check(ref, ref, many, 72) == (False, False, False)
    assert _text_ink_check(ref, ref, payload_page, 72) == (False, False, False)
    wide = {
        "rects": [[i, 0, i + 100, 100] for i in range(100)],
        "crop": [0, 0, 200, 200],
        "rotation": 0,
    }
    assert _text_ink_lost(ref, ref, wide, 72) is False
    # A blank candidate over the old cap is still flagged because every box is
    # checked (sampling over the cap was the gap this closes).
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
    assert _text_ink_check(ref, white, blank_payload, 72) == (True, False, False)
    assert _text_ink_lost(ref, ref, payload_page, 72) is False
    assert time.monotonic() - start < 5.0


def test_text_ink_over_raw_cap_fails_closed_partly_checked():
    # Past the raw entry cap the page is partly checked and fails closed, even
    # when both renders are identical: at that size an unchecked box could hide
    # lost text, so the page falls back instead.
    ref = np.full((200, 200), 255, dtype=np.uint8)
    over = {
        "rects": [[0, 0, 10, 10]] * (vv._TEXT_INK_MAX_RAW_RECTS + 1),
        "crop": [0, 0, 200, 200],
        "rotation": 0,
    }
    assert _text_ink_check(ref, ref, over, 72) == (True, True, False)
    assert _text_ink_lost(ref, ref, over, 72) is True


def test_page_over_raw_cap_falls_back(tmp_path, monkeypatch):
    text_pdf = tmp_path / "text.pdf"
    _text_pdf(text_pdf, white=False)
    over = {
        "rects": [[0, 0, 10, 10]] * (vv._TEXT_INK_MAX_RAW_RECTS + 1),
        "crop": None,
        "rotation": 0,
    }
    monkeypatch.setattr(vv, "text_rects_safe", lambda *a, **k: over)
    r = check_page_visual(
        str(text_pdf), str(text_pdf), 1, limits_for_preset("good"), compare_sample_text=False
    )
    assert not r.ok
    assert r.text_ink_lost
    assert r.text_ink_partly_checked
    assert not r.text_ink_check_failed
    assert r.reason == "text ink lost"


def test_text_ink_check_60k_rects_stays_fast():
    import time

    ref = np.full((300, 300), 255, dtype=np.uint8)
    ref[::4, ::4] = 0
    payload = {
        "rects": [
            [i % 250, (i // 250) % 240, (i % 250) + 5, ((i // 250) % 240) + 5]
            for i in range(60_000)
        ],
        "crop": [0, 0, 300, 300],
        "rotation": 0,
    }
    start = time.monotonic()
    # Identical renders: every one of the 60,000 boxes is summed, none sampled.
    assert _text_ink_check(ref, ref, payload, 72) == (False, False, False)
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


def test_dense_text_page_over_5000_rects_does_not_fall_back(tmp_path):
    # Regression: pages with thousands of text rects fell back with
    # "text ink lost" even when the output rendered identically. Every box is
    # checked now, so an identical dense page passes fully checked.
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
    assert not r.text_ink_partly_checked
    assert not r.text_ink_check_failed


def test_very_dense_text_page_over_15000_rects_still_passes(tmp_path):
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
    assert not r.text_ink_partly_checked
    assert not r.text_ink_check_failed


def test_dense_text_page_about_60000_rects_passes_fully_checked(tmp_path):
    path = tmp_path / "dense60k.pdf"
    _dense_text_pdf(path, rows=250, cols=240, xstep=2.45, ystep=3.0, size=4)
    payload = text_rects_safe(str(path), 0)
    assert payload is not None
    assert len(payload["rects"]) > 50_000
    r = check_page_visual(
        str(path), str(path), 1, limits_for_preset("best"), compare_sample_text=False
    )
    assert r.ok
    assert not r.text_ink_lost
    assert not r.text_ink_partly_checked
    assert not r.text_ink_check_failed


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


def _labelled_dense_pdf(path, *, hide: bool, label_after: int, filler_count: int) -> None:
    """Room label after ``label_after`` filler runs, then the rest of the fillers.

    PDFium returns text rects in content order, so the label box lands at index
    ``label_after`` in the rect list the ink check sees.
    """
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
    for i in range(filler_count):
        if i == label_after:
            parts.append(b"BT /F1 9 Tf 50 700 Td (Room 101) Tj ET\n")
        x = 10 + (i % 240) * 2.45
        y = 640 - (i // 240) * 3.0
        parts.append(f"BT /F1 4 Tf 1 0 0 1 {x:.2f} {y:.2f} Tm (x) Tj ET\n".encode())
    if label_after >= filler_count:
        parts.append(b"BT /F1 9 Tf 50 700 Td (Room 101) Tj ET\n")
    if hide:
        parts.append(b"1 1 1 rg 45 695 120 25 re f\n")
    page.obj.Contents = pdf.make_stream(b"".join(parts))
    pdf.save(path)
    pdf.close()


def test_hidden_label_at_formerly_skipped_index_fails_all_presets(tmp_path):
    # Indices 9 of 6,000 and 100 of 60,000 are boxes the old evenly spaced
    # 5,000 sample never picked. With every box checked, a label hidden at
    # either index fails on every preset, not only where the pixel budget or
    # the displacement limit happens to trip first.
    for label_after, filler_count in ((9, 6_000), (100, 60_000)):
        ref = tmp_path / f"room_ref_{label_after}.pdf"
        cand = tmp_path / f"room_hidden_{label_after}.pdf"
        _labelled_dense_pdf(ref, hide=False, label_after=label_after, filler_count=filler_count)
        _labelled_dense_pdf(cand, hide=True, label_after=label_after, filler_count=filler_count)
        payload = text_rects_safe(str(ref), 0)
        assert payload is not None
        assert len(payload["rects"]) > filler_count
        wide = [i for i, r in enumerate(payload["rects"]) if r[2] - r[0] > 30]
        assert wide == [label_after]
        for preset in ("good", "better", "best"):
            r = check_page_visual(
                str(ref), str(cand), 1, limits_for_preset(preset), compare_sample_text=False
            )
            assert not r.ok, f"{preset} at index {label_after}"
            assert not r.text_ink_partly_checked, f"{preset} at index {label_after}"
            assert not r.text_ink_check_failed, f"{preset} at index {label_after}"
            if preset == "good":
                # No displacement limit on good: the ink check itself trips.
                assert r.text_ink_lost, f"{preset} at index {label_after}"
                assert r.reason == "text ink lost", f"{preset} at index {label_after}"
            else:
                # Better/best trip displacement first, so the ink check is
                # short-circuited: same fail result and reason as before.
                assert r.reason.startswith("linework displacement"), (
                    f"{preset} at index {label_after}"
                )
                assert not r.text_ink_lost, f"{preset} at index {label_after}"


def test_hidden_label_over_rect_cap_is_flagged(tmp_path):
    # Repro shape: one small label hidden under a white rect on a page carrying
    # over 6000 text rects. The pixel loss is tiny, so only the ink check sees it,
    # and every box being checked must not skip the label box.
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
    assert not r.text_ink_partly_checked


def test_text_scan_deadline_is_enforced_inside_the_xobject_walk():
    # The wall-time budget must stop a single page's walk mid-way, not only be
    # noticed between pages: a slow key source is abandoned once the deadline
    # passes, after examining only a few of its 200 allowed XObjects.
    import time

    examined = {"count": 0}

    class SlowKeys:
        def __iter__(self):
            for i in range(200):
                time.sleep(0.02)
                yield f"/X{i}"

        def get(self, key):
            examined["count"] += 1
            raise KeyError(key)

    class FakeResources:
        def get(self, key):
            if key == "/XObject":
                return SlowKeys()
            return None

    budget = {
        "page_left": 200,
        "deadline": time.monotonic() + 0.05,
        "expired": False,
    }
    start = time.monotonic()
    # A deadline-stopped walk reports completed=False so nobody caches it.
    assert vv._scan_resources_for_font(FakeResources(), budget) == (False, False)
    assert budget["expired"] is True
    assert examined["count"] < 50
    assert time.monotonic() - start < 2.0


def test_truncated_shared_resources_scan_is_not_cached_later_page_finds_text():
    # Bug shape: an early page sharing a resources object truncates its walk
    # (here its hard page share runs out after the first dummy form), and the
    # incomplete False used to be cached, so every later page sharing the
    # object inherited the miss. Now the truncated result is not cached, the
    # later page rescans with its own reserved share and finds the text form,
    # and only that finished walk is cached.
    import time

    deadline = time.monotonic() + 60.0
    examined = {"count": 0}

    class FakeFormResources:
        def __init__(self, *, has_font):
            self._has_font = has_font

        def get(self, key):
            if key == "/Font" and self._has_font:
                return {"F1": object()}
            return None

    class FakeForm:
        def __init__(self, *, text):
            self._text = text

        def get(self, key):
            if key == "/Subtype":
                return pikepdf.Name.Form
            if key == "/Resources":
                return FakeFormResources(has_font=self._text)
            return None

    class FakeXObjects:
        def __init__(self, forms):
            self._forms = forms

        def __iter__(self):
            return iter([f"/Fm{i}" for i in range(len(self._forms))])

        def get(self, key):
            examined["count"] += 1
            return self._forms[int(key[-1])]

    class FakeResources:
        def __init__(self, objgen, forms):
            self.objgen = objgen
            self._xobjects = FakeXObjects(forms)

        def get(self, key):
            if key == "/XObject":
                return self._xobjects
            return None

    def budget(page_left):
        return {"page_left": page_left, "deadline": deadline, "expired": False}

    shared = FakeResources((99, 0), [FakeForm(text=False), FakeForm(text=True)])
    cache: dict = {}
    # Early page: share of 1 truncates after the dummy form, before the text form.
    assert vv._resources_have_text_font(shared, cache, budget(1)) is False
    assert (99, 0) not in cache
    assert examined["count"] == 1
    # Later page sharing the object: own reserved share finds the text form.
    assert vv._resources_have_text_font(shared, cache, budget(200)) is True
    assert cache[(99, 0)] is True
    assert examined["count"] == 3
    # The finished walk is cached: a later page needs no examinations at all.
    assert vv._resources_have_text_font(shared, cache, budget(0)) is True
    assert examined["count"] == 3
    # A finished walk with no text form is cached as False, as before.
    plain = FakeResources((100, 0), [FakeForm(text=False)])
    assert vv._resources_have_text_font(plain, cache, budget(200)) is False
    assert cache[(100, 0)] is False
    seen = examined["count"]
    assert vv._resources_have_text_font(plain, cache, budget(0)) is False
    assert examined["count"] == seen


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
    # An invalid payload is a failed check, reported separately: not partly checked.
    assert r.text_ink_check_failed
    assert not r.text_ink_partly_checked


def test_ink_check_exception_is_failed_not_partly_checked(tmp_path, monkeypatch):
    # A page whose ink check raises fails closed as a failed check. It must not
    # be counted in ink_partly_checked_pages, which is only for over-cap pages.
    text_pdf = tmp_path / "text.pdf"
    _text_pdf(text_pdf, white=False)

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(vv, "_text_ink_check", boom)
    r = check_page_visual(
        str(text_pdf), str(text_pdf), 1, limits_for_preset("good"), compare_sample_text=False
    )
    assert not r.ok
    assert r.text_ink_lost
    assert r.text_ink_check_failed
    assert not r.text_ink_partly_checked
    assert r.reason == "text ink lost"


def test_missing_or_nondict_rects_payload_is_a_failed_check():
    # No payload at all must fail closed as a failed check, never pass as
    # "not lost": a missing rects result is how an oversize payload, a worker
    # timeout or a worker crash used to slip through silently.
    ref = np.full((50, 50), 255, dtype=np.uint8)
    assert _text_ink_check(ref, ref, None, 72) == (True, False, True)
    assert _text_ink_check(ref, ref, "text", 72) == (True, False, True)
    assert _text_ink_lost(ref, ref, None, 72) is True
    over_cap = {"rects": [], "crop": [0, 0, 50, 50], "rotation": 0, "over_cap": True}
    assert _text_ink_check(ref, ref, over_cap, 72) == (True, True, False)
    # The payload bound is explicit and fits the raw cap at 128 bytes per rect.
    assert vv._MAX_RECTS_PAYLOAD_BYTES >= vv._TEXT_INK_MAX_RAW_RECTS * 128


def test_rects_payload_over_limit_is_rejected(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(vv, "_MAX_RECTS_PAYLOAD_BYTES", 64)
    payload_path = tmp_path / "rects.json"
    payload_path.write_text(
        json.dumps({"rects": [[0, 0, 1, 1]] * 100, "crop": None, "rotation": 0}),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError):
        vv._load_rects_payload(payload_path)
    text_pdf = tmp_path / "text.pdf"
    _text_pdf(text_pdf, white=False)
    with pytest.raises(ValueError):
        vv._execute_isolated_job("rects", str(text_pdf), 0, tmp_path / "out.json", None)


def test_frozen_rects_worker_errors_fail_closed_as_failed_check(tmp_path, monkeypatch):
    # Timeout, too-large and crash from the frozen worker rects job all become
    # the invalid marker: the page falls back and counts as a failed check.
    text_pdf = tmp_path / "text.pdf"
    _text_pdf(text_pdf, white=False)
    monkeypatch.delenv("DPO_INPROCESS_RENDER", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    class FlakyWorker:
        def __init__(self, error):
            self._error = error

        def run_job(self, job, pdf_path, page_index, *, dpi, timeout_s):
            if job == "rects":
                raise self._error
            return np.full((20, 20), 255, dtype=np.uint8)

    errors = [
        TimeoutError("PDFium job timed out"),
        RuntimeError("rects payload too large"),
        RuntimeError("worker crashed"),
    ]
    for error in errors:
        monkeypatch.setattr(vv, "_ACTIVE_FROZEN_WORKER", FlakyWorker(error))
        r = check_page_visual(
            str(text_pdf), str(text_pdf), 1, limits_for_preset("good"), compare_sample_text=False
        )
        assert not r.ok, error
        assert r.text_ink_lost, error
        assert r.text_ink_check_failed, error
        assert not r.text_ink_partly_checked, error
    monkeypatch.setattr(vv, "_ACTIVE_FROZEN_WORKER", None)


def test_reexec_rects_failure_fails_closed_as_failed_check(tmp_path, monkeypatch):
    text_pdf = tmp_path / "text.pdf"
    _text_pdf(text_pdf, white=False)
    monkeypatch.delenv("DPO_INPROCESS_RENDER", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(vv, "_ACTIVE_FROZEN_WORKER", None)
    monkeypatch.setattr(
        vv, "render_grey_safe", lambda *a, **k: np.full((20, 20), 255, dtype=np.uint8)
    )

    def too_large(**kwargs):
        raise TimeoutError("PDFium job timed out")

    monkeypatch.setattr(vv, "_run_frozen_reexec_job", too_large)
    r = check_page_visual(
        str(text_pdf), str(text_pdf), 1, limits_for_preset("good"), compare_sample_text=False
    )
    assert not r.ok
    assert r.text_ink_check_failed
    assert not r.text_ink_partly_checked


def test_spawn_rects_timeout_fails_closed_as_failed_check(tmp_path, monkeypatch):
    text_pdf = tmp_path / "text.pdf"
    _text_pdf(text_pdf, white=False)
    monkeypatch.delenv("DPO_INPROCESS_RENDER", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(
        vv, "render_grey_safe", lambda *a, **k: np.full((20, 20), 255, dtype=np.uint8)
    )

    def timed_out(*args, **kwargs):
        raise TimeoutError("PDFium job timed out")

    monkeypatch.setattr(vv, "_run_spawn_job", timed_out)
    r = check_page_visual(
        str(text_pdf), str(text_pdf), 1, limits_for_preset("good"), compare_sample_text=False
    )
    assert not r.ok
    assert r.text_ink_check_failed
    assert not r.text_ink_partly_checked


def test_worker_over_cap_marker_is_partly_checked(tmp_path, monkeypatch):
    # The worker stops at the raw cap and reports over_cap with a tiny payload
    # instead of serialising every rect: the page fails closed as over-cap.
    text_pdf = tmp_path / "text.pdf"
    _text_pdf(text_pdf, white=False)
    monkeypatch.setattr(
        vv,
        "_page_text_rects_inprocess",
        lambda *a, **k: {"rects": [], "crop": None, "rotation": 0, "over_cap": True},
    )
    payload = text_rects_safe(str(text_pdf), 0)
    assert payload is not None
    assert payload["over_cap"] is True
    out = tmp_path / "out.json"
    vv._execute_isolated_job("rects", str(text_pdf), 0, out, None)
    assert len(out.read_text(encoding="utf-8")) < 1000
    r = check_page_visual(
        str(text_pdf), str(text_pdf), 1, limits_for_preset("good"), compare_sample_text=False
    )
    assert not r.ok
    assert r.text_ink_partly_checked
    assert not r.text_ink_check_failed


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


def _multi_page_dense_pdf(path, *, white_page=None, pages=4) -> None:
    pdf = pikepdf.new()
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type1,
            BaseFont=pikepdf.Name.Helvetica,
            Encoding=pikepdf.Name.WinAnsiEncoding,
        )
    )
    for p in range(pages):
        page = pdf.add_blank_page(page_size=(612, 792))
        page.obj.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font),
            ProcSet=pikepdf.Array([pikepdf.Name.PDF, pikepdf.Name.Text]),
        )
        colour = b"1 1 1 rg " if p == white_page else b"0 g "
        parts = [colour + b"BT /F1 20 Tf 10 700 Td (HELLO) Tj ET\n"]
        for row in range(40):
            for col in range(40):
                x = 10 + col * 14.0
                y = 640 - row * 15.0
                parts.append(f"BT /F1 6 Tf 1 0 0 1 {x:.2f} {y:.2f} Tm (x) Tj ET\n".encode())
        page.obj.Contents = pdf.make_stream(b"".join(parts))
    pdf.save(path)
    pdf.close()


_TEST_CRASH_PAGE_ENV = "DPO_TEST_VISUAL_CRASH_PAGE"
_TEST_HANG_PAGE_ENV = "DPO_TEST_VISUAL_HANG_PAGE"


def _simulated_check_worker(task):
    """Test-only pool worker: crash or hang on the env-named page, else delegate."""
    import time as _time

    _ref, _cand, page_number, _limits, _cmp = task
    if os.environ.get(_TEST_CRASH_PAGE_ENV) == str(page_number):
        os._exit(2)
    if os.environ.get(_TEST_HANG_PAGE_ENV) == str(page_number):
        while True:
            _time.sleep(3600)
    return vv._check_page_worker(task)


def test_process_pool_matches_serial_per_page_results(tmp_path, monkeypatch):
    # The process pool must give exactly the serial per-page results.
    ref = tmp_path / "pool_ref.pdf"
    cand = tmp_path / "pool_cand.pdf"
    _multi_page_dense_pdf(ref)
    _multi_page_dense_pdf(cand, white_page=2)
    limits = limits_for_preset("best")
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 0)
    failed_serial, serial = vv.find_failing_pages(
        str(ref), str(cand), limits, compare_sample_text=False
    )
    pools = {"count": 0}
    original_new_pool = vv._new_check_pool

    def counting_pool(helpers):
        pools["count"] += 1
        return original_new_pool(helpers)

    monkeypatch.setattr(vv, "_new_check_pool", counting_pool)
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 2)
    failed_pooled, pooled = vv.find_failing_pages(
        str(ref), str(cand), limits, compare_sample_text=False
    )
    assert pools["count"] == 1
    assert failed_serial == failed_pooled == [3]
    assert pooled == serial


def test_process_pool_worker_crash_fails_only_that_page(tmp_path, monkeypatch):
    # A worker that dies on a page never delivers a result: the per-page
    # deadline must bound the wait, that page fails closed, and every other
    # page keeps its serial result (rerun on the thread path).
    import time

    ref = tmp_path / "crash_ref.pdf"
    cand = tmp_path / "crash_cand.pdf"
    _multi_page_dense_pdf(ref)
    _multi_page_dense_pdf(cand)
    limits = limits_for_preset("best")
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 0)
    _failed_serial, serial = vv.find_failing_pages(
        str(ref), str(cand), limits, compare_sample_text=False
    )
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 2)
    monkeypatch.setattr(vv, "_CHECK_PAGE_DEADLINE_S", 3.0)
    monkeypatch.setattr(vv, "_CHECK_PAGE_WORKER", _simulated_check_worker)
    monkeypatch.setenv(_TEST_CRASH_PAGE_ENV, "3")
    start = time.monotonic()
    failed, results = vv.find_failing_pages(
        str(ref), str(cand), limits, compare_sample_text=False
    )
    assert time.monotonic() - start < 30
    assert failed == [3]
    by_page = {r.page: r for r in results}
    assert by_page[3].ok is False
    assert by_page[3].reason == "check worker crashed"
    assert not by_page[3].text_ink_lost
    assert not by_page[3].text_ink_check_failed
    for page_number in (1, 2, 4):
        assert by_page[page_number] == serial[page_number - 1]


def test_process_pool_worker_hang_times_out_and_fails_closed(tmp_path, monkeypatch):
    import time

    ref = tmp_path / "hang_ref.pdf"
    cand = tmp_path / "hang_cand.pdf"
    _multi_page_dense_pdf(ref)
    _multi_page_dense_pdf(cand)
    limits = limits_for_preset("best")
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 0)
    _failed_serial, serial = vv.find_failing_pages(
        str(ref), str(cand), limits, compare_sample_text=False
    )
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 2)
    monkeypatch.setattr(vv, "_CHECK_PAGE_DEADLINE_S", 3.0)
    monkeypatch.setattr(vv, "_CHECK_PAGE_WORKER", _simulated_check_worker)
    monkeypatch.setenv(_TEST_HANG_PAGE_ENV, "2")
    start = time.monotonic()
    failed, results = vv.find_failing_pages(
        str(ref), str(cand), limits, compare_sample_text=False
    )
    assert time.monotonic() - start < 30
    assert failed == [2]
    by_page = {r.page: r for r in results}
    assert by_page[2].ok is False
    assert by_page[2].reason == "page check timed out"
    for page_number in (1, 3, 4):
        assert by_page[page_number] == serial[page_number - 1]
    assert vv._CHECK_POOL is None


def test_cancel_during_worker_hang_stops_promptly_without_orphans(tmp_path, monkeypatch):
    import time

    from drawing_pdf_optimiser.errors import OptimiseCancelled

    ref = tmp_path / "cancel_hang_ref.pdf"
    cand = tmp_path / "cancel_hang_cand.pdf"
    _multi_page_dense_pdf(ref)
    _multi_page_dense_pdf(cand)
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 2)
    monkeypatch.setattr(vv, "_CHECK_PAGE_WORKER", _simulated_check_worker)
    monkeypatch.setenv(_TEST_HANG_PAGE_ENV, "1")
    pool_pids = []
    original_new_pool = vv._new_check_pool

    def recording_pool(helpers):
        pool = original_new_pool(helpers)
        pool_pids.extend(w.pid for w in pool._pool if w.pid is not None)
        return pool

    monkeypatch.setattr(vv, "_new_check_pool", recording_pool)
    state = {"cancel": False}

    def progress(_frac, _msg):
        state["cancel"] = True

    start = time.monotonic()
    with pytest.raises(OptimiseCancelled):
        vv.find_failing_pages(
            str(ref),
            str(cand),
            limits_for_preset("best"),
            compare_sample_text=False,
            progress=progress,
            cancel=lambda: state["cancel"],
        )
    assert time.monotonic() - start < 30
    assert vv._CHECK_POOL is None
    for pid in pool_pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_terminate_before_pass_starts_is_not_cleared(tmp_path, monkeypatch):
    # A terminate that lands just after the pass snapshot, while its pool
    # is starting, must stop the pass instead of being cleared by setup.
    # The generation counter keeps the late terminate visible to the pass
    # that snapshotted the older value.
    from drawing_pdf_optimiser.errors import OptimiseCancelled

    ref = tmp_path / "term_ref.pdf"
    cand = tmp_path / "term_cand.pdf"
    _multi_page_dense_pdf(ref)
    _multi_page_dense_pdf(cand)
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 2)
    original_new_pool = vv._new_check_pool

    def terminating_pool(helpers):
        pool = original_new_pool(helpers)
        # External terminate lands after the pass snapshot, before the
        # pool is registered or any work is submitted.
        vv.terminate_active_visual_helpers()
        return pool

    monkeypatch.setattr(vv, "_new_check_pool", terminating_pool)
    generation_before = vv._CHECK_POOL_TERMINATE_GENERATION
    with pytest.raises(OptimiseCancelled):
        vv.find_failing_pages(
            str(ref), str(cand), limits_for_preset("best"), compare_sample_text=False
        )
    assert vv._CHECK_POOL_TERMINATE_GENERATION == generation_before + 1
    assert vv._CHECK_POOL is None


def test_terminate_check_pool_after_crash_is_bounded():
    # Termination must finish within a bound even when workers ignore the
    # terminate request and join would never return on its own: survivors
    # are killed and waiting stops.
    import time

    class FakeProc:
        pid = 424242
        killed = False

        def is_alive(self):
            return not self.killed

        def kill(self):
            self.killed = True

    class FakePool:
        def __init__(self):
            self._pool = [FakeProc()]
            self.terminated = False

        def terminate(self):
            self.terminated = True

        def join(self):
            return None

    fake = FakePool()
    start = time.monotonic()
    vv._terminate_check_pool(fake)
    assert time.monotonic() - start < 15
    assert fake.terminated
    assert fake._pool[0].killed


def _new_recycled_pool(helpers, registry=None):
    """Check pool that recycles each worker after one task (clean exit 0)."""
    ctx = vv.mp.get_context("spawn")
    return ctx.Pool(
        processes=helpers,
        initializer=vv._init_check_worker,
        initargs=(registry,),
        maxtasksperchild=1,
    )


def test_process_pool_crash_after_worker_recycle_is_labelled_crashed(
    tmp_path, monkeypatch
):
    # With maxtasksperchild=1 every worker is replaced after a clean exit,
    # so the original pids are all gone by the crash page and a pid-only
    # check cannot tell crash from recycle (and never works on Windows).
    # Tracking exit codes of every worker object seen labels it crashed.
    import time

    ref = tmp_path / "recycle_crash_ref.pdf"
    cand = tmp_path / "recycle_crash_cand.pdf"
    _multi_page_dense_pdf(ref)
    _multi_page_dense_pdf(cand)
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 2)
    monkeypatch.setattr(vv, "_CHECK_PAGE_DEADLINE_S", 6.0)
    monkeypatch.setattr(vv, "_CHECK_PAGE_WORKER", _simulated_check_worker)
    monkeypatch.setattr(vv, "_new_check_pool", _new_recycled_pool)
    monkeypatch.setenv(_TEST_CRASH_PAGE_ENV, "4")
    monkeypatch.delenv(_TEST_HANG_PAGE_ENV, raising=False)
    start = time.monotonic()
    failed, results = vv.find_failing_pages(
        str(ref), str(cand), limits_for_preset("best"), compare_sample_text=False
    )
    assert time.monotonic() - start < 60
    assert failed == [4]
    by_page = {r.page: r for r in results}
    assert by_page[4].ok is False
    assert by_page[4].reason == "check worker crashed"
    for page_number in (1, 2, 3):
        assert by_page[page_number].ok, page_number


def test_process_pool_hang_after_worker_recycle_is_labelled_timeout(
    tmp_path, monkeypatch
):
    # Same recycle shape, but the replacement worker hangs instead of
    # crashing: every tracked exit code is clean or still running, so the
    # label must be a timeout, not a crash.
    import time

    ref = tmp_path / "recycle_hang_ref.pdf"
    cand = tmp_path / "recycle_hang_cand.pdf"
    _multi_page_dense_pdf(ref)
    _multi_page_dense_pdf(cand)
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 2)
    monkeypatch.setattr(vv, "_CHECK_PAGE_DEADLINE_S", 6.0)
    monkeypatch.setattr(vv, "_CHECK_PAGE_WORKER", _simulated_check_worker)
    monkeypatch.setattr(vv, "_new_check_pool", _new_recycled_pool)
    monkeypatch.setenv(_TEST_HANG_PAGE_ENV, "4")
    monkeypatch.delenv(_TEST_CRASH_PAGE_ENV, raising=False)
    start = time.monotonic()
    failed, results = vv.find_failing_pages(
        str(ref), str(cand), limits_for_preset("best"), compare_sample_text=False
    )
    assert time.monotonic() - start < 60
    assert failed == [4]
    by_page = {r.page: r for r in results}
    assert by_page[4].ok is False
    assert by_page[4].reason == "page check timed out"
    for page_number in (1, 2, 3):
        assert by_page[page_number].ok, page_number


def test_process_pool_mixed_crash_and_hang_labelled_per_page(
    tmp_path, monkeypatch
):
    # One in-flight page crashes its worker and the other hangs: the
    # crashed page must read as a crash and the hung page as a timeout,
    # not one pass-level label for both.
    import time

    ref = tmp_path / "mixed_ref.pdf"
    cand = tmp_path / "mixed_cand.pdf"
    _multi_page_dense_pdf(ref)
    _multi_page_dense_pdf(cand)
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 2)
    monkeypatch.setattr(vv, "_CHECK_PAGE_DEADLINE_S", 6.0)
    monkeypatch.setattr(vv, "_CHECK_PAGE_WORKER", _simulated_check_worker)
    monkeypatch.setenv(_TEST_CRASH_PAGE_ENV, "1")
    monkeypatch.setenv(_TEST_HANG_PAGE_ENV, "2")
    start = time.monotonic()
    failed, results = vv.find_failing_pages(
        str(ref), str(cand), limits_for_preset("best"), compare_sample_text=False
    )
    assert time.monotonic() - start < 60
    assert failed == [1, 2]
    by_page = {r.page: r for r in results}
    assert by_page[1].reason == "check worker crashed"
    assert by_page[2].reason == "page check timed out"
    for page_number in (3, 4):
        assert by_page[page_number].ok, page_number


def test_cancel_during_parallel_checks_stops_the_run(tmp_path, monkeypatch):
    import time

    from drawing_pdf_optimiser.errors import OptimiseCancelled

    ref = tmp_path / "cancel_ref.pdf"
    cand = tmp_path / "cancel_cand.pdf"
    _multi_page_dense_pdf(ref)
    _multi_page_dense_pdf(cand)
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 2)
    state = {"cancel": False}

    def progress(_frac, _msg):
        state["cancel"] = True

    start = time.monotonic()
    with pytest.raises(OptimiseCancelled):
        vv.find_failing_pages(
            str(ref),
            str(cand),
            limits_for_preset("best"),
            compare_sample_text=False,
            progress=progress,
            cancel=lambda: state["cancel"],
        )
    assert time.monotonic() - start < 30
    assert vv._CHECK_POOL is None


def test_cancel_in_check_jobs_propagates_out_of_check_page(tmp_path, monkeypatch):
    # A cancel raised by the rects or render job must stop the run, not be
    # swallowed into a failed page by the broad excepts in check_page_visual.
    from drawing_pdf_optimiser.errors import OptimiseCancelled

    text_pdf = tmp_path / "text.pdf"
    _text_pdf(text_pdf, white=False)

    def cancelling(*args, **kwargs):
        raise OptimiseCancelled()

    monkeypatch.setattr(vv, "text_rects_safe", cancelling)
    with pytest.raises(OptimiseCancelled):
        check_page_visual(
            str(text_pdf), str(text_pdf), 1, limits_for_preset("good"), compare_sample_text=False
        )

    class CancelledError(Exception):
        pass

    def foreign_cancel(*args, **kwargs):
        raise CancelledError("stop")

    monkeypatch.setattr(vv, "text_rects_safe", foreign_cancel)
    with pytest.raises(CancelledError):
        check_page_visual(
            str(text_pdf), str(text_pdf), 1, limits_for_preset("good"), compare_sample_text=False
        )

    monkeypatch.setattr(vv, "render_grey_safe", cancelling)
    with pytest.raises(OptimiseCancelled):
        check_page_visual(
            str(text_pdf), str(text_pdf), 1, limits_for_preset("good"), compare_sample_text=False
        )


def _reference_ink_lost_box_by_box(ref, cand, rects, height, width) -> bool:
    # The pre-vectorisation algorithm: map each rect to pixels, then sum each
    # distinct box one at a time by slicing the ink masks.
    boxes = []
    seen = set()
    for left, bottom, right, top in rects:
        x0 = max(0, int(left) - 2)
        x1 = min(width, int(np.ceil(right)) + 2)
        y0 = max(0, int(height - top) - 2)
        y1 = min(height, int(np.ceil(height - bottom)) + 2)
        if x1 <= x0 or y1 <= y0:
            continue
        box = (x0, y0, x1, y1)
        if box in seen:
            continue
        seen.add(box)
        boxes.append(box)
    ref_ink = ref < vv._TEXT_INK_GREY
    preserved_mask = ref_ink & (cand < vv._TEXT_INK_GREY)
    for x0, y0, x1, y1 in boxes:
        ref_count = int(ref_ink[y0:y1, x0:x1].sum())
        if ref_count < vv._TEXT_INK_MIN_REF_PX:
            continue
        preserved = int(preserved_mask[y0:y1, x0:x1].sum())
        if preserved < vv._TEXT_INK_MIN_PRESERVED * ref_count and ref_count - preserved >= vv._TEXT_INK_MIN_LOSS_PX:
            return True
    return False


def test_vectorised_ink_check_matches_box_by_box_loop():
    # Random box sets: the vectorised check must match the old per-box loop
    # outcome exactly (bit-identical pass/fail).
    rng = np.random.default_rng(20261212)
    for _trial in range(40):
        height, width = 60, 80
        ref = np.where(rng.random((height, width)) < 0.35, 0, 255).astype(np.uint8)
        cand = ref.copy()
        erase = rng.random((height, width)) < 0.25
        cand[erase] = 255
        rects = []
        for _i in range(int(rng.integers(0, 40))):
            x = float(rng.uniform(-5, width))
            y = float(rng.uniform(-5, height))
            rects.append([x, y, x + float(rng.uniform(1, 20)), y + float(rng.uniform(1, 12))])
        if rects and rng.random() < 0.5:
            rects.append(list(rects[0]))
        payload = {"rects": rects, "crop": [0, 0, width, height], "rotation": 0}
        lost, partly, failed = _text_ink_check(ref, cand, payload, 72)
        assert partly is False
        assert failed is False
        assert lost == _reference_ink_lost_box_by_box(ref, cand, rects, height, width)


def test_pixel_failed_page_skips_the_ink_check(tmp_path, monkeypatch):
    # Short-circuit: a page already failing on pixel count falls back anyway,
    # so the ink check (and its rects fetch) must not run for it.
    ref = tmp_path / "dense.pdf"
    _dense_text_pdf(ref)
    cand = tmp_path / "blank.pdf"
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    pdf.save(cand)
    pdf.close()
    calls = {"count": 0}
    original = vv._text_ink_check

    def counting(*args, **kwargs):
        calls["count"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(vv, "_text_ink_check", counting)
    r = check_page_visual(
        str(ref), str(cand), 1, limits_for_preset("good"), compare_sample_text=False
    )
    assert not r.ok
    assert r.reason == "render beyond 1 px tolerance"
    assert calls["count"] == 0
    assert not r.text_ink_lost
    assert not r.text_ink_check_failed
