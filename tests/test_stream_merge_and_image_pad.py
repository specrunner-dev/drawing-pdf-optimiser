"""Lossless stream merge and truncated-image padding."""
from __future__ import annotations

import io
import os
import re
import secrets
import time
import tracemalloc
import zlib
from pathlib import Path

import deflate
import pikepdf
import pytest
from PIL import Image

from drawing_pdf_optimiser import optimise
from drawing_pdf_optimiser.images import (
    _bounded_inflate_cap,
    _pdfimage_as_pil_maybe_padded,
    _read_bounded_image_stream,
    decode_base,
    decode_stencil,
    expected_decoded_image_bytes,
    run_image_step,
)
from pikepdf.exceptions import ImageDecompressionError
from drawing_pdf_optimiser.pdf_access import PdfAccess, classify_pdf_access
from drawing_pdf_optimiser.presets import PRESETS
from drawing_pdf_optimiser.stream_merge import merge_identical_streams, run_stream_merge
from drawing_pdf_optimiser.verify_checks import verify_output
from drawing_pdf_optimiser.visual_verify import check_page_visual, limits_for_preset
from tests.conftest import _make_page_with_image


def _font_file_stream(pdf: pikepdf.Pdf, payload: bytes) -> pikepdf.Object:
    st = pdf.make_indirect(pikepdf.Stream(pdf, payload))
    st.Filter = pikepdf.Name.FlateDecode
    return st


def _font_with_file(
    pdf: pikepdf.Pdf, name: str, font_file: pikepdf.Object
) -> pikepdf.Object:
    fd = pdf.make_indirect(
        pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name.FontDescriptor,
                "/FontName": pikepdf.Name(name),
                "/FontFile2": font_file,
                "/Flags": 4,
                "/ItalicAngle": 0,
                "/Ascent": 800,
                "/Descent": -200,
                "/CapHeight": 700,
                "/StemV": 80,
            }
        )
    )
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name.Font,
                "/Subtype": pikepdf.Name.TrueType,
                "/BaseFont": pikepdf.Name(name),
                "/FirstChar": 32,
                "/LastChar": 32,
                "/Widths": pikepdf.Array([600]),
                "/FontDescriptor": fd,
                "/Encoding": pikepdf.Name.WinAnsiEncoding,
            }
        )
    )
    return font


def _duplicate_stream_pdf(path: Path) -> None:
    pdf = pikepdf.new()
    font_blob = bytes(deflate.zlib_compress(bytes(range(256)) * 8, 6))
    shared_font = _font_file_stream(pdf, font_blob)
    dup_fonts = [
        _font_with_file(pdf, f"/F{i}", shared_font if i == 0 else _font_file_stream(pdf, font_blob))
        for i in range(4)
    ]
    for i in range(1, 4):
        dup_fonts[i]  # keep references

    pil = Image.new("RGB", (320, 200), color=(20, 140, 200))
    buf = io.BytesIO()
    pil.save(buf, format="JPEG", quality=92)
    img_data = buf.getvalue()
    img_a = pdf.make_indirect(
        pikepdf.Stream(
            pdf,
            img_data,
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=320,
            Height=200,
            ColorSpace=pikepdf.Name.DeviceRGB,
            BitsPerComponent=8,
            Filter=pikepdf.Name.DCTDecode,
        )
    )
    img_b = pdf.make_indirect(
        pikepdf.Stream(
            pdf,
            img_data,
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=320,
            Height=200,
            ColorSpace=pikepdf.Name.DeviceRGB,
            BitsPerComponent=8,
            Filter=pikepdf.Name.DCTDecode,
        )
    )
    fonts = pikepdf.Dictionary({f"/F{i}": dup_fonts[i] for i in range(4)})
    xobjs = pikepdf.Dictionary({"/Im0": img_a, "/Im1": img_b})
    scale = (4 * 72) / 320
    content = (
        f"BT /F0 24 Tf 72 720 Td (Label) Tj ET\n"
        f"q {scale * 320} 0 0 {scale * 200} 72 400 cm /Im0 Do Q\n"
        f"q {scale * 320} 0 0 {scale * 200} 72 200 cm /Im1 Do Q\n"
    ).encode()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.obj.Resources = pikepdf.Dictionary({"/Font": fonts, "/XObject": xobjs})
    page.obj.Contents = pdf.make_stream(content)
    pdf.save(path, compress_streams=False)


