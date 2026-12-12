#!/usr/bin/env python3
"""cadcomp.

Pipeline (each stage optional, see --help):
  1. parse each page's content stream into instructions; canonical number formatting
  2. segment: content-defined chunking at safe top-level instruction boundaries (depth 0, outside BT/ET),
     then compact chunk chains that always co-occur (unitigs), across all sheets
  3. per segment, graphics-state elision: drop ArchiCAD's per-stroke q/Q wrappers and only emit
     colour/width/cap/join/dash when they change; state is re-emitted at each segment start so a
     segment's bytes don't depend on what came before it in a particular sheet
  4. optional coordinate quantisation (path operands only) to a grid in user-space units
  5. share: every segment whose bytes repeat (across or within sheets) and is worth more than the
     per-stream overhead is stored once and referenced from each page's /Contents array; the rest are
     merged into per-page streams
  6. Deflate with libdeflate level 12 (zlib format, standard FlateDecode)
"""
import argparse, collections, json, os, sys, time, zlib
from decimal import Decimal
import pikepdf, deflate

PATH_CON = {'m', 'l', 'c', 'v', 'y', 're', 'h'}
SETTERS = {'RG': 'SC', 'G': 'SC', 'K': 'SC', 'rg': 'FC', 'g': 'FC', 'k': 'FC',
           'w': 'w', 'J': 'J', 'j': 'j', 'M': 'M', 'd': 'd'}
# Colour operators that elide() does not model. They change the fill ('FC') or stroke ('SC')
# colour behind the tracker's back, so the tracked value must be forgotten when one is seen.
OPAQUE_COLOUR = {'cs': 'FC', 'sc': 'FC', 'scn': 'FC', 'CS': 'SC', 'SC': 'SC', 'SCN': 'SC'}
# An ExtGState can also set line width, cap, join, miter limit and dash behind the tracker's
# back (the LW, LC, LJ, ML and D entries), so gs forgets those keys too. It cannot set colour.
OPAQUE_GS_KEYS = ('w', 'J', 'j', 'M', 'd')
SAFE_IN_FLAT = PATH_CON | set(SETTERS) | {'S', 's', 'f', 'F', 'f*', 'B', 'B*', 'b', 'b*', 'n'}

GRID = None  # Decimal grid step for path coordinates (overrides --round), eg 0.02 (mm on paper here)

def fmt_num(x, rnd=None):
    if isinstance(x, bool): return 'true' if x else 'false'
    if isinstance(x, int): return str(x)
    d = Decimal(x)
    if rnd is not None and GRID is not None: d = (d / GRID).quantize(Decimal(1)) * GRID
    elif rnd is not None: d = d.quantize(Decimal(1).scaleb(-rnd))
    s = format(d.normalize(), 'f')
    if '.' in s: s = s.rstrip('0').rstrip('.')
    if s.startswith('0.'): s = s[1:]
    elif s.startswith('-0.'): s = '-' + s[2:]
    if s in ('-0', ''): s = '0'
    return s

def fmt(o, rnd=None):
    if isinstance(o, (int, Decimal, float)) and not isinstance(o, bool): return fmt_num(o, rnd)
    return o.unparse(resolved=True).decode('latin1') if hasattr(o, 'unparse') else str(o)

def ser_line(operands, op, rnd=None):
    r = rnd if op in PATH_CON else None
    return ' '.join([fmt(o, r) for o in operands] + [op])

def parse_page(page, rnd=None):
    """-> list of (line, op) with canonical formatting (rounding applied to path ops only)."""
    from .content_limits import page_decompressed_content_bytes

    out = []
    buf = page_decompressed_content_bytes(page)
    scratch = pikepdf.new()
    try:
        ins_iter = pikepdf.parse_content_stream(scratch.make_stream(buf))
    finally:
        scratch.close()
    for ins in ins_iter:
        if isinstance(ins, pikepdf.ContentStreamInlineImage):
            out.append((pikepdf.unparse_content_stream([ins]).decode('latin1'), 'INLINE IMAGE'))
            continue
        op = str(ins.operator)
        out.append((ser_line(list(ins.operands), op, rnd), op))
    return out

DASH_SAFE = False  # option: never elide dash state
KEEP_QQ = True  # keep a q/Q pair around each stroke: pdf.js renders back-to-back strokes without a
                # save/restore between them differently where they overlap (measured), so we hoist the
                # state setters out of the block but keep the wrapper

def drop_noop_clips(ins):
    """'q <path> W n Q' (or W*) sets a clip and restores it without painting anything: a no-op."""
    out = []; i = 0; n = len(ins)
    while i < n:
        if ins[i][1] == 'q':
            j = i + 1
            while j < n and ins[j][1] in PATH_CON: j += 1
            if j + 2 < n and j > i + 1 and ins[j][1] in ('W', 'W*') and ins[j + 1][1] == 'n' and ins[j + 2][1] == 'Q':
                i = j + 3; continue
        out.append(ins[i]); i += 1
    return out

def _dot_block(ins, i):
    """If ins[i:] starts 'q <setters> x y m x y l S <setters> Q', return (x, y, setter_lines, end_index)."""
    n = len(ins)
    if i >= n or ins[i][1] != 'q': return None
    j = i + 1; pre = []
    while j < n and ins[j][1] in SETTERS and ins[j][1] != 'd': pre.append(ins[j][0]); j += 1
    if j + 2 >= n or ins[j][1] != 'm' or ins[j + 1][1] != 'l' or ins[j + 2][1] != 'S': return None
    a = ins[j][0].split(); b = ins[j + 1][0].split()
    if a[:2] != b[:2]: return None
    k = j + 3
    while k < n and ins[k][1] in SETTERS and ins[k][1] != 'd': k += 1
    if k >= n or ins[k][1] != 'Q': return None
    return float(a[0]), float(a[1]), tuple(pre), k + 1

