"""Rust-backed placed PPI walk."""
from __future__ import annotations

import pikepdf

from . import native
from . import ppi as _ppi
from .content_limits import (
    PageContentTooLarge,
    PageContentUnreadable,
    contents_decompressed_bytes,
    read_stream_bytes_bounded,
)


def _bounded_bytes(data_source, decode_budget):
    """The decode half of parse_bounded_content_stream, unchanged."""
    if isinstance(data_source, pikepdf.Page):
        c = data_source.obj.get("/Contents")
        return b"" if c is None else contents_decompressed_bytes(c, decode_remaining=decode_budget)
    return read_stream_bytes_bounded(data_source, budget=decode_budget)


def _py_parse_bytes(buf, operators, through_last):
    """The tokenise half of parse_bounded_content_stream, unchanged (fallback path)."""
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


def _walk_stream(buf, pdf, ctm, out, resources, *, depth, state):
    cut = buf.rfind(b"Do")
    if cut < 0:
        return _ppi._walk_ops([], pdf, ctm, out, resources, depth=depth, state=state)
    r = native.ext.ppi_scan(buf[: cut + 2], tuple(ctm))
    if r is None:
        native.FALLBACKS["scan:stream_py"] += 1
        ops = _py_parse_bytes(buf, _ppi._WALK_OPS, b"Do")
        return _ppi._walk_ops(ops, pdf, ctm, out, resources, depth=depth, state=state)
    nops, events = r
    _walk_events(nops, events, pdf, out, resources, depth=depth, state=state)


def _walk_events(nops, events, pdf, out, resources, *, depth, state):
    """ppi._walk_ops control flow, driven by (op index, name, CTM) events for 'Do' ops; the
    q/Q/cm ops in between only count towards the visit caps, exactly as in the original loop."""
    if depth > _ppi._MAX_FORM_DEPTH:
        return
    if depth > 0 and state["visits"] >= _ppi._MAX_FORM_VISITS:
        return
    cap = _ppi._TOP_LEVEL_MAX_WALK_OPS if depth == 0 else _ppi._MAX_FORM_VISITS

    def count(r):
        if r <= 0:
            return True
        done = min(r, max(0, cap - state["visits"]))
        state["visits"] += done
        if done < r:
            if depth == 0:
                state["page_cap_hit"] = True
            return False
        return True

    pos = 0
    for k, name, cur in events:
        if not count(k - pos):
            return
        if state["visits"] >= cap:
            if depth == 0:
                state["page_cap_hit"] = True
            return
        state["visits"] += 1
        pos = k + 1
        if resources is None:
            continue
        key = pikepdf.Name(name)
        xobjs = resources.get("/XObject", {})
        if not xobjs or key not in xobjs:
            continue
        xobj = xobjs[key]
        if not isinstance(xobj, pikepdf.Stream):
            continue
        if _ppi._is_image_xobject(xobj):
            try:
                w = int(xobj.get("/Width", 0))
                h = int(xobj.get("/Height", 0))
            except Exception:
                continue
            v = _ppi._pp_from_ctm(w, h, cur)
            if v is not None:
                objgen = xobj.objgen
                out[objgen] = min(v, out.get(objgen, float("inf")))
        elif xobj.get("/Subtype", None) == pikepdf.Name.Form:
            fg = xobj.objgen
            seen = state["seen_forms"]
            if fg in seen:
                continue
            seen.add(fg)
            form_ctm = _ppi._mul(cur, _ppi._form_matrix(xobj))
            sub_res = xobj.get("/Resources", resources)
            try:
                nbuf = _bounded_bytes(xobj, state["decode_budget"])
            except (PageContentUnreadable, PageContentTooLarge):
                seen.discard(fg)
                continue
            _walk_stream(nbuf, pdf, form_ctm, out, sub_res, depth=depth + 1, state=state)
            seen.discard(fg)
    count(nops - pos)


def placed_min_ppi_by_objnum(pdf):
    out = {}
    for page in pdf.pages:
        state = {
            "visits": 0,
            "seen_forms": set(),
            "decode_budget": [_ppi._PAGE_WALK_DECODE_BUDGET],
            "page_cap_hit": False,
        }
        resources = page.obj.get("/Resources", page.get("/Resources", {}))
        try:
            buf = _bounded_bytes(page, state["decode_budget"])
        except (PageContentUnreadable, PageContentTooLarge):
            continue
        page_out = {}
        _walk_stream(buf, pdf, _ppi._ID, page_out, resources, depth=0, state=state)
        if not state.get("page_cap_hit"):
            for objgen, v in page_out.items():
                out[objgen] = min(v, out.get(objgen, float("inf")))
    return out
