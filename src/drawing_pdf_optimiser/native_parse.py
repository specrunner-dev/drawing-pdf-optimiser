"""Rust-backed fastparse.parse_page_fast."""
from __future__ import annotations

import sys
from decimal import Decimal

import pikepdf

from . import fastparse as F
from . import native
from .content_limits import (
    MAX_DECOMPRESSED_PAGE_CONTENT_BYTES,
    PageContentTooLarge,
    PageContentUnreadable,
)


def _slow(t: bytes, rnd):
    from .cadcomp import fmt_num

    return fmt_num(Decimal(t.decode("ascii")), rnd)


def parse_page_fast(page, rnd=None, *, _scratch=[None], _scratch_uses=[0]):
    from . import cadcomp as C
    from .cadcomp import parse_page, ser_line

    try:
        buf = F._page_bytes(page)
        grid = str(C.GRID) if C.GRID is not None else None
        try:
            st, out, cx_spans, cx_slots = native.ext.tokenize(buf, rnd, grid, _slow)
        except native.ext.UsePython:
            raise
        except Exception as e:  # a tokeniser error must not be mistaken for a parse bail
            raise native.ext.UsePython(f"tokenize failed: {type(e).__name__}") from e
        if st == 2:  # input the Rust tokeniser does not model: run the Python fast parser
            raise native.ext.UsePython("tokenize status 2")
        if st == 1:  # same bail as the Python fast parser: slow pikepdf parse
            native.FALLBACKS["parse:bail"] += 1
            raise F._Bail("rust bail")
        if cx_spans:
            if _scratch[0] is None:
                _scratch[0] = pikepdf.new()
            sp = _scratch[0]
            data = b"\n".join(buf[s:e] for s, e in cx_spans)
            if len(data) > MAX_DECOMPRESSED_PAGE_CONTENT_BYTES:
                raise PageContentTooLarge()
            ins_list = pikepdf.parse_content_stream(sp.make_stream(data))
            if len(ins_list) != len(cx_spans):
                raise F._Bail("complex count mismatch")
            for slot, ins in zip(cx_slots, ins_list):
                if isinstance(ins, pikepdf.ContentStreamInlineImage):
                    raise F._Bail("inline image")
                op = sys.intern(str(ins.operator))
                out[slot] = (ser_line(list(ins.operands), op, rnd), op)
            _scratch_uses[0] += 1
            if _scratch_uses[0] >= F._SCRATCH_REUSE_LIMIT:
                F._reset_scratch(_scratch)
                _scratch_uses[0] = 0
        return out
    except (PageContentTooLarge, PageContentUnreadable):
        raise
    except (F._Bail, UnicodeDecodeError, ValueError, TypeError, pikepdf.PdfError):
        return parse_page(page, rnd)