def dash_dots(ins, tol=0.005, min_run=6, max_period=8):
    """EXPERIMENT (max preset): a run of collinear round-cap dots whose gaps repeat with a short period
    becomes ONE zero-length-dash stroke: '[0 g1 0 g2 ...] 0 d x0 y0 m x1 y1 l S'. Each dot lands within
    `tol` (user units, mm here) of where it was. Lossy (sub-0.005 mm), so only for the max preset."""
    out = []; i = 0; n = len(ins); runs = 0; dots = 0
    while i < n:
        d0 = _dot_block(ins, i)
        if not d0: out.append(ins[i]); i += 1; continue
        pts = [(d0[0], d0[1])]; ends = [d0[3]]; j = d0[3]

        def _more(limit):
            # extend pts/ends with same-style dots up to `limit` points; False when the run ended
            nonlocal j
            while len(pts) < limit:
                d = _dot_block(ins, j)
                if not d or d[2] != d0[2]: return False
                pts.append((d[0], d[1])); ends.append(d[3]); j = d[3]
            return True

        # Collect lazily: only the collinear prefix (m points) is ever used once the run has
        # min_run dots, so stop scanning at the first off-line dot instead of always reading
        # up to 2000 dots (that made irregular stipple O(n * 2000)). Same output as before.
        _more(min_run)
        best = None; m = len(pts)
        if len(pts) >= min_run:
            import math
            x0, y0 = pts[0]; dx, dy = pts[1][0] - x0, pts[1][1] - y0; L = math.hypot(dx, dy)
            if L <= 0:
                _more(2000); m = len(pts)
            if L > 0:
                ux, uy = dx / L, dy / L; t = [0.0]; m = 1; k = 1
                while True:
                    if k >= len(pts) and not _more(min(2000, len(pts) + 1)): break
                    if k >= len(pts): break
                    x, y = pts[k]
                    tt = (x - x0) * ux + (y - y0) * uy; off = -(x - x0) * uy + (y - y0) * ux
                    if abs(off) > tol or tt <= t[-1] + 1e-6: break
                    t.append(tt); m += 1; k += 1
                gaps = [t[k + 1] - t[k] for k in range(len(t) - 1)]
                for p in range(1, max_period + 1):
                    if len(gaps) < 2 * p: break
                    pat = [sum(gaps[k::p]) / len(gaps[k::p]) for k in range(p)]
                    ok = 1; pos = 0.0
                    for k, g in enumerate(gaps):
                        pos += pat[k % p]
                        if abs(pos - t[k + 1]) > tol: break
                        ok = k + 2
                    if ok >= min_run and (best is None or ok > best[0]): best = (ok, pat)
                    if best and best[0] == len(t): break
        if best:
            cnt, pat = best
            if cnt < 1 or cnt > len(ends):
                out.append(ins[i]); i += 1; continue
            tl = sum(pat[k % len(pat)] for k in range(cnt - 1))
            ext = 0.05 * min(pat)
            x1, y1 = x0 + ux * (tl + ext), y0 + uy * (tl + ext)
            f = lambda v: fmt_num(Decimal(repr(round(v, 4))))
            out.append(('q', 'q'))
            for l in d0[2]: out.append((l, l.split()[-1]))
            out.append(('[' + ' '.join('0 ' + f(g) for g in pat) + '] 0 d', 'd'))
            out.append((f'{f(x0)} {f(y0)} m', 'm')); out.append((f'{f(x1)} {f(y1)} l', 'l'))
            out.append(('S', 'S')); out.append(('Q', 'Q'))
            runs += 1; dots += cnt; i = ends[cnt - 1]; continue
        # no run here: emit the dots that can't start a run (keeps this linear on irregular stipple)
        skip = len(pts) if len(pts) < min_run else max(1, m - 1)
        if skip < 1 or skip > len(ends):
            out.append(ins[i]); i += 1; continue
        out.extend(ins[i:ends[skip - 1]]); i = ends[skip - 1]
    return out

def dots_closepath(ins):
    """EXPERIMENT (e): rewrite zero-length stipple dots 'x y m x y l' as 'x y m h' (single-point closed
    subpath; ISO 32000 8.5.3.2 says S paints it as a round dot when round caps are set)."""
    out = []; i = 0; n = len(ins)
    while i < n:
        if i + 1 < n and ins[i][1] == 'm' and ins[i + 1][1] == 'l' and ins[i][0][:-1] == ins[i + 1][0][:-1] \
                and (i + 2 >= n or ins[i + 2][1] not in PATH_CON):
            out.append(ins[i]); out.append(('h', 'h')); i += 2; continue
        out.append(ins[i]); i += 1
    return out

def elide(instrs, state):
    """Graphics-state elision on a list of (line, op). `state` = (des, dstack): the desired (inherited)
    graphics state and the q-stack of desired states carried over from the previous segment. The
    emitted state is treated as unknown at segment start, so every segment re-emits what it needs and
    its bytes do not depend on the preceding segment's bytes. Returns (lines, state_out)."""
    setters = {k: v for k, v in SETTERS.items() if not (DASH_SAFE and k == 'd')}
    safe = SAFE_IN_FLAT - ({'d'} if DASH_SAFE else set())
    des_in, dstack_in = state
    res = []; des = dict(des_in); emi = {}; dstack = [dict(x) for x in dstack_in]; estack = [{} for _ in dstack_in]; pend = []
    def flush():
        for k, v in des.items():
            if emi.get(k) != v: res.append(v); emi[k] = v
        res.extend(pend); pend.clear()
    i = 0; n = len(instrs)
    while i < n:
        line, op = instrs[i]
        if op == 'q':
            j = i + 1; ok = True
            while j < n and instrs[j][1] != 'Q':
                if instrs[j][1] not in safe: ok = False; break
                j += 1
            if ok and j < n:
                saved = dict(des)
                if KEEP_QQ:
                    end = j  # setters right before Q are no-ops (Q restores them): drop
                    while end - 1 > i and instrs[end - 1][1] in setters: end -= 1
                    bdes = dict(des); started = False
                    for k in range(i + 1, end):
                        l2, p2 = instrs[k]
                        if p2 in setters:
                            if started: res.append(l2)  # mid-block change: keep it inside the block
                            else: bdes[setters[p2]] = l2
                            continue
                        if not started:
                            if pend: flush()  # any pending outer path first (rare)
                            for kk, v in bdes.items():  # hoist the block's state out in front of q
                                if emi.get(kk) != v: res.append(v); emi[kk] = v
                            res.append('q'); started = True
                        res.append(l2)
                    if started: res.append('Q')  # emi stays as it was at q
                    des = saved; i = j + 1; continue
                for k in range(i + 1, j):
                    l2, p2 = instrs[k]
                    if p2 in setters: des[setters[p2]] = l2
                    elif p2 in PATH_CON: pend.append(l2)
                    else: flush(); res.append(l2)
                des = saved; i = j + 1; continue
            flush(); res.append(line); dstack.append(dict(des)); estack.append(dict(emi)); i += 1; continue
        if op == 'Q':
            flush(); res.append(line)
            if dstack: des = dstack.pop(); emi = estack.pop()
            i += 1; continue
        if op in setters: des[setters[op]] = line; i += 1; continue
        if op in OPAQUE_COLOUR:
            key = OPAQUE_COLOUR[op]
            des.pop(key, None)
            flush(); res.append(line)
            emi.pop(key, None)
            i += 1; continue
        if op == 'gs':
            # Flush first: a setter seen just before gs (a common ArchiCAD pattern) is
            # still in effect when gs applies, so it must be emitted before the gs line.
            # Only then forget the keys, so a later repeat is emitted again.
            flush(); res.append(line)
            for key in OPAQUE_GS_KEYS: des.pop(key, None); emi.pop(key, None)
            i += 1; continue
        if op in PATH_CON: pend.append(line)
        else: flush(); res.append(line)
        i += 1
    flush()
    return res, (des, dstack)

