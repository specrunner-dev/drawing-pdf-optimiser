"""Bounds on PDF content sizes used during optimise."""
from __future__ import annotations

import os
import zlib

import pikepdf


_CEILING_DECOMPRESSED_PAGE_BYTES = 96 * 1024 * 1024


def _default_max_page_bytes() -> int:
    raw = os.environ.get("DPO_MAX_DECOMPRESSED_PAGE_CONTENT_BYTES")
    if raw is not None:
        try:
            value = int(raw)
            if value > 0:
                return min(value, _CEILING_DECOMPRESSED_PAGE_BYTES)
        except ValueError:
            pass
    return _CEILING_DECOMPRESSED_PAGE_BYTES


# Decompressed page content stream bytes (per page, all /Contents streams combined).
MAX_DECOMPRESSED_PAGE_CONTENT_BYTES = _default_max_page_bytes()

PAGE_CONTENT_TOO_LARGE = (
    "The linework on one page is too large to process. The original was not changed."
)

PAGE_CONTENT_UNREADABLE = (
    "The linework on one page could not be read. The original was not changed."
)


class PageContentTooLarge(Exception):
    """A page content stream exceeds the configured decompressed size cap."""

    def __init__(self) -> None:
        super().__init__(PAGE_CONTENT_TOO_LARGE)


class PageContentUnreadable(Exception):
    """Page content uses filters or parameters this build cannot decode."""

    def __init__(self) -> None:
        super().__init__(PAGE_CONTENT_UNREADABLE)


# When a sizing probe hits the cap, assume this decoded size (MiB) for worker RAM (1200).
_LARGEST_PAGE_PROBE_CAP_MIB = 98
_PROBE_CAP_BYTES = _LARGEST_PAGE_PROBE_CAP_MIB * 1024 * 1024


def _normalize_filters(stream) -> list:
    raw = stream.get("/Filter", None)
    if raw is None:
        return []
    if isinstance(raw, pikepdf.Array):
        return list(raw)
    return [raw]


def _is_flatedecode(name) -> bool:
    try:
        return name == pikepdf.Name.FlateDecode or str(name) in (
            "/FlateDecode",
            "FlateDecode",
        )
    except Exception:
        return False


def _decodeparms_predictor_ok(parms) -> bool:
    if parms is None:
        return True
    try:
        pred = parms.get("/Predictor", 1)
        pred = int(pred)
    except (TypeError, ValueError, AttributeError):
        return False
    return pred <= 1


def _stream_decode_scheme_ok(stream) -> bool:
    filters = _normalize_filters(stream)
    if not filters:
        return True
    if len(filters) == 1 and _is_flatedecode(filters[0]):
        parms = stream.get("/DecodeParms", None)
        if isinstance(parms, pikepdf.Array):
            return all(_decodeparms_predictor_ok(p) for p in parms)
        return _decodeparms_predictor_ok(parms)
    return False


def _decompress_flate_incremental(data: bytes, budget: list[int]) -> bytes:
    """Decompress raw Flate data without exceeding budget[0] decompressed bytes."""
    decoder = zlib.decompressobj()
    out = bytearray()
    pos = 0
    cap = budget[0]
    try:
        while True:
            if len(out) > cap:
                raise PageContentTooLarge()
            chunk = decoder.decompress(data[pos:], max(1, cap + 1 - len(out)))
            out.extend(chunk)
            if len(out) > cap:
                raise PageContentTooLarge()
            if decoder.unconsumed_tail:
                pos = len(data) - len(decoder.unconsumed_tail)
                continue
            if decoder.unused_data:
                data = decoder.unused_data
                pos = 0
                decoder = zlib.decompressobj()
                continue
            tail = decoder.flush(max(1, cap + 1 - len(out)))
            out.extend(tail)
            if len(out) > cap:
                raise PageContentTooLarge()
            if not decoder.eof:
                raise PageContentUnreadable()
            break
    except zlib.error:
        raise PageContentUnreadable() from None
    budget[0] -= len(out)
    return bytes(out)


def read_stream_bytes_bounded(stream, *, budget: list[int]) -> bytes:
    """Read one content stream with decompression capped by budget[0] (in-out)."""
    filters = _normalize_filters(stream)
    if not filters:
        raw = stream.read_raw_bytes()
        if len(raw) > budget[0]:
            raise PageContentTooLarge()
        budget[0] -= len(raw)
        return raw
    if not _stream_decode_scheme_ok(stream):
        raise PageContentUnreadable()
    if len(filters) == 1 and _is_flatedecode(filters[0]):
        raw = stream.read_raw_bytes()
        return _decompress_flate_incremental(raw, budget)
    raise PageContentUnreadable()


