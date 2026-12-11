"""Masked image resampling and flat dummy-mask dropping (Better / Best presets)."""
from __future__ import annotations

import collections
import io
import zlib
from typing import Any

import deflate
import pikepdf
from pikepdf.exceptions import ImageDecompressionError
from PIL import Image

from .ppi import placed_min_ppi_by_objnum

Image.MAX_IMAGE_PIXELS = 200_000_000


def filter_of(im: pikepdf.Stream) -> Any:
    f = im.get("/Filter")
    if f is None:
        return None
    if isinstance(f, pikepdf.Array):
        return f[0] if len(f) == 1 else f
    return f


def is_dct(im: pikepdf.Stream) -> bool:
    return filter_of(im) == pikepdf.Name.DCTDecode


def _color_components(im: pikepdf.Stream) -> int | None:
    cs = im.get("/ColorSpace")
    if cs is None:
        if im.get("/ImageMask"):
            return 1
        return None
    if cs == pikepdf.Name.DeviceGray:
        return 1
    if cs == pikepdf.Name.DeviceRGB:
        return 3
    if isinstance(cs, pikepdf.Array) and len(cs) >= 2 and cs[0] == pikepdf.Name.ICCBased:
        try:
            n = int(cs[1].get("/N", 0))
            return n if n > 0 else None
        except (TypeError, ValueError):
            return None
    return None


def _packed_row_bytes(w: int, bpc: int, ncol: int) -> int:
    return (w * bpc * ncol + 7) // 8


def expected_decoded_image_bytes(im: pikepdf.Stream) -> int | None:
    try:
        w = int(im.get("/Width", 0))
        h = int(im.get("/Height", 0))
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    bpc = int(im.get("/BitsPerComponent", 1 if im.get("/ImageMask") else 8))
    ncol = 1 if im.get("/ImageMask") else _color_components(im)
    if ncol is None:
        return None
    return _packed_row_bytes(w, bpc, ncol) * h


