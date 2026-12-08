"""Fast content-stream parse for cadcomp."""
from __future__ import annotations

import re
import sys
from decimal import Decimal

import pikepdf

from .content_limits import (
    MAX_DECOMPRESSED_PAGE_CONTENT_BYTES,
    PageContentTooLarge,
    PageContentUnreadable,
    page_decompressed_content_bytes,
)

WS = rb"\x00\t\n\x0c\r "
DELIM = rb"()<>\[\]{}/%"
_SIMPLE = re.compile(
    rb"[" + WS + rb"]*((?:[+-]?(?:\d+\.?\d*|\.\d+)[" + WS + rb"]+)*)"
    rb"([A-Za-z'\"][^" + WS + DELIM + rb"]*)(?=[" + WS + DELIM + rb"]|\Z)"
)
_NUM = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)\Z")
_REG = re.compile(rb"[^" + WS + DELIM + rb"]+")
_WSRUN = re.compile(rb"[" + WS + rb"]*")
_KEYWORDS = {b"true", b"false", b"null"}
_BAIL_OPS = {b"BI", b"ID", b"EI"}
PATH_CON = {"m", "l", "c", "v", "y", "re", "h"}
_MAX_OPERAND_TOKEN_BYTES = 64
_MAX_OPERAND_DIGITS = 40
_SCRATCH_REUSE_LIMIT = 32


class _Bail(Exception):
    pass


def _fnum(t: bytes, cache: dict) -> str:
    if len(t) > _MAX_OPERAND_TOKEN_BYTES:
        raise _Bail("operand too long")
    s = cache.get(t)
    if s is not None:
        return s
    if b"." not in t:
        if len(t.lstrip(b"+-")) > _MAX_OPERAND_DIGITS:
            raise _Bail("operand too long")
        s = str(int(t))
    else:
        u = t.decode("ascii")
        neg = u[0] == "-"
        u = u.lstrip("+-")
        ip, fp = u.split(".")
        if len(ip) + len(fp) > _MAX_OPERAND_DIGITS:
            raise _Bail("operand too long")
        ip = ip.lstrip("0")
        fp = fp.rstrip("0")
        if len(ip) + len(fp) > 24:  # beyond Decimal context precision: use the slow path
            from .cadcomp import fmt_num
            s = fmt_num(Decimal(t.decode("ascii")))
        elif not ip and not fp:
            s = "0"
        else:
            body = ip + "." + fp if fp else ip
            s = "-" + body if neg else body
    cache[t] = s
    return s


def _skip_string(buf: bytes, i: int) -> int:
    depth = 0
    n = len(buf)
    while i < n:
        c = buf[i]
        if c == 0x5C:  # backslash
            i += 2
            continue
        if c == 0x28:
            depth += 1
        elif c == 0x29:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise _Bail("unterminated string")


def _scan_complex(buf: bytes, i: int) -> int:
    """Scan one instruction with non-numeric operands from i; return end offset."""
    n = len(buf)
    while True:
        i = _WSRUN.match(buf, i).end()
        if i >= n:
            raise _Bail("eof in operands")
        c = buf[i:i + 1]
        if c == b"(":
            i = _skip_string(buf, i)
        elif c == b"<":
            if buf[i + 1:i + 2] == b"<":
                i += 2
            else:
                j = buf.find(b">", i)
                if j < 0:
                    raise _Bail("hex")
                i = j + 1
        elif c == b">":
            if buf[i + 1:i + 2] != b">":
                raise _Bail("stray >")
            i += 2
        elif c in (b"[", b"]", b"{", b"}"):
            i += 1
        elif c == b"/":
            m = _REG.match(buf, i + 1)
            i = m.end() if m else i + 1
        elif c == b"%" or c == b")":
            raise _Bail("comment/stray")
        else:
            m = _REG.match(buf, i)
            tok = m.group()
            i = m.end()
            if _NUM.match(tok) or tok in _KEYWORDS:
                continue
            if tok in _BAIL_OPS:
                raise _Bail("inline image")
            return i


