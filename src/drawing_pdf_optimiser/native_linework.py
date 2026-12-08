"""Rust-backed cadcomp linework steps."""
from __future__ import annotations

import math
from decimal import Decimal

from . import cadcomp as C
from . import native


def _f4(v):
    return C.fmt_num(Decimal(repr(round(v, 4))))


def drop_noop_clips(ins):
    return native.ext.drop_noop_clips(ins)


def dots_closepath(ins):
    return native.ext.dots_closepath(ins)


def cut_points(instrs, K):
    return native.ext.cut_points(instrs, K)


def chunk_keys(ins, chunks):
    return native.ext.chunk_keys(ins, chunks)


def dash_dots(ins, tol=0.005, min_run=6, max_period=8):
    return native.ext.dash_dots(ins, tol, min_run, max_period, math.hypot, _f4)


def segments_for_page(ins, chunks, unit_lens, cfg):
    return native.ext.segments_for_page(
        ins, chunks, unit_lens, bool(cfg["elide"]), bool(C.KEEP_QQ), bool(C.DASH_SAFE)
    )
