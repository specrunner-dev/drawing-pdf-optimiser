"""Placed PPI from page content streams (replaces Poppler pdfimages -list in shipped code)."""
from __future__ import annotations

import math
from typing import Iterator

import pikepdf
from pikepdf import Name

from .content_limits import (
    MAX_DECOMPRESSED_PAGE_CONTENT_BYTES,
    PageContentTooLarge,
    PageContentUnreadable,
    parse_bounded_content_stream,
)

_ID = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
_PAGE_WALK_DECODE_BUDGET = 4 * MAX_DECOMPRESSED_PAGE_CONTENT_BYTES
_MAX_FORM_DEPTH = 64
# Nested form walks only: top-level page streams are bounded by decode budget and through_last.
_MAX_FORM_VISITS = 500_000
_TOP_LEVEL_MAX_WALK_OPS = 8_000_000
# Only these operators move the CTM or place an XObject; the rest are dropped in qpdf's
# C++ tokenizer, and nothing after the last 'Do' can place an image so it isn't tokenised.
_WALK_OPS = "q Q cm Do"


def _mul(m1: tuple[float, ...], m2: tuple[float, ...]) -> tuple[float, ...]:
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        e1 * a2 + f1 * c2 + e2,
        e1 * b2 + f1 * d2 + f2,
    )


def _pp_from_ctm(width: int, height: int, ctm: tuple[float, ...]) -> float | None:
    if width <= 0 or height <= 0:
        return None
    a, b, c, d, _, _ = ctm
    w_pts = math.hypot(a, b)
    h_pts = math.hypot(c, d)
    if w_pts < 1e-9 or h_pts < 1e-9:
        return None
    ppi_x = width / (w_pts / 72.0)
    ppi_y = height / (h_pts / 72.0)
    return min(ppi_x, ppi_y)


def _is_image_xobject(xobj: pikepdf.Object) -> bool:
    try:
        return xobj.get("/Subtype", None) == Name.Image
    except Exception:
        return False


def _form_matrix(xobj: pikepdf.Stream) -> tuple[float, ...]:
    if "/Matrix" in xobj:
        m = xobj["/Matrix"]
        return tuple(float(x) for x in m)
    return _ID


def _walk_ops(
    ops: Iterator,
    pdf: pikepdf.Pdf,
    ctm: tuple[float, ...],
    out: dict[tuple[int, int], float],
    resources: pikepdf.Object | None,
    *,
    depth: int,
    state: dict,
) -> None:
    if depth > _MAX_FORM_DEPTH:
        return
    if depth > 0 and state["visits"] >= _MAX_FORM_VISITS:
        return
    stack = [ctm]
    for ins in ops:
        if depth == 0 and state["visits"] >= _TOP_LEVEL_MAX_WALK_OPS:
            state["page_cap_hit"] = True
            break
        if depth > 0 and state["visits"] >= _MAX_FORM_VISITS:
            break
        state["visits"] += 1
        if hasattr(ins, "operands"):
            operands, op = ins.operands, ins.operator
        else:
            operands, op = ins
        name = str(op)
        if name == "q":
            stack.append(stack[-1])
            continue
        if name == "Q":
            if len(stack) > 1:
                stack.pop()
            continue
        if name == "cm" and len(operands) >= 6:
            m = tuple(float(x) for x in operands[:6])
            stack[-1] = _mul(stack[-1], m)
            continue
        if name == "Do" and operands and resources is not None:
            raw = operands[0]
            key = raw if isinstance(raw, pikepdf.Name) else pikepdf.Name(str(raw))
            xobjs = resources.get("/XObject", {})
            if not xobjs or key not in xobjs:
                continue
            xobj = xobjs[key]
            if not isinstance(xobj, pikepdf.Stream):
                continue
            cur = stack[-1]
            if _is_image_xobject(xobj):
                try:
                    w = int(xobj.get("/Width", 0))
                    h = int(xobj.get("/Height", 0))
                except Exception:
                    continue
                ppi = _pp_from_ctm(w, h, cur)
                if ppi is not None:
                    objgen = xobj.objgen
                    out[objgen] = min(ppi, out.get(objgen, float("inf")))
            elif xobj.get("/Subtype", None) == Name.Form:
                fg = xobj.objgen
                seen: set = state["seen_forms"]
                if fg in seen:
                    continue
                seen.add(fg)
                form_ctm = _mul(cur, _form_matrix(xobj))
                sub_res = xobj.get("/Resources", resources)
                try:
                    nested = parse_bounded_content_stream(
                        xobj, decode_budget=state["decode_budget"],
                        operators=_WALK_OPS, through_last=b"Do",
                    )
                except (PageContentUnreadable, PageContentTooLarge):
                    seen.discard(fg)
                    continue
                _walk_ops(
                    nested,
                    pdf,
                    form_ctm,
                    out,
                    sub_res,
                    depth=depth + 1,
                    state=state,
                )
                seen.discard(fg)


def placed_min_ppi_by_objnum(pdf: pikepdf.Pdf) -> dict[tuple[int, int], float]:
    """Lowest placed PPI per image XObject. Uses the Rust scanner when available (native.py);
    the Python walk below is the reference and the fallback."""
    from . import native

    if native.enabled("scan"):
        from . import native_ppi

        return native.call(
            "scan", native_ppi.placed_min_ppi_by_objnum, _placed_min_ppi_by_objnum_py, pdf
        )
    return _placed_min_ppi_by_objnum_py(pdf)


def _placed_min_ppi_by_objnum_py(pdf: pikepdf.Pdf) -> dict[tuple[int, int], float]:
    out: dict[tuple[int, int], float] = {}
    for page in pdf.pages:
        state = {
            "visits": 0,
            "seen_forms": set(),
            "decode_budget": [_PAGE_WALK_DECODE_BUDGET],
            "page_cap_hit": False,
        }
        resources = page.obj.get("/Resources", page.get("/Resources", {}))
        try:
            ops = parse_bounded_content_stream(
                page, decode_budget=state["decode_budget"],
                        operators=_WALK_OPS, through_last=b"Do",
            )
        except (PageContentUnreadable, PageContentTooLarge):
            continue
        page_out: dict[int, float] = {}
        _walk_ops(ops, pdf, _ID, page_out, resources, depth=0, state=state)
        if not state.get("page_cap_hit"):
            for objgen, ppi in page_out.items():
                out[objgen] = min(ppi, out.get(objgen, float("inf")))
    return out