def _count_indirect_font_files(pdf: pikepdf.Pdf) -> int:
    n = 0
    for o in pdf.objects:
        if isinstance(o, pikepdf.Dictionary) and o.get("/FontFile2") is not None:
            n += 1
    return n


def _unique_font_file_objgens(pdf: pikepdf.Pdf) -> set[tuple[int, int]]:
    out: set[tuple[int, int]] = set()
    for o in pdf.objects:
        if isinstance(o, pikepdf.Dictionary) and o.get("/FontFile2") is not None:
            out.add(o.FontFile2.objgen)
    return out


def test_merge_duplicate_font_and_image_streams_smaller_and_lossless(tmp_path: Path) -> None:
    src = tmp_path / "dup_streams.pdf"
    _duplicate_stream_pdf(src)
    raw_size = src.stat().st_size

    out = tmp_path / "dup_streams-optimised.pdf"
    r = optimise(str(src), str(out), preset="good", verify=True)
    assert r.success, r.message
    assert out.stat().st_size < raw_size
    assert verify_output(str(src), str(out)).ok

    with pikepdf.open(src) as before:
        before_refs = _unique_font_file_objgens(before)
    with pikepdf.open(out) as after:
        after_refs = _unique_font_file_objgens(after)
    assert len(before_refs) > 1
    assert len(after_refs) == 1

    vis = check_page_visual(str(src), str(out), 1, limits_for_preset("good"))
    assert vis.ok
    assert vis.text_same

    with pikepdf.open(src) as dup_pdf:
        stats = merge_identical_streams(dup_pdf)
    assert stats["stream_objects_replaced_decoded"] == 0
    assert stats["stream_objects_replaced_raw"] >= 3


def test_different_streams_not_merged(tmp_path: Path) -> None:
    pdf = pikepdf.new()
    a = pdf.make_indirect(pikepdf.Stream(pdf, b"alpha"))
    b = pdf.make_indirect(pikepdf.Stream(pdf, b"beta"))
    page = pdf.add_blank_page()
    page.obj.Contents = pdf.make_stream(b"")
    page.obj.Metadata = a
    page.obj.Thumb = b
    mid = tmp_path / "diff.pdf"
    pdf.save(mid)

    out = tmp_path / "merged.pdf"
    stats = run_stream_merge(str(mid), str(out))
    assert stats["stream_objects_replaced"] == 0


def test_same_decoded_bytes_different_decodeparms_not_merged() -> None:
    pdf = pikepdf.new()
    payload = b"same-payload-bytes-for-merge-test"
    raw = bytes(deflate.zlib_compress(payload, 6))
    s1 = pikepdf.Stream(pdf, raw, Filter=pikepdf.Name.FlateDecode)
    s1.DecodeParms = pikepdf.Dictionary({"/Predictor": 1})
    s1 = pdf.make_indirect(s1)
    s2 = pikepdf.Stream(pdf, raw, Filter=pikepdf.Name.FlateDecode)
    s2.DecodeParms = pikepdf.Dictionary({"/Predictor": 12})
    s2 = pdf.make_indirect(s2)
    page = pdf.add_blank_page()
    page.obj.PieceInfo = pikepdf.Dictionary({"/A": s1, "/B": s2})
    page.obj.Contents = pdf.make_stream(b"q Q\n")
    stats = merge_identical_streams(pdf)
    assert stats["stream_objects_replaced"] == 0


def test_encrypted_owner_restricted_with_stream_merge(tmp_path: Path, synthetic_vector_pdf: Path) -> None:
    locked = tmp_path / "locked.pdf"
    perms = pikepdf.Permissions(
        modify_other=False,
        modify_form=False,
        extract=False,
        print_lowres=True,
        print_highres=True,
    )
    enc = pikepdf.Encryption(
        user="",
        owner=secrets.token_urlsafe(24),
        R=6,
        allow=perms,
        aes=True,
    )
    with pikepdf.open(synthetic_vector_pdf) as pdf:
        pdf.save(locked, encryption=enc)
    assert classify_pdf_access(locked) == PdfAccess.PERMISSION_LOCKED
    out = tmp_path / "locked-opt.pdf"
    r = optimise(
        str(locked),
        str(out),
        preset="good",
        verify=False,
        continue_on_locked=lambda _n: True,
    )
    assert r.success, r.message
    with pikepdf.open(out) as pdf:
        assert pdf.is_encrypted
        assert pdf.allow == perms