def contents_decompressed_bytes(
    contents,
    *,
    budget: int | None = None,
    decode_remaining: list[int] | None = None,
) -> bytes:
    if decode_remaining is not None:
        remaining = decode_remaining
    else:
        remaining = [budget if budget is not None else MAX_DECOMPRESSED_PAGE_CONTENT_BYTES]
    if isinstance(contents, pikepdf.Array):
        parts = [read_stream_bytes_bounded(s, budget=remaining) for s in contents]
        return b"\n".join(parts)
    return read_stream_bytes_bounded(contents, budget=remaining)


def page_decompressed_content_bytes(page) -> bytes:
    c = page.obj.get("/Contents")
    if c is None:
        return b""
    return contents_decompressed_bytes(c)


def _stream_decompressed_size_estimate(stream) -> int:
    dl = 0
    try:
        raw_dl = stream.get("/DL", None)
        if raw_dl is not None:
            dl = int(raw_dl)
    except (TypeError, ValueError, AttributeError):
        pass
    try:
        length = stream.get("/Length", None)
        raw = int(length) if length is not None else len(stream.read_raw_bytes())
    except (TypeError, ValueError, AttributeError, pikepdf.PdfError):
        return max(dl, 0)
    filters = _normalize_filters(stream)
    if not filters:
        length_est = raw
    elif _stream_decode_scheme_ok(stream) and len(filters) == 1 and _is_flatedecode(
        filters[0]
    ):
        length_est = raw * 10
    else:
        length_est = raw * 10
    return max(dl, length_est)


def _page_decompressed_size_estimate(page) -> int:
    c = page.obj.get("/Contents", None)
    if c is None:
        return 0
    streams = list(c) if isinstance(c, pikepdf.Array) else [c]
    return sum(_stream_decompressed_size_estimate(s) for s in streams)


def largest_page_decompressed_mib(pdf: pikepdf.Pdf) -> int | None:
    """Largest page /Contents decompressed size in MiB, or None if sizing failed."""
    try:
        best_est = 0
        best_page = None
        for page in pdf.pages:
            est = _page_decompressed_size_estimate(page)
            if est > best_est:
                best_est = est
                best_page = page
        if best_page is None:
            return 0
        try:
            probe = len(page_decompressed_content_bytes(best_page))
            exact = max(best_est, probe)
        except PageContentTooLarge:
            exact = max(best_est, _PROBE_CAP_BYTES)
        except (PageContentUnreadable, pikepdf.PdfError):
            exact = best_est
        return (exact + (1024 * 1024) - 1) // (1024 * 1024)
    except Exception:
        return None


def parse_bounded_content_stream(
    data_source,
    *,
    budget: int | None = None,
    decode_budget: list[int] | None = None,
    operators: str = "",
    through_last: bytes | None = None,
) -> list:
    """Parse content ops from a page or stream with bounded decode.

    ``operators`` (space-separated) filters in qpdf's C++ tokenizer, so callers that only
    need a few operators skip building Python objects for every path op.

    ``through_last`` (eg ``b"Do"``): the caller needs no op after the last occurrence of
    these bytes, so only tokenise up to there. The cut is at the last *textual* match,
    which is never before the last real operator, so the ops before it are unchanged.
    If the cut prefix fails to parse we fall back to the whole buffer."""
    if decode_budget is not None:
        remaining = decode_budget
    else:
        remaining = [budget if budget is not None else MAX_DECOMPRESSED_PAGE_CONTENT_BYTES]
    if isinstance(data_source, pikepdf.Page):
        c = data_source.obj.get("/Contents")
        if c is None:
            buf = b""
        else:
            buf = contents_decompressed_bytes(c, decode_remaining=remaining)
    else:
        buf = read_stream_bytes_bounded(data_source, budget=remaining)
    scratch = pikepdf.new()
    try:
        if through_last is not None:
            cut = buf.rfind(through_last)
            if cut < 0:
                return []
            try:
                return list(pikepdf.parse_content_stream(
                    scratch.make_stream(buf[: cut + len(through_last)]), operators))
            except Exception:
                pass
        return list(pikepdf.parse_content_stream(scratch.make_stream(buf), operators))
    finally:
        scratch.close()