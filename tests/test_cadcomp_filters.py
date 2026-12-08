"""Cadcomp skips pages with unsupported content filters."""
from __future__ import annotations

import base64
import zlib
from pathlib import Path

import pikepdf
import pytest

from drawing_pdf_optimiser import cadcomp
from drawing_pdf_optimiser.content_limits import PAGE_CONTENT_UNREADABLE, PageContentUnreadable
from drawing_pdf_optimiser.errors import user_message
from drawing_pdf_optimiser.pipeline import optimise


def _plain_page(pdf: pikepdf.Pdf, stream: bytes) -> None:
    page = pdf.add_blank_page(page_size=(400, 400))
    st = pdf.make_stream(stream, compress=True)
    page.obj.Contents = st


def _page_contents_fingerprint(page: pikepdf.Page) -> list[tuple[bytes, str]]:
    c = page.obj.Contents
    streams = list(c) if isinstance(c, pikepdf.Array) else [c]
    out: list[tuple[bytes, str]] = []
    for s in streams:
        filt = s.get("/Filter", None)
        if filt is None:
            tag = ""
        elif isinstance(filt, pikepdf.Array):
            tag = ",".join(str(x) for x in filt)
        else:
            tag = str(filt)
        out.append((s.read_raw_bytes(), tag))
    return out


def _ascii85_flate_stream(pdf: pikepdf.Pdf, plain: bytes) -> pikepdf.Object:
    encoded = base64.a85encode(zlib.compress(plain), adobe=True)
    st = pdf.make_stream(encoded)
    st.Filter = pikepdf.Array(
        [pikepdf.Name.ASCII85Decode, pikepdf.Name.FlateDecode]
    )
    return st


def _predictor_flate_stream(pdf: pikepdf.Pdf, plain: bytes) -> pikepdf.Object:
    st = pdf.make_stream(zlib.compress(plain))
    st.Filter = pikepdf.Name.FlateDecode
    st.DecodeParms = pikepdf.Dictionary({"/Predictor": 12})
    return st


@pytest.fixture
def mixed_filter_pdf(tmp_path: Path) -> tuple[Path, int]:
    plain = b"1 w 0 0 0 RG 10 10 m 300 300 l S\n"
    exotic = b"2 w 1 0 0 RG 20 20 m 200 200 l S\n"
    pdf = pikepdf.new()
    _plain_page(pdf, plain)
    page = pdf.add_blank_page(page_size=(400, 400))
    page.obj.Contents = _ascii85_flate_stream(pdf, exotic)
    path = tmp_path / "mixed_ascii85.pdf"
    pdf.save(path)
    pdf.close()
    return path, 1


@pytest.fixture
def predictor_filter_pdf(tmp_path: Path) -> tuple[Path, int]:
    plain = b"1 w 0 0 0 RG 10 10 m 300 300 l S\n"
    exotic = b"1 w 0.5 0 0 RG 30 30 m 250 250 l S\n"
    pdf = pikepdf.new()
    _plain_page(pdf, plain)
    page = pdf.add_blank_page(page_size=(400, 400))
    page.obj.Contents = _predictor_flate_stream(pdf, exotic)
    path = tmp_path / "mixed_predictor.pdf"
    pdf.save(path)
    pdf.close()
    return path, 1


def test_truncated_flate_page_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        "drawing_pdf_optimiser.cadcomp.choose_cadcomp_workers", lambda **_: 0
    )
    good = b"1 w 0 0 0 RG 10 10 m 100 100 l S\n"
    bad_plain = b"2 w 1 0 0 RG 20 20 m 200 200 l S\n"
    bad = zlib.compress(bad_plain)[:-8]
    pdf = pikepdf.new()
    p0 = pdf.add_blank_page(page_size=(400, 400))
    p0.obj.Contents = pdf.make_stream(zlib.compress(good))
    p1 = pdf.add_blank_page(page_size=(400, 400))
    st = pdf.make_stream(bad)
    st.Filter = pikepdf.Name.FlateDecode
    p1.obj.Contents = st
    src = tmp_path / "trunc.pdf"
    out = tmp_path / "out.pdf"
    pdf.save(src)
    pdf.close()
    cadcomp.run_cadcomp(str(src), str(out))
    assert out.is_file()
    with pikepdf.open(src) as ref, pikepdf.open(out) as after:
        assert _page_contents_fingerprint(after.pages[1]) == _page_contents_fingerprint(
            ref.pages[1]
        )


def test_unreadable_message():
    assert user_message(PageContentUnreadable()) == PAGE_CONTENT_UNREADABLE


@pytest.mark.parametrize(
    "fixture_name",
    ["mixed_filter_pdf", "predictor_filter_pdf"],
)
def test_cadcomp_skips_exotic_page(fixture_name: str, request: pytest.FixtureRequest, tmp_path: Path):
    src, exotic_pi = request.getfixturevalue(fixture_name)
    with pikepdf.open(src) as before:
        before_sig = _page_contents_fingerprint(before.pages[exotic_pi])
        plain_sig = _page_contents_fingerprint(before.pages[0])

    out = tmp_path / "out.pdf"
    cadcomp.run_cadcomp(str(src), str(out))
    assert out.is_file()

    with pikepdf.open(out) as after:
        assert _page_contents_fingerprint(after.pages[exotic_pi]) == before_sig
        assert _page_contents_fingerprint(after.pages[0]) != plain_sig


def test_pipeline_optimises_good_with_exotic_page(
    mixed_filter_pdf, tmp_path: Path
):
    src, exotic_pi = mixed_filter_pdf
    with pikepdf.open(src) as before:
        exotic_sig = _page_contents_fingerprint(before.pages[exotic_pi])

    out = tmp_path / "good.pdf"
    result = optimise(str(src), str(out), preset="good")
    assert result.success
    assert out.is_file()

    with pikepdf.open(out) as after:
        assert _page_contents_fingerprint(after.pages[exotic_pi]) == exotic_sig