def test_stream_merge_scales_to_thousands_of_pages(tmp_path: Path) -> None:
    pdf = pikepdf.new()
    for _ in range(2000):
        page = pdf.add_blank_page(page_size=(200, 200))
        page.obj.Contents = pdf.make_stream(b"q Q\n")
    src = tmp_path / "two_thousand.pdf"
    pdf.save(src)
    out = tmp_path / "two_thousand_merged.pdf"
    t0 = time.monotonic()
    run_stream_merge(str(src), str(out))
    elapsed = time.monotonic() - t0
    assert elapsed < 5.0, f"merge took {elapsed:.2f}s"


def test_stream_merge_skips_oversize_flate_bomb(tmp_path: Path) -> None:
    pdf = pikepdf.new()
    huge = bytes([0]) * (70 * 1024 * 1024)
    comp = zlib.compress(huge, 1)
    assert len(comp) < 2 * 1024 * 1024
    bomb = pdf.make_indirect(
        pikepdf.Stream(
            pdf,
            comp,
            Filter=pikepdf.Name.FlateDecode,
        )
    )
    page = pdf.add_blank_page()
    page.obj.Contents = pdf.make_stream(b"q Q\n")
    page.obj.Metadata = bomb
    src = tmp_path / "bomb.pdf"
    pdf.save(src)
    out = tmp_path / "out.pdf"
    stats = run_stream_merge(str(src), str(out))
    assert stats["stream_objects_replaced"] == 0
    assert stats["stream_candidates_skipped"] >= 1


def test_truncated_gray_image_resampled_on_best(tmp_path: Path) -> None:
    w, h = 1200, 800
    raw = bytes([200] * (w * h))
    data = bytes(deflate.zlib_compress(raw[:-2], 12))
    pdf = pikepdf.new()
    img = pdf.make_indirect(
        pikepdf.Stream(
            pdf,
            data,
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=w,
            Height=h,
            ColorSpace=pikepdf.Name.DeviceGray,
            BitsPerComponent=8,
            Filter=pikepdf.Name.FlateDecode,
        )
    )
    scale = (4 * 72) / w
    page = pdf.add_blank_page(page_size=(612, 792))
    page.obj.Resources = pikepdf.Dictionary(
        {"/XObject": pikepdf.Dictionary({"/Im0": img})}
    )
    page.obj.Contents = pdf.make_stream(
        f"q {scale * w} 0 0 {scale * h} 20 20 cm /Im0 Do Q\n".encode()
    )
    src = tmp_path / "gray_trim.pdf"
    pdf.save(src)
    out = tmp_path / "gray_trim_out.pdf"
    r = optimise(str(src), str(out), preset="best", verify=False)
    assert (r.details.get("images") or {}).get("resampled", 0) >= 1


def _truncated_flate_image_pdf(path: Path, *, trim: int) -> None:
    pdf = pikepdf.new()
    w, h = 1200, 800
    raw = bytes([90, 120, 60] * (w * h))
    data = bytes(deflate.zlib_compress(raw[: len(raw) - trim], 12))
    img = pikepdf.Stream(
        pdf,
        data,
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=w,
        Height=h,
        ColorSpace=pikepdf.Name.DeviceRGB,
        BitsPerComponent=8,
        Filter=pikepdf.Name.FlateDecode,
    )
    img = pdf.make_indirect(img)
    scale = (4 * 72) / w
    resources = pikepdf.Dictionary({"/XObject": pikepdf.Dictionary({"/Im0": img})})
    lines = [
        f"q {scale * w} 0 0 {scale * h} 50 50 cm /Im0 Do Q\n",
    ]
    for i in range(300):
        x = 10 + (i % 30) * 18.5
        y = 500 + (i // 30) * 12.0
        lines.append(f"0.2 w {x:.2f} {y:.2f} m {x + 14:.2f} {y:.2f} l S\n")
    page = pdf.add_blank_page(page_size=(612, 792))
    page.obj.Resources = resources
    page.obj.Contents = pdf.make_stream("".join(lines).encode())
    pdf.save(path, compress_streams=False)


def test_slightly_truncated_image_resampled_on_best(tmp_path: Path) -> None:
    src = tmp_path / "trim2.pdf"
    _truncated_flate_image_pdf(src, trim=2)
    out = tmp_path / "trim2-opt.pdf"
    with pikepdf.open(src) as before:
        img = next(
            o
            for o in before.objects
            if isinstance(o, pikepdf.Stream) and o.get("/Subtype") == pikepdf.Name.Image
        )
        before_len = len(img.read_raw_bytes())
        before_wh = (int(img.Width), int(img.Height))
    r = optimise(str(src), str(out), preset="best", verify=False)
    assert (r.details.get("images") or {}).get("resampled", 0) >= 1
    with pikepdf.open(out) as after:
        img2 = next(
            o
            for o in after.objects
            if isinstance(o, pikepdf.Stream) and o.get("/Subtype") == pikepdf.Name.Image
        )
        assert (int(img2.Width), int(img2.Height)) != before_wh or len(
            img2.read_raw_bytes()
        ) < before_len


def _flate_rgb_image_pdf(
    path: Path,
    *,
    raw: bytes,
    w: int,
    h: int,
    decode: list[float] | None = None,
) -> None:
    data = bytes(zlib.compress(raw, 6))
    pdf = pikepdf.new()
    kwargs: dict = {
        "Type": pikepdf.Name.XObject,
        "Subtype": pikepdf.Name.Image,
        "Width": w,
        "Height": h,
        "ColorSpace": pikepdf.Name.DeviceRGB,
        "BitsPerComponent": 8,
        "Filter": pikepdf.Name.FlateDecode,
    }
    if decode is not None:
        kwargs["Decode"] = pikepdf.Array(decode)
    img = pdf.make_indirect(pikepdf.Stream(pdf, data, **kwargs))
    page = pdf.add_blank_page(page_size=(200, 200))
    page.obj.Resources = pikepdf.Dictionary(
        {"/XObject": pikepdf.Dictionary({"/Im0": img})}
    )
    page.obj.Contents = pdf.make_stream(b"q 100 0 0 100 50 50 cm /Im0 Do Q\n")
    pdf.save(path)


def _pdf_flate_compress(data: bytes) -> bytes:
    comp = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=-zlib.MAX_WBITS)
    return comp.compress(data) + comp.flush()