def _page_bytes(page) -> bytes:
    return page_decompressed_content_bytes(page)


def _reset_scratch(scratch: list) -> None:
    doc = scratch[0]
    if doc is not None:
        try:
            doc.close()
        except Exception:
            pass
        scratch[0] = None


def parse_page_fast(page, rnd=None):
    """Parse a page into (line, op) pairs. Uses the Rust tokeniser when available (native.py);
    _parse_page_fast_py below is the reference and the fallback."""
    from . import native

    if native.enabled("parse"):
        from . import native_parse

        return native.call(
            "parse",
            native_parse.parse_page_fast,
            _parse_page_fast_py,
            page,
            rnd,
            passthrough=(PageContentTooLarge, PageContentUnreadable),
        )
    return _parse_page_fast_py(page, rnd)


def _parse_page_fast_py(page, rnd=None, *, _scratch=[None], _scratch_uses=[0]):
    from .cadcomp import parse_page, ser_line, fmt_num

    try:
        buf = _page_bytes(page)
        out: list = []
        cx_spans: list[tuple[int, int]] = []
        cx_slots: list[int] = []
        cache: dict = {}
        opcache: dict = {}
        n = len(buf)
        pos = 0
        match = _SIMPLE.match
        while True:
            pos = _WSRUN.match(buf, pos).end()
            if pos >= n:
                break
            m = match(buf, pos)
            if m is not None and m.group(2) not in _KEYWORDS and m.group(2) not in _BAIL_OPS:
                opb = m.group(2)
                op = opcache.get(opb)
                if op is None:
                    op = opcache[opb] = sys.intern(opb.decode("latin1"))
                nums = m.group(1).split()
                if nums:
                    if rnd is not None and op in PATH_CON:
                        parts = []
                        for t in nums:
                            if len(t) > _MAX_OPERAND_TOKEN_BYTES:
                                raise _Bail("operand too long")
                            if b"." not in t:
                                if len(t.lstrip(b"+-")) > _MAX_OPERAND_DIGITS:
                                    raise _Bail("operand too long")
                                parts.append(str(int(t)))
                            else:
                                parts.append(fmt_num(Decimal(t.decode("ascii")), rnd))
                        parts.append(op)
                    else:
                        parts = [_fnum(t, cache) for t in nums]
                        parts.append(op)
                    out.append((" ".join(parts), op))
                else:
                    out.append((op, op))
                pos = m.end()
                continue
            end = _scan_complex(buf, pos)
            cx_spans.append((pos, end))
            cx_slots.append(len(out))
            out.append(None)
            pos = end
        if cx_spans:
            if _scratch[0] is None:
                _scratch[0] = pikepdf.new()
            sp = _scratch[0]
            data = b"\n".join(buf[s:e] for s, e in cx_spans)
            if len(data) > MAX_DECOMPRESSED_PAGE_CONTENT_BYTES:
                raise PageContentTooLarge()
            ins_list = pikepdf.parse_content_stream(sp.make_stream(data))
            if len(ins_list) != len(cx_spans):
                raise _Bail("complex count mismatch")
            for slot, ins in zip(cx_slots, ins_list):
                if isinstance(ins, pikepdf.ContentStreamInlineImage):
                    raise _Bail("inline image")
                op = sys.intern(str(ins.operator))
                out[slot] = (ser_line(list(ins.operands), op, rnd), op)
            _scratch_uses[0] += 1
            if _scratch_uses[0] >= _SCRATCH_REUSE_LIMIT:
                _reset_scratch(_scratch)
                _scratch_uses[0] = 0
        return out
    except (PageContentTooLarge, PageContentUnreadable):
        raise
    except (_Bail, UnicodeDecodeError, ValueError, TypeError, pikepdf.PdfError):
        return parse_page(page, rnd)