def cut_points(instrs, K):
    """Content-defined cut points. A cut may only follow a 'Q' (so it never splits a q..Q block that
    elision might flatten), outside BT/ET. It is taken when the crc32 of the most recent path or
    text-showing instruction (i.e. real geometry/text, not the constant state resets) is 0 mod K, so
    cut positions depend on content, not offsets, and identical runs on different sheets get
    identical cuts (the LBFS/FastCDC idea applied to instructions instead of bytes)."""
    cuts = []; inbt = False; n = len(instrs); h = 1
    for i, (line, op) in enumerate(instrs):
        if op in PATH_CON or op in ('Tj', 'TJ', "'", '"', 'Do'): h = zlib.crc32(line.encode('latin1'))
        if op == 'BT': inbt = True
        elif op == 'ET': inbt = False
        elif op == 'Q' and not inbt and i + 1 < n and h % K == 0:
            cuts.append(i + 1); h = 1
    return cuts

def unitigs(page_chunks):
    """page_chunks: list per page of chunk keys (hashable). Compact chains that always co-occur.
    Returns list per page of tuples of original chunk indices (start,end) groups."""
    ids = {}; seqs = [[ids.setdefault(c, len(ids)) for c in p] for p in page_chunks]
    parts = [[i] for i in range(len(ids))]
    merged = {}
    while True:
        succ = collections.defaultdict(set); pred = collections.defaultdict(set)
        for s in seqs:
            for i, x in enumerate(s):
                succ[x].add(s[i + 1] if i + 1 < len(s) else -1)
                pred[x].add(s[i - 1] if i > 0 else -1)
        changed = False
        for si, s in enumerate(seqs):
            out = []
            for x in s:
                if out:
                    a = out[-1]
                    if a != x and succ[a] == {x} and pred[x] == {a}:
                        nid = merged.get((a, x))
                        if nid is None:
                            nid = len(parts); parts.append(parts[a] + parts[x]); merged[(a, x)] = nid
                        out[-1] = nid; changed = True; continue
                out.append(x)
            seqs[si] = out
        if not changed: break
    return seqs, parts

def z(b): return bytes(deflate.zlib_compress(b, 12))

def run_cadcomp(
    src: str,
    dst: str,
    *,
    elide: bool = True,
    share: bool = True,
    K: int = 16,
    round_: int | None = None,
    stream_overhead: int = 150,
    keep_qq: bool = True,
    dashdots: bool = False,
    grid: str | None = None,
    dash_tol: float = 0.005,
    dots: bool = False,
    brotli: bool = False,
    zlib_only: bool = False,
    progress=None,
    cancel=None,
    preset: str = "good",
) -> dict:
    """Run CAD-aware content-stream compression. Returns summary dict."""
    from collections.abc import Callable

    class _Args:
        pass

    a = _Args()
    a.src = src
    a.dst = dst
    a.no_elide = not elide
    a.no_share = not share
    a.K = K
    a.round = round_
    a.stream_overhead = stream_overhead
    a.no_keep_qq = not keep_qq
    a.unsafe_dash = False
    a.brotli = brotli
    a.dashdots = dashdots
    a.grid = grid
    a.dash_tol = dash_tol
    a.dots = dots
    a.zlib = zlib_only
    a.progress = progress if callable(progress) else None
    a.cancel = cancel if callable(cancel) else None
    a.preset = preset
    global z, GRID, DASH_SAFE, KEEP_QQ
    saved_state = (z, GRID, DASH_SAFE, KEEP_QQ)
    try:
        if a.brotli or a.zlib or a.no_share:
            return _cadcomp_body_legacy(a)
        return _cadcomp_body(a)
    finally:
        z, GRID, DASH_SAFE, KEEP_QQ = saved_state


def _cadcomp_body_legacy(a) -> dict:
    global z, GRID
    global KEEP_QQ
    KEEP_QQ = not a.no_keep_qq
    FILTER = pikepdf.Name.FlateDecode
    if a.brotli:
        import brotli
        z = lambda b: brotli.compress(b, quality=11, lgwin=24); FILTER = pikepdf.Name('/BrotliDecode')
    if a.zlib: z = lambda b: zlib.compress(b, 9)
    t0 = time.time()
    pdf = pikepdf.open(a.src)
    if a.grid: GRID = Decimal(a.grid); a.round = a.round if a.round is not None else 6
    P = [parse_page(p, a.round) for p in pdf.pages]
    if not a.no_elide: P = [drop_noop_clips(x) for x in P]
    if a.dashdots:
        global DASH_SAFE
        DASH_SAFE = True  # dash state must never leak out of its block
        P = [dash_dots(x, tol=a.dash_tol) for x in P]
    if a.dots: P = [dots_closepath(x) for x in P]
    t_parse = time.time() - t0
    # chunking
    chunks = []
    for ins in P:
        cs = [0] + cut_points(ins, a.K) + [len(ins)] if not a.no_share else [0, len(ins)]
        chunks.append([(cs[i], cs[i + 1]) for i in range(len(cs) - 1) if cs[i + 1] > cs[i]])
    keys = [[ '\n'.join(l for l, _ in P[pi][s:e]) for s, e in ch] for pi, ch in enumerate(chunks)]
    seqs, parts = unitigs(keys) if not a.no_share else ([[i] for i in range(len(P))], None)
    # flatten unitig ids back to instruction ranges per page, then elide each segment with state carry
    seg_bytes = []  # per page list of bytes
    for pi in range(len(P)):
        st = ({}, []); out = []; ci = 0
        units = seqs[pi]
        for u in units:
            n = len(parts[u]) if parts else 1
            s = chunks[pi][ci][0]; e = chunks[pi][ci + n - 1][1]; ci += n
            ins = P[pi][s:e]
            if a.no_elide: lines = [l for l, _ in ins]
            else: lines, st = elide(ins, st)
            out.append(('\n'.join(lines) + '\n').encode('latin1'))
        seg_bytes.append(out)
    occ = collections.Counter(b for segs in seg_bytes for b in segs)
    zc = {}
    def zlen(b):
        if b not in zc: zc[b] = len(z(b))
        return zc[b]
    share = set()
    if not a.no_share:
        for b, c in occ.items():
            if c > 1 and (c - 1) * zlen(b) * 0.85 > a.stream_overhead + c * 8: share.add(b)
    # build pages
    objs = {}; nstreams = 0; stats = dict(shared_raw=0, unique_raw=0)
    def mk(data):
        s = pdf.make_stream(b''); s.write(z(data), filter=FILTER)
        return pdf.make_indirect(s)
    for pi, page in enumerate(pdf.pages):
        arr = []; buf = []
        segs = seg_bytes[pi]
        for b in segs:
            if b in share:
                if buf: arr.append(mk(b''.join(buf))); nstreams += 1; stats['unique_raw'] += sum(map(len, buf)); buf = []
                if b not in objs: objs[b] = mk(b); nstreams += 1; stats['shared_raw'] += len(b)
                arr.append(objs[b])
            else: buf.append(b)
        if buf: arr.append(mk(b''.join(buf))); nstreams += 1; stats['unique_raw'] += sum(map(len, buf))
        page.obj.Contents = pikepdf.Array(arr) if len(arr) > 1 else arr[0]
    pdf.save(
        a.dst,
        object_stream_mode=pikepdf.ObjectStreamMode.generate,
        recompress_flate=False,
        fix_metadata_version=False,
    )
    # self-check: re-open the output; each page's /Contents array, decoded and concatenated, must equal
    # the page's unshared stream byte for byte (proves sharing is lossless, independent of rendering)
    t_chk = time.time()
    if not a.brotli:
        chk = pikepdf.open(a.dst)
        for pi, p in enumerate(chk.pages):
            c = p.obj.Contents; arr = c if isinstance(c, pikepdf.Array) else [c]
            _verify_saved_page_streams(p, seg_bytes[pi], pi + 1)
    info = dict(self_check_s=round(time.time() - t_chk, 1), src=a.src, dst=a.dst, size=os.path.getsize(a.dst), MiB=round(os.path.getsize(a.dst) / 2**20, 2),
                elide=not a.no_elide, keep_qq=not a.no_keep_qq, dots=a.dots, dashdots=a.dashdots, brotli=a.brotli, share=not a.no_share, K=a.K, round=a.round, grid=a.grid, dash_tol=a.dash_tol,
                shared_segments=len(objs), streams=nstreams, parse_s=round(t_parse, 1),
                total_s=round(time.time() - t0, 1), **stats)
    return info


