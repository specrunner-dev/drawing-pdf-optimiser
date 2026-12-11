"""Colour operators elide() does not model must forget the tracked fill/stroke colour.

Synthetic only: no real drawing PDFs. The end-to-end case builds a page that sets black
with k, paints with a Separation colour, then sets the same black with k again. Before the
fix the second k looked redundant, was dropped, and the last box came out in the Separation
colour (nearly white), which is how table text vanished on a real drawing set.
"""
from __future__ import annotations

import os
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
import pytest

from drawing_pdf_optimiser import cadcomp as C
from drawing_pdf_optimiser import native

BLACK_K = ("0 0 0 1 k", "k")
BLACK_K_LINE = "0 0 0 1 k"


def _elide_py(seq):
    lines, _state = C.elide(list(seq), ({}, []))
    return lines


def _fill_seq(middle):
    return [
        BLACK_K,
        ("10 10 50 30 re", "re"),
        ("f", "f"),
        *middle,
        ("70 10 50 30 re", "re"),
        ("f", "f"),
        BLACK_K,
        ("130 10 50 30 re", "re"),
        ("f", "f"),
    ]


def _stroke_seq(middle):
    return [
        ("0 0 0 1 K", "K"),
        ("10 10 m", "m"),
        ("60 10 l", "l"),
        ("S", "S"),
        *middle,
        ("10 30 m", "m"),
        ("60 30 l", "l"),
        ("S", "S"),
        ("0 0 0 1 K", "K"),
        ("10 50 m", "m"),
        ("60 50 l", "l"),
        ("S", "S"),
    ]


FILL_CASES = {
    "cs_then_scn": _fill_seq([("/CS0 cs", "cs"), ("1 scn", "scn")]),
    "cs_then_sc": _fill_seq([("/CS0 cs", "cs"), ("1 sc", "sc")]),
    "bare_scn": _fill_seq([("0.3 scn", "scn")]),
}
STROKE_CASES = {
    "CS_then_SCN": _stroke_seq([("/CS0 CS", "CS"), ("1 SCN", "SCN")]),
}


@pytest.mark.parametrize("seq", list(FILL_CASES.values()), ids=list(FILL_CASES))
def test_fill_colour_forgotten_at_colour_operator(seq):
    lines = _elide_py(seq)
    # The k after the Separation colour change is not redundant any more: keeping it is
    # what stops the following fill coming out in the Separation colour.
    assert lines.count(BLACK_K_LINE) == 2
    assert "/CS0 cs" in lines or "scn" in lines[-1] or " scn" in " ".join(lines)


@pytest.mark.parametrize("seq", list(STROKE_CASES.values()), ids=list(STROKE_CASES))
def test_stroke_colour_forgotten_at_colour_operator(seq):
    lines = _elide_py(seq)
    assert lines.count("0 0 0 1 K") == 2


def test_truly_redundant_k_is_still_dropped():
    seq = _fill_seq([])
    lines = _elide_py(seq)
    assert lines.count(BLACK_K_LINE) == 1


def test_gs_keeps_pending_line_state_set_before_it():
    # Real pattern from drawing files: stroke colour, width and miter limit are set,
    # then gs runs before any painting. Those setters have not been emitted yet when
    # gs is reached, so forgetting the keys before flushing would lose them and the
    # stroke would render at the default width. They must come out before the gs line.
    seq = [
        ("0 0 0 1 K", "K"),
        ("8 w", "w"),
        ("4 M", "M"),
        ("/GS0 gs", "gs"),
        ("10 50 m", "m"),
        ("190 50 l", "l"),
        ("S", "S"),
    ]
    lines = _elide_py(seq)
    assert "8 w" in lines
    assert "4 M" in lines
    assert lines.index("8 w") < lines.index("/GS0 gs")
    assert lines.index("4 M") < lines.index("/GS0 gs")


def test_gs_forgets_line_state_keys():
    # gs can set width, cap, join, miter limit and dash through an ExtGState, so a repeated
    # w after gs must be emitted even though the same w was set before gs.
    seq = [
        ("2 w", "w"),
        ("10 10 m", "m"),
        ("60 10 l", "l"),
        ("S", "S"),
        ("/GS0 gs", "gs"),
        ("10 30 m", "m"),
        ("60 30 l", "l"),
        ("S", "S"),
        ("2 w", "w"),
        ("10 50 m", "m"),
        ("60 50 l", "l"),
        ("S", "S"),
    ]
    lines = _elide_py(seq)
    assert lines.count("2 w") == 2
    assert "/GS0 gs" in lines


def _segments_result(seq, *, rust: bool):
    chunks = [(0, len(seq))]
    cfg = {"elide": True}
    if rust:
        from drawing_pdf_optimiser import native_linework as R

        return R.segments_for_page(list(seq), chunks, [1], cfg)
    return C._segments_for_page.python(list(seq), chunks, [1], cfg)


ALL_UNIT_SEQS = (
    list(FILL_CASES.values())
    + list(STROKE_CASES.values())
    + [
        _fill_seq([]),
        [
            ("0 0 0 1 K", "K"),
            ("8 w", "w"),
            ("4 M", "M"),
            ("/GS0 gs", "gs"),
            ("10 50 m", "m"),
            ("190 50 l", "l"),
            ("S", "S"),
        ],
        [
            ("2 w", "w"),
            ("10 10 m", "m"),
            ("60 10 l", "l"),
            ("S", "S"),
            ("/GS0 gs", "gs"),
            ("10 30 m", "m"),
            ("60 30 l", "l"),
            ("S", "S"),
            ("2 w", "w"),
            ("10 50 m", "m"),
            ("60 50 l", "l"),
            ("S", "S"),
        ],
    ]
)