def _image_row_bytes(im: pikepdf.Stream) -> tuple[int, int]:
    w = int(im.Width)
    bpc = int(im.get("/BitsPerComponent", 1 if im.get("/ImageMask") else 8))
    ncol = 1 if im.get("/ImageMask") else (_color_components(im) or 1)
    sample = max(1, (bpc + 7) // 8)
    return _packed_row_bytes(w, bpc, ncol), sample


def _extend_with_last_row(data: bytes, short: int, row_bytes: int, sample: int) -> bytes:
    if short <= 0:
        return data
    pad = bytearray()
    if row_bytes > 0 and len(data) >= row_bytes:
        last_row = data[-row_bytes:]
        while len(pad) < short:
            pad.extend(last_row[: min(row_bytes, short - len(pad))])
        return data + bytes(pad)
    unit = data[-sample:] if len(data) >= sample else b"\xff" * sample
    while len(pad) < short:
        pad.extend(unit[: min(sample, short - len(pad))])
    return data + bytes(pad)


def _default_decode_array(ncol: int) -> list[float]:
    values: list[float] = []
    for _ in range(ncol):
        values.extend((0.0, 1.0))
    return values


def _decode_array_values(im: pikepdf.Stream) -> list[float] | None:
    decode = im.get("/Decode")
    if decode is None:
        return None
    try:
        return [float(decode[i]) for i in range(len(decode))]
    except (TypeError, ValueError, IndexError):
        return None


def _decodeparms_dict(im: pikepdf.Stream) -> pikepdf.Dictionary | None:
    parms = im.get("/DecodeParms")
    if parms is None:
        return None
    if isinstance(parms, pikepdf.Array):
        if len(parms) < 1:
            return None
        parms = parms[-1]
    if isinstance(parms, pikepdf.Dictionary):
        return parms
    return None


def _flate_predictor(im: pikepdf.Stream) -> int | None:
    parms = _decodeparms_dict(im)
    if parms is None:
        return None
    try:
        return int(parms.get("/Predictor", 1))
    except (TypeError, ValueError):
        return None


def _png_predictor_filter_row_bytes(im: pikepdf.Stream) -> int:
    """Extra filter-type bytes in inflated PNG predictor streams (Predictor 10 to 15)."""
    pred = _flate_predictor(im)
    if pred is None or pred < 10:
        return 0
    if pred == 2:
        return 0
    try:
        return int(im.Height)
    except (TypeError, ValueError):
        return 0


def _short_padding_bound(im: pikepdf.Stream, pixel_expected: int) -> int:
    try:
        row_bytes, _ = _image_row_bytes(im)
    except (TypeError, ValueError):
        return max(1, pixel_expected // 100)
    return min(row_bytes, max(1, pixel_expected // 100))


def _bounded_inflate_cap(im: pikepdf.Stream, pixel_expected: int) -> int:
    return pixel_expected + _png_predictor_filter_row_bytes(im) + _short_padding_bound(
        im, pixel_expected
    )


def _padding_path_allowed(im: pikepdf.Stream) -> bool:
    if im.get("/ImageMask"):
        return False
    ncol = _color_components(im)
    if ncol is None:
        return False
    values = _decode_array_values(im)
    if values is None:
        return True
    return values == _default_decode_array(ncol)


def _inflate_capped_wbits(raw: bytes, wbits: int, max_read: int) -> bytes | None:
    dec = zlib.decompressobj(wbits)
    out = bytearray()
    try:
        out.extend(dec.decompress(raw, max_read + 1))
    except zlib.error:
        dec = zlib.decompressobj(wbits)
        out = bytearray()
        for byte in raw:
            if len(out) >= max_read + 1:
                return None
            try:
                out.extend(dec.decompress(bytes([byte]), max_read + 1 - len(out)))
            except zlib.error:
                break
    if len(out) > max_read or len(out) == max_read + 1:
        return None
    try:
        out.extend(dec.flush())
    except zlib.error:
        pass
    if len(out) > max_read or not out:
        return None
    return bytes(out)


def _flate_decompress_capped(raw: bytes, max_read: int) -> bytes | None:
    """Inflate PDF FlateDecode up to max_read bytes; keep output on trailer errors."""
    for wbits in (-zlib.MAX_WBITS, zlib.MAX_WBITS):
        inflated = _inflate_capped_wbits(raw, wbits, max_read)
        if inflated is not None:
            return inflated
    return None


def _read_bounded_image_stream(im: pikepdf.Stream, *, max_read: int) -> bytes | None:
    filt = filter_of(im)
    try:
        raw = im.read_raw_bytes()
    except Exception:
        return None
    if filt is None:
        if len(raw) > max_read:
            return None
        return raw
    if filt != pikepdf.Name.FlateDecode:
        return None
    return _flate_decompress_capped(raw, max_read)


def _reject_if_inflate_bomb(im: pikepdf.Stream, pixel_expected: int) -> None:
    filt = filter_of(im)
    if filt not in (None, pikepdf.Name.FlateDecode):
        return
    cap = _bounded_inflate_cap(im, pixel_expected)
    inflated = _read_bounded_image_stream(im, max_read=cap)
    if inflated is None:
        raise ImageDecompressionError("image data too long")
    if len(inflated) > cap:
        raise ImageDecompressionError("image data too long")


def maybe_pad_decoded_image_data(im: pikepdf.Stream, data: bytes) -> bytes:
    expected = expected_decoded_image_bytes(im)
    if expected is None or len(data) >= expected:
        return data
    short = expected - len(data)
    try:
        row_bytes, sample = _image_row_bytes(im)
    except (TypeError, ValueError):
        return data
    bound = min(row_bytes, max(1, expected // 100))
    if short <= bound:
        return _extend_with_last_row(data, short, row_bytes, sample)
    return data


def _pil_from_packed_samples(im: pikepdf.Stream, packed: bytes, *, expected: int) -> Image.Image:
    if len(packed) != expected:
        raise ValueError("not enough image data")
    w, h = int(im.Width), int(im.Height)
    bpc = int(im.get("/BitsPerComponent", 8))
    ncol = _color_components(im)
    if ncol == 1:
        mode = "L"
    elif ncol == 3:
        mode = "RGB"
    else:
        raise ValueError("not enough image data")
    if bpc == 1 and ncol == 1:
        return Image.frombytes("1", (w, h), packed)
    if bpc == 16 and ncol == 1:
        return Image.frombytes("I;16", (w, h), packed)
    if bpc != 8:
        raise ValueError("not enough image data")
    return Image.frombytes(mode, (w, h), packed)


def _pdfimage_as_pil_maybe_padded(im: pikepdf.Stream) -> Image.Image:
    expected = expected_decoded_image_bytes(im)
    if expected is not None:
        _reject_if_inflate_bomb(im, expected)
    try:
        return pikepdf.PdfImage(im).as_pil_image()
    except (ValueError, ImageDecompressionError) as exc:
        if isinstance(exc, ValueError) and "not enough image data" not in str(
            exc
        ).lower():
            raise
        if not _padding_path_allowed(im):
            raise
        if expected is None:
            raise
        if _png_predictor_filter_row_bytes(im):
            raise
        pad_cap = expected + _short_padding_bound(im, expected)
        data = _read_bounded_image_stream(im, max_read=pad_cap)
        if data is None or len(data) > pad_cap:
            raise exc
        if len(data) >= expected:
            raise exc
        if expected - len(data) > _short_padding_bound(im, expected):
            raise exc
        padded = maybe_pad_decoded_image_data(im, data)
        if len(padded) != expected:
            raise exc
        return _pil_from_packed_samples(im, padded, expected=expected)


def decode_base(im: pikepdf.Stream) -> Image.Image:
    if is_dct(im):
        pil = Image.open(io.BytesIO(im.read_raw_bytes()))
        pil.load()
        if pil.mode in ("RGB", "L"):
            return pil
        if pil.mode == "CMYK":
            return pil.convert("RGB")
        return pil.convert("RGB")
    held: dict = {}
    for key in ("/SMask", "/Mask"):
        if key in im:
            held[key] = im[key]
            del im[key]
    try:
        pil = _pdfimage_as_pil_maybe_padded(im)
    finally:
        for key, val in held.items():
            im[key] = val
    if pil.mode in ("RGB", "L"):
        return pil
    if pil.mode in ("I", "I;16", "I;16B", "I;16L"):
        return pil.convert("I").point(lambda p: min(255, p * 255 // 65535), "L")
    return pil.convert("RGB")


def decode_soft_mask(sm: pikepdf.Stream) -> Image.Image:
    if is_dct(sm):
        pil = Image.open(io.BytesIO(sm.read_raw_bytes()))
        pil.load()
        return pil.convert("L") if pil.mode != "L" else pil
    pil = _pdfimage_as_pil_maybe_padded(sm)
    return pil.convert("L") if pil.mode != "L" else pil


def decode_stencil(mask_im: pikepdf.Stream) -> Image.Image:
    pil = _pdfimage_as_pil_maybe_padded(mask_im)
    if pil.mode != "1":
        pil = pil.convert("1")
    return pil


def mask_constant_value(pil: Image.Image) -> int | None:
    if pil.mode == "1":
        pil = pil.convert("L")
    elif pil.mode != "L":
        pil = pil.convert("L")
    lo, hi = pil.getextrema()
    if lo == hi:
        return int(lo)
    return None


def classify_and_maybe_drop_masks(
    pdf: pikepdf.Pdf,
    minppi: dict[tuple[int, int], float],
    drop: bool,
):
    counts: collections.Counter = collections.Counter()
    flat_values: collections.Counter = collections.Counter()
    log = []
    dropped: list = []
    kept: list = []
    for objgen in sorted(minppi):
        im = pdf.get_object(objgen)
        if im is None:
            counts["keep-missing-object"] += 1
            continue
        smask = im.get("/SMask")
        mask = im.get("/Mask")
        if smask is None and mask is None:
            counts["no-mask"] += 1
            continue
        if mask is not None and smask is None and isinstance(mask, pikepdf.Array):
            counts["keep-colorkey"] += 1
            log.append((objgen, "keep-colorkey"))
            kept.append((objgen, "keep-colorkey"))
            continue
        kind = "smask" if smask is not None else "stencil"
        stream = smask if smask is not None else mask
        try:
            if kind == "smask":
                pil = decode_soft_mask(stream)
            else:
                pil = decode_stencil(stream)
        except Exception as e:
            counts["keep-mask-decode-error"] += 1
            log.append((objgen, "keep-mask-decode-error", str(e)))
            kept.append((objgen, "keep-mask-decode-error", str(e)))
            continue
        constant = mask_constant_value(pil)
        if constant is None:
            pil_l = pil.convert("L") if pil.mode != "L" else pil
            lo, hi = pil_l.getextrema()
            counts["keep-not-flat"] += 1
            rec = (objgen, "keep-not-flat", kind, int(lo), int(hi), pil.size)
            log.append(rec)
            kept.append(rec)
            continue
        counts["drop-flat"] += 1
        counts[f"drop-flat-{constant}"] += 1
        flat_values[constant] += 1
        rec = (objgen, "drop-flat", kind, constant, pil.size, len(stream.read_raw_bytes()))
        log.append(rec)
        dropped.append(rec)
        if drop:
            if kind == "smask" and "/SMask" in im:
                del im["/SMask"]
            elif kind == "stencil" and "/Mask" in im:
                del im["/Mask"]
    return counts, flat_values, log, dropped, kept


def write_flate_gray(im: pikepdf.Stream, pil: Image.Image) -> int:
    if pil.mode != "L":
        pil = pil.convert("L")
    data = bytes(deflate.zlib_compress(pil.tobytes(), 12))
    im.write(data, filter=pikepdf.Name.FlateDecode)
    im.Width, im.Height = pil.size
    im.ColorSpace = pikepdf.Name.DeviceGray
    im.BitsPerComponent = 8
    if "/DecodeParms" in im:
        del im["/DecodeParms"]
    return len(data)


def write_flate_stencil(im: pikepdf.Stream, pil: Image.Image) -> int:
    if pil.mode != "1":
        pil = pil.convert("1")
    data_raw = pil.tobytes()
    data = bytes(deflate.zlib_compress(data_raw, 12))
    im.write(data, filter=pikepdf.Name.FlateDecode)
    im.Width, im.Height = pil.size
    im.BitsPerComponent = 1
    if "/ColorSpace" in im:
        del im["/ColorSpace"]
    im.ImageMask = True
    if "/DecodeParms" in im:
        del im["/DecodeParms"]
    return len(data)


def cs_name(im: pikepdf.Stream) -> str | None:
    cs = im.get("/ColorSpace")
    if cs is None:
        if im.get("/ImageMask"):
            return "/ImageMask"
        return None
    return str(cs)


def clone_stream(pdf: pikepdf.Pdf, obj: pikepdf.Stream) -> pikepdf.Stream:
    new = pikepdf.Stream(pdf, obj.read_raw_bytes())
    for key in obj.keys():
        if key == "/Length":
            continue
        new[key] = obj[key]
    return new


def run_image_step(
    src: str,
    dst: str,
    target_ppi: float,
    *,
    drop_flat_masks: bool = True,
) -> dict:
    """Resample images above 1.25x target PPI; optionally drop constant-value masks in dst."""
    pdf = pikepdf.open(src)
    minppi = placed_min_ppi_by_objnum(pdf)
    # Classify masks on all image objects (object numbers may exceed placed set).
    all_image_objgens: set[tuple[int, int]] = set(minppi)
    for o in pdf.objects:
        if isinstance(o, pikepdf.Stream) and o.get("/Subtype") == pikepdf.Name.Image:
            all_image_objgens.add(o.objgen)
    classify_ppi = {g: minppi.get(g, 0.0) for g in all_image_objgens}

    counts: collections.Counter = collections.Counter()
    counts["unique_images"] = len(all_image_objgens)
    log: list = []

    smask_users: collections.defaultdict = collections.defaultdict(list)
    for objgen in minppi:
        im = pdf.get_object(objgen)
        if im is None:
            continue
        sm = im.get("/SMask")
        if sm is not None and isinstance(sm, pikepdf.Stream):
            smask_users[sm.objgen].append(objgen)
    cloned_masks: dict = {}

    for objgen, ppi in sorted(minppi.items()):
        if ppi <= target_ppi * 1.25:
            counts["skip-ppi"] += 1
            continue
        counts["candidates"] += 1
        im = pdf.get_object(objgen)
        if im is None:
            counts["skip-missing-object"] += 1
            continue
        bpc = int(im.get("/BitsPerComponent", 8)) if not im.get("/ImageMask") else 1
        cs = cs_name(im)
        smask = im.get("/SMask")
        mask = im.get("/Mask")
        has_soft = smask is not None
        has_stencil = mask is not None and not isinstance(mask, pikepdf.Array)

        if cs not in ("/DeviceRGB", "/DeviceGray") and not im.get("/ImageMask"):
            log.append((objgen, "skip-cs", cs))
            counts["skip-cs"] += 1
            continue
        if bpc not in (8, 16) and not has_stencil and not im.get("/ImageMask"):
            log.append((objgen, "skip-bpc", bpc))
            counts["skip-bpc"] += 1
            continue

        try:
            pil = decode_base(im)
        except Exception as e:
            log.append((objgen, "skip-decode", str(e)))
            counts["skip-decode"] += 1
            continue

        scale = target_ppi / ppi
        new_w = max(1, round(pil.width * scale))
        new_h = max(1, round(pil.height * scale))
        small = pil.resize((new_w, new_h), Image.LANCZOS)
        if bpc == 16 and small.mode == "I":
            small = small.point(lambda p: min(255, p * 255 // 65535), "L")

        before_im = len(im.read_raw_bytes())
        before_mask = 0
        mask_small = None
        soft_im = None
        stencil_im = None

        if has_soft:
            soft_im = smask
            try:
                mask_pil = decode_soft_mask(smask)
            except Exception as e:
                log.append((objgen, "skip-mask-decode", str(e)))
                counts["skip-mask-decode"] += 1
                continue
            before_mask = len(smask.read_raw_bytes())
            if mask_pil.size != pil.size:
                mask_pil = mask_pil.resize(pil.size, Image.LANCZOS)
            mask_small = mask_pil.resize((new_w, new_h), Image.LANCZOS)
        elif has_stencil:
            stencil_im = mask
            try:
                mask_pil = decode_stencil(mask)
            except Exception as e:
                log.append((objgen, "skip-mask-decode", str(e)))
                counts["skip-mask-decode"] += 1
                continue
            before_mask = len(mask.read_raw_bytes())
            mask_small = mask_pil.resize((new_w, new_h), Image.NEAREST)

        filt = filter_of(im)
        if filt == pikepdf.Name.DCTDecode or (cs == "/DeviceRGB" and filt != pikepdf.Name.FlateDecode):
            buf = io.BytesIO()
            enc = small if small.mode in ("RGB", "L") else small.convert("RGB")
            enc.save(buf, "JPEG", quality=85)
            new_im_data = buf.getvalue()
            new_im_filt = "DCT"
        else:
            if small.mode not in ("RGB", "L"):
                small = small.convert("RGB" if cs == "/DeviceRGB" else "L")
            new_im_data = bytes(deflate.zlib_compress(small.tobytes(), 12))
            new_im_filt = "Flate"

        new_mask_data_len = 0
        if has_soft and mask_small is not None:
            new_mask_data_len = len(
                bytes(deflate.zlib_compress(mask_small.convert("L").tobytes(), 12))
            )
        elif has_stencil and mask_small is not None:
            new_mask_data_len = len(
                bytes(deflate.zlib_compress(mask_small.convert("1").tobytes(), 12))
            )

        if len(new_im_data) + new_mask_data_len >= before_im + before_mask:
            counts["skip-not-smaller"] += 1
            continue

        if new_im_filt == "DCT":
            im.write(new_im_data, filter=pikepdf.Name.DCTDecode)
            im.Width, im.Height = small.size
            im.BitsPerComponent = 8
        else:
            im.write(new_im_data, filter=pikepdf.Name.FlateDecode)
            im.Width, im.Height = small.size
            im.BitsPerComponent = 8
        if "/DecodeParms" in im:
            del im["/DecodeParms"]

        if has_soft and mask_small is not None and soft_im is not None:
            users = smask_users.get(soft_im.objgen, [objgen])
            target_sm = soft_im
            if len(users) > 1:
                key = soft_im.objgen
                if key not in cloned_masks:
                    cloned_masks[key] = {}
                size_key = (new_w, new_h)
                if size_key not in cloned_masks[key]:
                    cloned_masks[key][size_key] = clone_stream(pdf, soft_im)
                target_sm = cloned_masks[key][size_key]
                im.SMask = target_sm
            write_flate_gray(target_sm, mask_small.convert("L"))
        elif has_stencil and mask_small is not None and stencil_im is not None:
            write_flate_stencil(stencil_im, mask_small)

        counts["resampled"] += 1

    mask_counts, flat_values, mask_log, dropped_recs, _kept = classify_and_maybe_drop_masks(
        pdf, classify_ppi, drop=drop_flat_masks
    )
    pdf.save(
        dst,
        object_stream_mode=pikepdf.ObjectStreamMode.generate,
        recompress_flate=False,
        fix_metadata_version=False,
    )
    pdf.close()
    return {
        "target_ppi": target_ppi,
        "resampled": int(counts.get("resampled", 0)),
        "masks_dropped": int(mask_counts.get("drop-flat", 0)) if drop_flat_masks else 0,
        "counts": dict(counts),
        "mask_counts": dict(mask_counts),
    }