import hashlib
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

_LOG = logging.getLogger(__name__)

from .cad_workers import (
    cadcomp_page_timeout_s,
    choose_cadcomp_workers,
    choose_deflate_threads,
)
from .content_limits import (
    MAX_DECOMPRESSED_PAGE_CONTENT_BYTES,
    PageContentTooLarge,
    PageContentUnreadable,
    largest_page_decompressed_mib,
    read_stream_bytes_bounded,
)
from .errors import CadcompPageTimeout, CadcompPoolSpawnStall, OptimiseCancelled

_W_PDF = {}
_ACTIVE_CADCOMP_POOL = None
# Pool currently inside termination (the active global is cleared first);
# the atexit kill escalation reads worker processes from here.
_TERMINATING_CADCOMP_POOL = None

_PARSE_CACHE_MIN_S = 5.0
_PARSE_CACHE_MAX_BYTES = 256 * 1024 * 1024
_PARSE_CACHE_TUPLE_OVERHEAD = 200
_JOB_START_UNSET = -1.0
# Spawn workers cannot pickle PageContentTooLarge; parent converts this to an abort.
_PAGE_CONTENT_TOO_LARGE_MARKER = ("__DPO_PAGE_CONTENT_TOO_LARGE__",)


class _WorkerParseCache:
    """Per-process parse cache: slow pages only, bounded by estimated bytes."""

    def __init__(self) -> None:
        self._data: dict[tuple[str, int], tuple] = {}
        self._order: list[tuple[str, int]] = []
        self._bytes = 0

    @staticmethod
    def _estimate(result: tuple) -> int:
        ins, _chunks = result
        return sum(_PARSE_CACHE_TUPLE_OVERHEAD + len(line) for line, _ in ins)

    def put(self, key: tuple[str, int], result: tuple) -> None:
        est = self._estimate(result)
        if est > _PARSE_CACHE_MAX_BYTES:
            return
        if key in self._data:
            self._order.remove(key)
            self._bytes -= self._estimate(self._data.pop(key))
        while self._bytes + est > _PARSE_CACHE_MAX_BYTES and self._order:
            old = self._order.pop(0)
            self._bytes -= self._estimate(self._data.pop(old))
        self._data[key] = result
        self._order.append(key)
        self._bytes += est

    def pop(self, key: tuple[str, int]) -> tuple | None:
        if key not in self._data:
            return None
        self._order.remove(key)
        result = self._data.pop(key)
        self._bytes -= self._estimate(result)
        return result


_W_PARSE_CACHE = _WorkerParseCache()
_JOB_STARTS_ARRAY = None


def _pool_worker_init(job_starts_array) -> None:
    global _JOB_STARTS_ARRAY
    _JOB_STARTS_ARRAY = job_starts_array


def _worker_job_starts(cfg: dict):
    if _JOB_STARTS_ARRAY is not None:
        return _JOB_STARTS_ARRAY
    return cfg.get("job_starts")


def _job_start_read(job_starts, pi: int) -> float | None:
    if job_starts is None:
        return None
    if isinstance(job_starts, dict):
        return job_starts.get(pi)
    started = float(job_starts[pi])
    return None if started < 0.0 else started


def _job_start_mark(job_starts, pi: int, t: float) -> None:
    if job_starts is None:
        return
    job_starts[pi] = t


def _job_start_clear(job_starts, pi: int) -> None:
    if job_starts is None:
        return
    if isinstance(job_starts, dict):
        job_starts.pop(pi, None)
    else:
        job_starts[pi] = _JOB_START_UNSET


def _page_raw_content_bytes(page: pikepdf.Page) -> int:
    c = page.obj.get("/Contents", None)
    if c is None:
        return 0
    streams = c if isinstance(c, pikepdf.Array) else [c]
    total = 0
    for stream in streams:
        try:
            total += len(stream.read_raw_bytes())
        except (AttributeError, TypeError, pikepdf.PdfError):
            pass
    return total


def _cadcomp_page_timeouts(preset: str, pdf: pikepdf.Pdf) -> list[float]:
    return [
        cadcomp_page_timeout_s(preset, _page_raw_content_bytes(page))
        for page in pdf.pages
    ]


def register_active_cadcomp_pool(pool) -> None:
    global _ACTIVE_CADCOMP_POOL
    _ACTIVE_CADCOMP_POOL = pool


def unregister_active_cadcomp_pool(pool) -> None:
    global _ACTIVE_CADCOMP_POOL
    if pool is None:
        _ACTIVE_CADCOMP_POOL = None
        return
    if _ACTIVE_CADCOMP_POOL is pool:
        _ACTIVE_CADCOMP_POOL = None


def terminate_active_cadcomp_pool() -> None:
    global _ACTIVE_CADCOMP_POOL, _TERMINATING_CADCOMP_POOL
    pool = _ACTIVE_CADCOMP_POOL
    _ACTIVE_CADCOMP_POOL = None
    _TERMINATING_CADCOMP_POOL = pool
    try:
        _terminate_cadcomp_pool(pool)
    finally:
        if _TERMINATING_CADCOMP_POOL is pool:
            _TERMINATING_CADCOMP_POOL = None