def _corrupt_flate_tail(comp: bytes) -> bytes:
    raw = bytearray(comp)
    raw[-1] ^= 0xFF
    raw[-2] ^= 0xAA
    return bytes(raw)


def _png_predictor_inflated_rgb(
    pixels: bytes, w: int, h: int, *, optimum: bool = False
) -> bytes:
    row = w * 3
    raw = bytearray()
    for y in range(h):
        cur = pixels[y * row : (y + 1) * row]
        if y == 0 or not optimum:
            filt = 0
            row_data = cur
        else:
            filt = 1
            up = pixels[(y - 1) * row : y * row]
            row_data = bytes((c - u) & 0xFF for c, u in zip(cur, up))
        raw.append(filt)
        raw.extend(row_data)
    return zlib.compress(bytes(raw), 6)


def _predictor_rgb_image_stream(
    pdf: pikepdf.Pdf,
    pil: Image.Image,
    *,
    predictor: int,
) -> pikepdf.Stream:
    w, h = pil.size
    pixels = pil.tobytes()
    if predictor >= 10:
        comp = _png_predictor_inflated_rgb(pixels, w, h, optimum=predictor == 15)
        parms: dict = {
            "/Predictor": predictor,
            "/Colors": 3,
            "/BitsPerComponent": 8,
            "/Columns": w,
        }
    else:
        comp = zlib.compress(pixels, 6)
        parms = {"/Predictor": predictor}
    return pikepdf.Stream(
        pdf,
        comp,
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=w,
        Height=h,
        ColorSpace=pikepdf.Name.DeviceRGB,
        BitsPerComponent=8,
        Filter=pikepdf.Name.FlateDecode,
        DecodeParms=pikepdf.Dictionary(parms),
    )


def _flate_rgb_stream(
    pdf: pikepdf.Pdf, *, raw: bytes, w: int, h: int, compressed: bytes
) -> pikepdf.Stream:
    return pikepdf.Stream(
        pdf,
        compressed,
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=w,
        Height=h,
        ColorSpace=pikepdf.Name.DeviceRGB,
        BitsPerComponent=8,
        Filter=pikepdf.Name.FlateDecode,
    )


def test_bad_adler_two_bytes_short_pads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w, h = 10, 10
    full = bytes([10, 20, 30] * (w * h))
    short = full[: -2]
    comp = _corrupt_flate_tail(zlib.compress(short))
    pdf = pikepdf.new()
    im = _flate_rgb_stream(pdf, raw=short, w=w, h=h, compressed=comp)

    def _fail_pil(_self: pikepdf.PdfImage) -> Image.Image:
        raise ImageDecompressionError("not enough image data")

    monkeypatch.setattr(pikepdf.PdfImage, "as_pil_image", _fail_pil)
    pil = _pdfimage_as_pil_maybe_padded(im)
    assert pil.size == (w, h)