def test_rust_segments_match_python_on_colour_ops():
    if native.ext is None:
        if os.environ.get("DPO_REQUIRE_RUST") == "1":
            raise RuntimeError("DPO_REQUIRE_RUST=1 but the dpo_rust extension did not import")
        pytest.skip("dpo_rust extension not installed")
    for seq in ALL_UNIT_SEQS:
        py_out = _segments_result(seq, rust=False)
        rust_out = _segments_result(seq, rust=True)
        assert rust_out == py_out


def _separation_pdf(path: Path) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 100))
    tint = pdf.make_indirect(
        pikepdf.Dictionary(
            FunctionType=2,
            Domain=pikepdf.Array([0, 1]),
            Range=pikepdf.Array([0, 0, 0, 0, 0, 0, 0, 0.08]),
            C0=pikepdf.Array([0, 0, 0, 0]),
            C1=pikepdf.Array([0, 0, 0, 0.08]),
            N=1,
        )
    )
    colour_space = pdf.make_indirect(
        pikepdf.Array(
            [
                pikepdf.Name.Separation,
                pikepdf.Name("/Spot"),
                pikepdf.Name.DeviceCMYK,
                tint,
            ]
        )
    )
    page.obj.Resources = pikepdf.Dictionary(
        ColorSpace=pikepdf.Dictionary(CS0=colour_space),
        ProcSet=pikepdf.Array([pikepdf.Name.PDF]),
    )
    # Box A in black (k), box B at full tint of a spot colour that renders almost white
    # (8% black), then black again with k. The last k must survive elision.
    content = (
        b"0 0 0 1 k 10 10 50 30 re f "
        b"/CS0 cs 1 scn 70 10 50 30 re f "
        b"0 0 0 1 k 130 10 50 30 re f\n"
    )
    page.obj.Contents = pdf.make_stream(content)
    pdf.save(path)
    pdf.close()


def _grey_pixels(path: Path):
    doc = pdfium.PdfDocument(str(path))
    try:
        bitmap = doc[0].render(scale=1.0, rev_byteorder=True)
        return bitmap.to_pil().convert("L")
    finally:
        doc.close()


def _box_grey(path: Path, centre_x_pt: float) -> int:
    # 200x100 pt page rendered at scale 1: one point is one pixel, y is measured from
    # the top, and the boxes sit at y 10..40 pt from the bottom, centre 25 pt.
    img = _grey_pixels(path)
    return int(img.getpixel((round(centre_x_pt), 100 - 1 - 25)))


@pytest.mark.parametrize(
    "rust_flag,elide_on",
    [("0", True), ("1", True), ("0", False)],
    ids=["python_elide", "rust_elide", "python_no_elide"],
)
def test_third_box_stays_black_after_separation(tmp_path, monkeypatch, rust_flag, elide_on):
    if rust_flag == "1" and native.ext is None:
        if os.environ.get("DPO_REQUIRE_RUST") == "1":
            raise RuntimeError("DPO_REQUIRE_RUST=1 but the dpo_rust extension did not import")
        pytest.skip("dpo_rust extension not installed")
    monkeypatch.setenv("DPO_RUST", rust_flag)
    monkeypatch.delenv("DPO_RUST_PIECES", raising=False)
    src = tmp_path / "sep.pdf"
    dst = tmp_path / "sep_out.pdf"
    _separation_pdf(src)
    # Sanity: the fixture itself paints box C black and box B almost white.
    assert _box_grey(src, 35) < 80
    assert _box_grey(src, 95) > 200
    assert _box_grey(src, 155) < 80

    C.run_cadcomp(str(src), str(dst), elide=elide_on, preset="good")
    assert _box_grey(dst, 35) < 80
    assert _box_grey(dst, 95) > 200
    # The regression: with the dropped k, box C took the Separation colour and was
    # almost white even though the content stream still said to fill a box there.
    assert _box_grey(dst, 155) < 80


def _gs_pdf(path: Path) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 100))
    extgstate = pdf.make_indirect(pikepdf.Dictionary(CA=1, ca=1))
    page.obj.Resources = pikepdf.Dictionary(
        ExtGState=pikepdf.Dictionary(GS0=extgstate),
        ProcSet=pikepdf.Array([pikepdf.Name.PDF]),
    )
    page.obj.Contents = pdf.make_stream(
        b"q 0 0 0 1 K 8 w /GS0 gs 10 50 m 190 50 l S Q\n"
    )
    pdf.save(path)
    pdf.close()


def _dark_rows(path: Path, x: int) -> int:
    img = _grey_pixels(path)
    return sum(1 for y in range(img.height) if img.getpixel((x, y)) < 128)


@pytest.mark.parametrize(
    "rust_flag",
    ["0", "1"],
    ids=["python_elide", "rust_elide"],
)
def test_line_width_survives_gs_before_painting(tmp_path, monkeypatch, rust_flag):
    if rust_flag == "1" and native.ext is None:
        if os.environ.get("DPO_REQUIRE_RUST") == "1":
            raise RuntimeError("DPO_REQUIRE_RUST=1 but the dpo_rust extension did not import")
        pytest.skip("dpo_rust extension not installed")
    monkeypatch.setenv("DPO_RUST", rust_flag)
    monkeypatch.delenv("DPO_RUST_PIECES", raising=False)
    src = tmp_path / "gs.pdf"
    dst = tmp_path / "gs_out.pdf"
    _gs_pdf(src)
    # 8 pt line at scale 1 is 8 dark pixel rows; losing the pending 8 w left 1 row.
    assert _dark_rows(src, 100) == 8
    C.run_cadcomp(str(src), str(dst), elide=True, preset="good")
    assert _dark_rows(dst, 100) == 8