def kill_active_cadcomp_pool(*, timeout_s: float = 2.0) -> None:
    """Last-resort SIGKILL for cadcomp workers at exit.

    Used by the GUI atexit path after the bounded terminate wait: a
    worker ignoring SIGTERM must not outlive the interpreter. The join
    wait across all workers shares the single timeout_s budget.
    """
    pool = _TERMINATING_CADCOMP_POOL or _ACTIVE_CADCOMP_POOL
    if pool is None:
        return
    procs = list(getattr(pool, "_pool", None) or [])
    killed = []
    for proc in procs:
        try:
            proc.kill()
        except Exception:
            continue
        killed.append(proc)
    deadline = time.monotonic() + max(0.0, timeout_s)
    for proc in killed:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            proc.join(timeout=remaining)
        except Exception:
            pass


def _pool_spawn_executable() -> str:
    import sys

    if not getattr(sys, "frozen", False):
        return sys.executable
    # Pool workers must re-exec the same PyInstaller bundle as the parent process.
    # Pointing mp.set_executable at a sibling DrawingPDFOptimiserSpawnSmoke.exe breaks
    # Windows spawn (mismatched bootstrap / _MEIPASS): workers never start and the parent
    # spins in _pool_apply_all until CI kills it.
    return sys.executable


def _ensure_spawn_executable() -> None:
    import multiprocessing as mp

    if getattr(sys, "frozen", False):
        mp.set_executable(_pool_spawn_executable())


def _cadcomp_check_cancel(cancel: Callable[[], bool] | None) -> None:
    if cancel is not None and cancel():
        raise OptimiseCancelled()


def _cadcomp_emit_progress(
    progress: Callable[[float, str], None] | None,
    cancel: Callable[[], bool] | None,
    fraction: float,
    step: str,
) -> None:
    _cadcomp_check_cancel(cancel)
    if progress is not None:
        progress(min(1.0, max(0.0, fraction)), step)


def _terminate_cadcomp_pool(pool) -> None:
    if pool is None:
        return
    try:
        pool.terminate()
    except Exception:
        pass
    try:
        pool.join()
    except Exception:
        pass


def _task_page_timeout_s(
    task: tuple,
    page_timeouts: list[float] | None,
    default_timeout_s: float,
) -> float:
    if page_timeouts is not None and len(task) >= 3:
        pi = task[2]
        if isinstance(pi, int) and 0 <= pi < len(page_timeouts):
            return page_timeouts[pi]
    return default_timeout_s


_POOL_SPAWN_STALL_S = 90.0


def _pool_has_dead_worker(pool) -> bool:
    procs = getattr(pool, "_pool", None)
    if not procs:
        return False
    try:
        return any(not p.is_alive() for p in procs)
    except Exception:
        return False


def _pending_page_index(task: tuple) -> int | None:
    if len(task) < 3:
        return None
    pi = task[2]
    return pi if isinstance(pi, int) else None


def _pending_has_unstarted(pending: dict, job_starts) -> bool:
    if job_starts is None:
        return False
    for task in pending.values():
        pi = _pending_page_index(task)
        if pi is None:
            continue
        if _job_start_read(job_starts, pi) is None:
            return True
    return False


def _pending_has_started_in_flight(pending: dict, job_starts) -> bool:
    if job_starts is None:
        return False
    for task in pending.values():
        pi = _pending_page_index(task)
        if pi is None and len(task) >= 3:
            continue
        if pi is not None and _job_start_read(job_starts, pi) is not None:
            return True
    return False


def _pool_apply_all(
    pool,
    func,
    tasks,
    *,
    timeout_s: float,
    page_timeouts: list[float] | None = None,
    job_starts=None,
    cancel: Callable[[], bool] | None,
    on_each_complete: Callable[[], None] | None,
):
    if job_starts is None and tasks and len(tasks[0]) >= 2 and isinstance(
        tasks[0][1], dict
    ):
        job_starts = tasks[0][1].get("job_starts")
    pending: dict = {}
    for task in tasks:
        ar = pool.apply_async(func, (task,))
        pending[ar] = task
    pool_started_at = time.monotonic()
    last_progress_at = pool_started_at
    spawn_started = False

    while pending:
        _cadcomp_check_cancel(cancel)
        progressed = False
        for ar, task in list(pending.items()):
            if ar.ready():
                spawn_started = True
                try:
                    yield ar.get(timeout=0)
                except Exception:
                    _terminate_cadcomp_pool(pool)
                    raise
                del pending[ar]
                if job_starts is not None and len(task) >= 3:
                    _job_start_clear(job_starts, task[2])
                last_progress_at = time.monotonic()
                if on_each_complete is not None:
                    on_each_complete()
                progressed = True
                continue
            if job_starts is not None and len(task) >= 3:
                pi = task[2]
                if isinstance(pi, int) and _job_start_read(job_starts, pi) is not None:
                    spawn_started = True
            if job_starts is None or len(task) < 3:
                continue
            started = _job_start_read(job_starts, task[2])
            if started is None:
                continue
            limit = _task_page_timeout_s(task, page_timeouts, timeout_s)
            if time.monotonic() - started > limit:
                _terminate_cadcomp_pool(pool)
                raise CadcompPageTimeout(
                    "Compressing linework took too long on one page. The original was not changed."
                )
        if pending and not spawn_started:
            stall_s = time.monotonic() - pool_started_at
            if stall_s > _POOL_SPAWN_STALL_S:
                _terminate_cadcomp_pool(pool)
                raise CadcompPoolSpawnStall(
                    "Parallel linework pool workers failed to start within "
                    f"{stall_s:.0f} s (limit {_POOL_SPAWN_STALL_S:.0f} s)."
                )
        if pending and spawn_started:
            if _pool_has_dead_worker(pool):
                _terminate_cadcomp_pool(pool)
                raise CadcompPoolSpawnStall(
                    "A parallel linework worker process exited unexpectedly."
                )
            has_unstarted = _pending_has_unstarted(pending, job_starts)
            in_flight = _pending_has_started_in_flight(pending, job_starts)
            if has_unstarted and not in_flight:
                idle_s = time.monotonic() - last_progress_at
                if idle_s > _POOL_SPAWN_STALL_S:
                    _terminate_cadcomp_pool(pool)
                    raise CadcompPoolSpawnStall(
                        "Parallel pool made no completion progress for "
                        f"{idle_s:.0f} s while one or more pages had not started "
                        f"(limit {_POOL_SPAWN_STALL_S:.0f} s)."
                    )
        if pending and not progressed:
            time.sleep(0.05)