def test_corrupt_flate_far_too_short_reraises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w, h = 10, 10
    short = bytes([5, 6, 7] * 10)
    comp = _corrupt_flate_tail(_pdf_flate_compress(short))
    pdf = pikepdf.new()
    im = _flate_rgb_stream(pdf, raw=short, w=w, h=h, compressed=comp)

    def _fail_pil(_self: pikepdf.PdfImage) -> Image.Image:
        raise ImageDecompressionError("not enough image data")

    monkeypatch.setattr(pikepdf.PdfImage, "as_pil_image", _fail_pil)
    with pytest.raises(ImageDecompressionError):
        _pdfimage_as_pil_maybe_padded(im)


@pytest.mark.parametrize("predictor", [12, 15])
def test_png_predictor_rgb_matches_pikepdf(predictor: int) -> None:
    w, h = 600, 600
    pil = Image.new("RGB", (w, h), color=(40, 80, 120))
    pdf = pikepdf.new()
    im = _predictor_rgb_image_stream(pdf, pil, predictor=predictor)
    ref = pikepdf.PdfImage(im).as_pil_image()
    got = decode_base(im)
    assert sum(1 for a, b in zip(ref.tobytes(), got.tobytes()) if a != b) == 0


def test_unfiltered_image_accepts_small_trailing_bytes() -> None:
    w, h = 10, 10
    pixels = bytes([10, 20, 30] * (w * h))
    raw = pixels + b"\x7f\x7f"
    pdf = pikepdf.new()
    im = pikepdf.Stream(
        pdf,
        raw,
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=w,
        Height=h,
        ColorSpace=pikepdf.Name.DeviceRGB,
        BitsPerComponent=8,
    )
    ref = pikepdf.PdfImage(im).as_pil_image()
    got = decode_base(im)
    assert ref.tobytes() == got.tobytes()


def test_oversized_inflate_still_rejected(tmp_path: Path) -> None:
    w, h = 10, 10
    good = bytes([10, 20, 30] * (w * h))
    raw = good + bytes(50 * 1024 * 1024)
    src = tmp_path / "oversized.pdf"
    _flate_rgb_image_pdf(src, raw=raw, w=w, h=h)
    with pikepdf.open(src) as pdf:
        im = next(
            o
            for o in pdf.objects
            if isinstance(o, pikepdf.Stream) and o.get("/Subtype") == pikepdf.Name.Image
        )
        expected = expected_decoded_image_bytes(im)
        assert expected is not None
        cap = _bounded_inflate_cap(im, expected)
        inflated = _read_bounded_image_stream(im, max_read=cap)
        assert inflated is None or len(inflated) <= cap
        with pytest.raises(ImageDecompressionError):
            decode_base(im)