def _verify_saved_page_streams(page, expected: list[bytes], page_number: int) -> None:
    c = page.obj.Contents
    arr = c if isinstance(c, pikepdf.Array) else [c]
    budget = [MAX_DECOMPRESSED_PAGE_CONTENT_BYTES]
    got = b"".join(
        read_stream_bytes_bounded(s, budget=budget) for s in arr
    )
    if got != b"".join(expected):
        raise ValueError(
            f"page {page_number}: shared streams do not reassemble"
        )


def _w_setup(src, cfg):
    global GRID, KEEP_QQ, DASH_SAFE
    GRID = Decimal(cfg["grid"]) if cfg["grid"] else None
    KEEP_QQ = cfg["keep_qq"]
    DASH_SAFE = cfg["dashdots"]
    if src not in _W_PDF:
        _W_PDF.clear()
        _W_PDF[src] = pikepdf.open(src)
    return _W_PDF[src]


def _page_instrs(
    pdf,
    pi,
    cfg,
    *,
    src: str | None = None,
    parse_cache: _WorkerParseCache | None = None,
):
    t0 = time.monotonic()
    from .fastparse import parse_page_fast

    ins = parse_page_fast(pdf.pages[pi], cfg["round"])
    if cfg["elide"]:
        ins = drop_noop_clips(ins)
    if cfg["dashdots"]:
        ins = dash_dots(ins, tol=cfg["dash_tol"])
    if cfg["dots"]:
        ins = dots_closepath(ins)
    if cfg["share"]:
        cs = [0] + cut_points(ins, cfg["K"]) + [len(ins)]
    else:
        cs = [0, len(ins)]
    chunks = [(cs[i], cs[i + 1]) for i in range(len(cs) - 1) if cs[i + 1] > cs[i]]
    result = (ins, chunks)
    if (
        parse_cache is not None
        and src is not None
        and time.monotonic() - t0 >= _PARSE_CACHE_MIN_S
    ):
        parse_cache.put((src, pi), result)
    return result


def _w_phase1_page(args):
    src, cfg, pi = args
    _job_start_mark(_worker_job_starts(cfg), pi, time.monotonic())
    try:
        pdf = _w_setup(src, cfg)
        ins, chunks = _page_instrs(
            pdf, pi, cfg, src=src, parse_cache=_W_PARSE_CACHE
        )
    except PageContentTooLarge:
        return pi, _PAGE_CONTENT_TOO_LARGE_MARKER
    except IndexError:
        _LOG.warning("Skipping page %s after linework index failure", pi)
        return pi, None
    except (PageContentUnreadable, UnicodeDecodeError, pikepdf.PdfError):
        return pi, None
    return pi, _chunk_keys(ins, chunks)


def _chunk_keys(ins, chunks):
    return [
        hashlib.blake2b(
            '\n'.join(l for l, _ in ins[s:e]).encode('utf-8', 'surrogatepass'),
            digest_size=20,
        ).digest()
        for s, e in chunks
    ]


def _segments_for_page(ins, chunks, unit_lens, cfg):
    st = ({}, []); out = []; ci = 0
    for n in unit_lens:
        s = chunks[ci][0]; e = chunks[ci + n - 1][1]; ci += n
        sub = ins[s:e]
        if not cfg["elide"]: lines = [l for l, _ in sub]
        else: lines, st = elide(sub, st)
        out.append(('\n'.join(lines) + '\n').encode('latin1'))
    return out


def _cadcomp_fill_keys_inproc(
    pdf,
    src: str,
    cfg: dict,
    keys: list,
    skip_pages: set[int],
    inproc_parse_cache: _WorkerParseCache,
    *,
    progress,
    cancel,
    npages: int,
    on_each_complete: Callable[[], None] | None,
) -> None:
    """Finish phase-1 keys in-process for pages the pool did not complete."""
    _w_setup(src, cfg)
    for pi in range(npages):
        if pi in skip_pages or keys[pi] is not None:
            continue
        _cadcomp_check_cancel(cancel)
        if progress is not None or on_each_complete is not None:
            _cadcomp_emit_progress(
                progress,
                cancel,
                0.45 * (pi + 1) / max(1, npages),
                "Compressing linework",
            )
        try:
            ins, chunks = _page_instrs(
                pdf,
                pi,
                cfg,
                src=src,
                parse_cache=inproc_parse_cache,
            )
        except PageContentTooLarge:
            raise
        except IndexError:
            _LOG.warning("Skipping page %s after linework index failure", pi)
            skip_pages.add(pi)
            keys[pi] = []
            continue
        except (
            PageContentUnreadable,
            UnicodeDecodeError,
            pikepdf.PdfError,
        ):
            skip_pages.add(pi)
            keys[pi] = []
            continue
        keys[pi] = _chunk_keys(ins, chunks)
        del ins
        if on_each_complete is not None:
            on_each_complete()


def _cadcomp_fill_seg_bytes_inproc(
    pdf,
    src: str,
    cfg: dict,
    seg_bytes: list,
    unit_lens,
    skip_pages: set[int],
    inproc_parse_cache: _WorkerParseCache,
    *,
    progress,
    cancel,
    npages: int,
    on_each_complete: Callable[[], None] | None,
) -> None:
    _w_setup(src, cfg)
    for pi in range(npages):
        if pi in skip_pages or seg_bytes[pi] is not None:
            continue
        _cadcomp_check_cancel(cancel)
        _cadcomp_emit_progress(
            progress,
            cancel,
            0.45 + 0.4 * (pi + 1) / max(1, npages),
            "Compressing linework",
        )
        cached = inproc_parse_cache.pop((src, pi))
        if cached is not None:
            ins, chunks = cached
        else:
            try:
                ins, chunks = _page_instrs(pdf, pi, cfg)
            except PageContentTooLarge:
                raise
            except IndexError:
                _LOG.warning("Skipping page %s after linework index failure", pi)
                skip_pages.add(pi)
                continue
            except PageContentUnreadable:
                skip_pages.add(pi)
                continue
        seg_bytes[pi] = _segments_for_page(ins, chunks, unit_lens[pi], cfg)
        if on_each_complete is not None:
            on_each_complete()


def _w_phase2_page(args):
    src, cfg, pi, unit_lens = args
    _job_start_mark(_worker_job_starts(cfg), pi, time.monotonic())
    pdf = _w_setup(src, cfg)
    key = (src, pi)
    cached = _W_PARSE_CACHE.pop(key)
    if cached is not None:
        ins, chunks = cached
    else:
        try:
            ins, chunks = _page_instrs(pdf, pi, cfg)
        except PageContentTooLarge:
            return pi, _PAGE_CONTENT_TOO_LARGE_MARKER
        except IndexError:
            _LOG.warning("Skipping page %s after linework index failure", pi)
            return pi, None
        except PageContentUnreadable:
            return pi, None
    return pi, _segments_for_page(ins, chunks, unit_lens, cfg)


def _cadcomp_body(a) -> dict:
    global GRID, KEEP_QQ, DASH_SAFE
    assert not a.brotli and not a.zlib
    zthreads = choose_deflate_threads()
    progress = a.progress
    cancel = a.cancel
    t0 = time.time()
    if a.grid and a.round is None:
        a.round = 6
    cfg = dict(
        grid=a.grid,
        round=a.round,
        keep_qq=not a.no_keep_qq,
        dashdots=a.dashdots,
        dash_tol=a.dash_tol,
        dots=a.dots,
        elide=not a.no_elide,
        share=not a.no_share,
        K=a.K,
    )
    _cadcomp_emit_progress(progress, cancel, 0.0, "Compressing linework")
    pdf = pikepdf.open(a.src)
    largest_mib = largest_page_decompressed_mib(pdf)
    workers = choose_cadcomp_workers(largest_page_decoded_mib=largest_mib)
    npages = len(pdf.pages)
    FILTER = pikepdf.Name.FlateDecode
    pool = None
    owned_pool = None
    skip_pages: set[int] = set()
    job_starts_arr = None
    if workers > 0:
        import multiprocessing as mp

        _ensure_spawn_executable()
        ctx = mp.get_context("spawn")
        job_starts_arr = ctx.Array("d", [_JOB_START_UNSET] * npages)
        pool = ctx.Pool(
            workers,
            initializer=_pool_worker_init,
            initargs=(job_starts_arr,),
        )
        owned_pool = pool
        register_active_cadcomp_pool(owned_pool)
    pool_closed = False
    page_timeouts = _cadcomp_page_timeouts(getattr(a, "preset", "good"), pdf)
    default_timeout_s = max(page_timeouts) if page_timeouts else 120.0
    inproc_parse_cache = _WorkerParseCache()
    try:
        t_parse = 0.0
        if pool:
            keys = [None] * npages  # type: ignore[list-item]
            done = 0

            def _phase1_done() -> None:
                nonlocal done
                done += 1
                _cadcomp_emit_progress(
                    progress,
                    cancel,
                    0.45 * done / max(1, npages),
                    "Compressing linework",
                )

            try:
                for pi, k in _pool_apply_all(
                    pool,
                    _w_phase1_page,
                    [(a.src, cfg, i) for i in range(npages)],
                    timeout_s=default_timeout_s,
                    page_timeouts=page_timeouts,
                    job_starts=job_starts_arr,
                    cancel=cancel,
                    on_each_complete=_phase1_done,
                ):
                    if k == _PAGE_CONTENT_TOO_LARGE_MARKER:
                        raise PageContentTooLarge()
                    if k is None:
                        skip_pages.add(pi)
                        keys[pi] = []
                    else:
                        keys[pi] = k
            except CadcompPoolSpawnStall as stall:
                _LOG.warning(
                    "Cadcomp pool stalled during phase 1 (%s); finishing in-process.",
                    stall,
                )
                _terminate_cadcomp_pool(owned_pool)
                owned_pool = None
                pool = None
                _cadcomp_fill_keys_inproc(
                    pdf,
                    a.src,
                    cfg,
                    keys,
                    skip_pages,
                    inproc_parse_cache,
                    progress=progress,
                    cancel=cancel,
                    npages=npages,
                    on_each_complete=_phase1_done,
                )
            except Exception:
                _terminate_cadcomp_pool(owned_pool)
                raise
            t_parse = time.time() - t0
            seqs, parts = unitigs(keys)
            del keys
            unit_lens = [[len(parts[u]) for u in seqs[pi]] for pi in range(npages)]
            seg_bytes = [None] * npages  # type: ignore[list-item]
            done = 0

            def _phase2_done() -> None:
                nonlocal done
                done += 1
                _cadcomp_emit_progress(
                    progress,
                    cancel,
                    0.45 + 0.4 * done / max(1, npages),
                    "Compressing linework",
                )

            if pool:
                try:
                    for pi, segs in _pool_apply_all(
                        pool,
                        _w_phase2_page,
                        [
                            (a.src, cfg, i, unit_lens[i])
                            for i in range(npages)
                            if i not in skip_pages
                        ],
                        timeout_s=default_timeout_s,
                        page_timeouts=page_timeouts,
                        job_starts=job_starts_arr,
                        cancel=cancel,
                        on_each_complete=_phase2_done,
                    ):
                        if segs == _PAGE_CONTENT_TOO_LARGE_MARKER:
                            raise PageContentTooLarge()
                        seg_bytes[pi] = segs
                except CadcompPoolSpawnStall as stall:
                    _LOG.warning(
                        "Cadcomp pool stalled during phase 2 (%s); finishing in-process.",
                        stall,
                    )
                    _terminate_cadcomp_pool(owned_pool)
                    owned_pool = None
                    pool = None
                    _cadcomp_fill_seg_bytes_inproc(
                        pdf,
                        a.src,
                        cfg,
                        seg_bytes,
                        unit_lens,
                        skip_pages,
                        inproc_parse_cache,
                        progress=progress,
                        cancel=cancel,
                        npages=npages,
                        on_each_complete=_phase2_done,
                    )
                except Exception:
                    _terminate_cadcomp_pool(owned_pool)
                    raise
            else:
                _cadcomp_fill_seg_bytes_inproc(
                    pdf,
                    a.src,
                    cfg,
                    seg_bytes,
                    unit_lens,
                    skip_pages,
                    inproc_parse_cache,
                    progress=progress,
                    cancel=cancel,
                    npages=npages,
                    on_each_complete=_phase2_done,
                )
        else:
            # workers == 0: in-process only; no per-page wall-clock timeout (cancel only).
            _w_setup(a.src, cfg)
            keys = [None] * npages  # type: ignore[list-item]
            for pi in range(npages):
                _cadcomp_check_cancel(cancel)
                _cadcomp_emit_progress(
                    progress,
                    cancel,
                    0.45 * (pi + 1) / max(1, npages),
                    "Compressing linework",
                )
                try:
                    ins, chunks = _page_instrs(
                        pdf,
                        pi,
                        cfg,
                        src=a.src,
                        parse_cache=inproc_parse_cache,
                    )
                except PageContentTooLarge:
                    raise
                except IndexError:
                    _LOG.warning("Skipping page %s after linework index failure", pi)
                    skip_pages.add(pi)
                    keys[pi] = []
                    continue
                except (
                    PageContentUnreadable,
                    UnicodeDecodeError,
                    pikepdf.PdfError,
                ):
                    skip_pages.add(pi)
                    keys[pi] = []
                    continue
                keys[pi] = _chunk_keys(ins, chunks)
                del ins
            t_parse = time.time() - t0
            seqs, parts = unitigs(keys)
            del keys
            unit_lens = [[len(parts[u]) for u in seqs[pi]] for pi in range(npages)]
            seg_bytes = [None] * npages
            for pi in range(npages):
                _cadcomp_check_cancel(cancel)
                if pi in skip_pages:
                    continue
                _cadcomp_emit_progress(
                    progress,
                    cancel,
                    0.45 + 0.4 * (pi + 1) / max(1, npages),
                    "Compressing linework",
                )
                cached = inproc_parse_cache.pop((a.src, pi))
                if cached is not None:
                    ins, chunks = cached
                else:
                    ins, chunks = _page_instrs(pdf, pi, cfg)
                seg_bytes[pi] = _segments_for_page(
                    ins, chunks, unit_lens[pi], cfg
                )
    except OptimiseCancelled:
        _terminate_cadcomp_pool(owned_pool)
        raise
    except CadcompPageTimeout:
        _terminate_cadcomp_pool(owned_pool)
        raise
    except CadcompPoolSpawnStall:
        _terminate_cadcomp_pool(owned_pool)
        raise
    finally:
        unregister_active_cadcomp_pool(owned_pool)
        if owned_pool is not None and not pool_closed:
            owned_pool.close()
            owned_pool.join()
            pool_closed = True
    _cadcomp_emit_progress(progress, cancel, 0.88, "Compressing linework")
    occ = collections.Counter(
        b for segs in seg_bytes if segs is not None for b in segs
    )
    zex = ThreadPoolExecutor(zthreads) if zthreads > 1 else None
    try:
        zmap = zex.map if zex else map
        cand = [b for b, c in occ.items() if c > 1]
        zc = dict(zip(cand, zmap(z, cand)))
        share = set()
        for b in cand:
            c = occ[b]
            if (c - 1) * len(zc[b]) * 0.85 > a.stream_overhead + c * 8:
                share.add(b)
        plan = []
        uniq = []
        stats = dict(shared_raw=0, unique_raw=0)
        for pi in range(npages):
            if pi in skip_pages or seg_bytes[pi] is None:
                plan.append(None)
                continue
            row = []
            buf = []
            for b in seg_bytes[pi]:
                if b in share:
                    if buf:
                        uniq.append(b"".join(buf))
                        row.append(("u", len(uniq) - 1))
                        stats["unique_raw"] += sum(map(len, buf))
                        buf = []
                    row.append(("s", b))
                else:
                    buf.append(b)
            if buf:
                uniq.append(b"".join(buf))
                row.append(("u", len(uniq) - 1))
                stats["unique_raw"] += sum(map(len, buf))
            plan.append(row)
        uz = list(zmap(z, uniq))
        del uniq
    finally:
        if zex is not None:
            zex.shutdown(wait=True)
    objs = {}; nstreams = 0
    def mk(zdata):
        s = pdf.make_stream(b''); s.write(zdata, filter=FILTER)
        return pdf.make_indirect(s)
    for pi, page in enumerate(pdf.pages):
        if pi in skip_pages or plan[pi] is None:
            continue
        arr = []
        for kind, v in plan[pi]:
            if kind == 'u': arr.append(mk(uz[v])); nstreams += 1
            else:
                if v not in objs: objs[v] = mk(zc[v]); nstreams += 1; stats['shared_raw'] += len(v)
                arr.append(objs[v])
        if not arr:
            continue
        page.obj.Contents = pikepdf.Array(arr) if len(arr) > 1 else arr[0]
    pdf.save(a.dst, object_stream_mode=pikepdf.ObjectStreamMode.generate, recompress_flate=False, fix_metadata_version=False)
    t_chk = time.time()
    chk = pikepdf.open(a.dst)
    for pi, p in enumerate(chk.pages):
        if pi in skip_pages or seg_bytes[pi] is None:
            continue
        _verify_saved_page_streams(p, seg_bytes[pi], pi + 1)
    skipped = len(skip_pages)
    info = dict(
        self_check_s=round(time.time() - t_chk, 1),
        src=a.src,
        dst=a.dst,
        size=os.path.getsize(a.dst),
        MiB=round(os.path.getsize(a.dst) / 2**20, 2),
        shared_segments=len(objs),
        streams=nstreams,
        parse_s=round(t_parse, 1),
        total_s=round(time.time() - t0, 1),
        workers=workers,
        zthreads=zthreads,
        skipped_page_count=skipped,
        **stats,
    )
    return info