def test_optimise_predictor_image_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import drawing_pdf_optimiser.cadcomp as cadcomp_mod

    monkeypatch.setenv("DPO_RUST", "0")
    monkeypatch.setattr(cadcomp_mod, "choose_cadcomp_workers", lambda **_: 0)
    w, h = 600, 600
    pil = Image.new("RGB", (w, h), color=(30, 60, 90))
    pdf = pikepdf.new()
    img = pdf.make_indirect(
        _predictor_rgb_image_stream(pdf, pil, predictor=12)
    )
    scale = (1 * 72) / w
    lines = [f"q {scale * w} 0 0 {scale * h} 20 20 cm /Im0 Do Q\n"]
    for i in range(200):
        x = 10 + (i % 25) * 18.0
        y = 500 + (i // 25) * 12.0
        lines.append(f"0.2 w {x:.2f} {y:.2f} m {x + 14:.2f} {y:.2f} l S\n")
    page = pdf.add_blank_page(page_size=(612, 792))
    page.obj.Resources = pikepdf.Dictionary(
        {"/XObject": pikepdf.Dictionary({"/Im0": img})}
    )
    page.obj.Contents = pdf.make_stream("".join(lines).encode())
    src = tmp_path / "predictor_img.pdf"
    pdf.save(src)
    out = tmp_path / "predictor_img-opt.pdf"
    r = optimise(str(src), str(out), preset="better", verify=False)
    assert r.success, r.message
    img_counts = (r.details.get("images") or {}).get("counts") or {}
    assert img_counts.get("skip-decode", 0) == 0
    assert (r.details.get("images") or {}).get("resampled", 0) >= 1


def test_padding_path_bounded_memory_when_decode_too_long(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    w, h = 10, 10
    good = bytes([10, 20, 30] * (w * h))
    raw = good + bytes(80 * 1024 * 1024)
    src = tmp_path / "oversized2.pdf"
    _flate_rgb_image_pdf(src, raw=raw, w=w, h=h)
    with pikepdf.open(src) as pdf:
        im = next(
            o
            for o in pdf.objects
            if isinstance(o, pikepdf.Stream) and o.get("/Subtype") == pikepdf.Name.Image
        )

        def _fail_pil(_self: pikepdf.PdfImage) -> Image.Image:
            raise ImageDecompressionError("not enough image data")

        monkeypatch.setattr(pikepdf.PdfImage, "as_pil_image", _fail_pil)
        tracemalloc.start()
        try:
            with pytest.raises(ImageDecompressionError):
                _pdfimage_as_pil_maybe_padded(im)
            _peak_kb = tracemalloc.get_traced_memory()[1] // 1024
        finally:
            tracemalloc.stop()
        assert _peak_kb < 8 * 1024, f"peak allocation {_peak_kb} KiB"


def test_non_default_decode_skips_truncated_padding(tmp_path: Path) -> None:
    w, h = 10, 10
    raw = bytes([255, 0, 0] * (w * h))[: -2]
    src = tmp_path / "inverted_decode.pdf"
    _flate_rgb_image_pdf(src, raw=raw, w=w, h=h, decode=[1, 0, 1, 0, 1, 0])
    with pikepdf.open(src) as pdf:
        im = next(
            o
            for o in pdf.objects
            if isinstance(o, pikepdf.Stream) and o.get("/Subtype") == pikepdf.Name.Image
        )
        with pytest.raises((ValueError, ImageDecompressionError)):
            decode_base(im)


def test_image_mask_with_decode_skips_truncated_padding() -> None:
    w, h = 32, 32
    row = (w + 7) // 8
    raw = bytes([0xFF] * (row * h))[: -1]
    data = bytes(zlib.compress(raw, 6))
    pdf = pikepdf.new()
    img = pikepdf.Stream(
        pdf,
        data,
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=w,
        Height=h,
        ImageMask=True,
        BitsPerComponent=1,
        Decode=pikepdf.Array([1, 0]),
        Filter=pikepdf.Name.FlateDecode,
    )
    with pytest.raises((ValueError, ImageDecompressionError)):
        decode_stencil(img)


def test_heavily_truncated_image_still_skipped(tmp_path: Path) -> None:
    src = tmp_path / "trim_heavy.pdf"
    w, h = 1200, 800
    raw = bytes([40, 50, 60] * (w * h))
    trim = w * 3 * 2  # two full rows missing
    pdf = pikepdf.new()
    data = bytes(deflate.zlib_compress(raw[: len(raw) - trim], 12))
    img = pdf.make_indirect(
        pikepdf.Stream(
            pdf,
            data,
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=w,
            Height=h,
            ColorSpace=pikepdf.Name.DeviceRGB,
            BitsPerComponent=8,
            Filter=pikepdf.Name.FlateDecode,
        )
    )
    scale = (4 * 72) / w
    page = pdf.add_blank_page(page_size=(612, 792))
    page.obj.Resources = pikepdf.Dictionary(
        {"/XObject": pikepdf.Dictionary({"/Im0": img})}
    )
    page.obj.Contents = pdf.make_stream(
        f"q {scale * w} 0 0 {scale * h} 20 20 cm /Im0 Do Q\n".encode()
    )
    pdf.save(src)
    dst = tmp_path / "out.pdf"
    stats = run_image_step(
        str(src),
        str(dst),
        float(PRESETS["best"].image_target_ppi or 200),
        drop_flat_masks=True,
    )
    assert stats.get("resampled", 0) == 0
    assert stats["counts"].get("skip-decode", 0) >= 1


@pytest.mark.parametrize("preset", ["good", "better", "best"])
def test_optimise_output_byte_identical_rust_on_off(
    compressible_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preset: str
) -> None:
    outs: dict[str, bytes] = {}
    for flag in ("0", "1"):
        monkeypatch.setenv("DPO_RUST", flag)
        dst = tmp_path / f"rust{flag}_{preset}.pdf"
        r = optimise(str(compressible_pdf), str(dst), preset=preset, verify=False)
        assert r.success, r.message
        outs[flag] = re.sub(
            rb"/ID\s*\[<[0-9a-fA-F]+><[0-9a-fA-F]+>\]",
            b"/ID []",
            dst.read_bytes(),
        )
    assert outs["0"] == outs["1"]