# ---------------------------------------------------------------- optional Rust versions
# The Python functions above stay as the reference and the permanent fallback. When the
# dpo_rust extension provides a piece and it is enabled (native.py), the name below runs the
# Rust version; UsePython, any error or a panic runs the Python version instead.
def _rust_dispatch(piece, name, py_fn):
    from . import native

    def fn(*args, **kwargs):
        if not native.enabled(piece):
            return py_fn(*args, **kwargs)
        from . import native_linework

        return native.call(piece, getattr(native_linework, name), py_fn, *args, **kwargs)

    fn.__name__ = py_fn.__name__
    fn.__doc__ = py_fn.__doc__
    fn.python = py_fn  # the reference implementation (tests and fallback)
    return fn


drop_noop_clips = _rust_dispatch("noop", "drop_noop_clips", drop_noop_clips)
dash_dots = _rust_dispatch("dashdots", "dash_dots", dash_dots)
dots_closepath = _rust_dispatch("dots", "dots_closepath", dots_closepath)
cut_points = _rust_dispatch("cuts", "cut_points", cut_points)
_chunk_keys = _rust_dispatch("keys", "chunk_keys", _chunk_keys)
_segments_for_page = _rust_dispatch("segments", "segments_for_page", _segments_for_page)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(
        description="CAD-aware content-stream compressor (standalone CLI).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--preset", choices=("good", "better", "best"), default="good")
    ap.add_argument("--no-elide", action="store_true")
    ap.add_argument("--no-share", action="store_true")
    ap.add_argument("--K", type=int, default=16)
    ap.add_argument("--round", type=int, default=None)
    ap.add_argument("--stream-overhead", type=int, default=150)
    ap.add_argument("--no-keep-qq", action="store_true")
    ap.add_argument("--dashdots", action="store_true")
    ap.add_argument("--grid", type=str, default=None)
    ap.add_argument("--dash-tol", type=float, default=0.005)
    ap.add_argument("--dots", action="store_true")
    args = ap.parse_args()
    print(
        json.dumps(
            run_cadcomp(
                args.src,
                args.dst,
                elide=not args.no_elide,
                share=not args.no_share,
                K=args.K,
                round_=args.round,
                stream_overhead=args.stream_overhead,
                keep_qq=not args.no_keep_qq,
                dashdots=args.dashdots,
                grid=args.grid,
                dash_tol=args.dash_tol,
                dots=args.dots,
                preset=args.preset,
            ),
            indent=None,
        )
    )
