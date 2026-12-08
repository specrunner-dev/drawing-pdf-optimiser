"""Parity tests: Rust linework steps (noop, dashdots, dots, cuts, keys, segments) vs Python.

Skipped when the extension is not installed, unless DPO_REQUIRE_RUST=1 (CI sets it)."""
from __future__ import annotations

import os
import random
import re
from decimal import Decimal
from pathlib import Path

import pikepdf
import pytest

from drawing_pdf_optimiser import cadcomp as C
from drawing_pdf_optimiser import fastparse as F
from drawing_pdf_optimiser import native

if native.ext is None:
    if os.environ.get("DPO_REQUIRE_RUST") == "1":
        raise RuntimeError("DPO_REQUIRE_RUST=1 but the dpo_rust extension did not import")
    pytest.skip("dpo_rust extension not installed", allow_module_level=True)

from drawing_pdf_optimiser import native_linework as R  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
PY = {n: getattr(C, n).python for n in
      ("drop_noop_clips", "dash_dots", "dots_closepath", "cut_points", "_chunk_keys", "_segments_for_page")}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("DPO_RUST", raising=False)
    monkeypatch.delenv("DPO_RUST_PIECES", raising=False)
    for name in ("GRID", "KEEP_QQ", "DASH_SAFE"):
        monkeypatch.setattr(C, name, getattr(C, name))
    native._reset_for_tests()
    yield
    native._reset_for_tests()


def _try(fn, *a, **k):
    try:
        return ("ok", fn(*a, **k))
    except Exception as e:  # compare exceptions too
        return ("err", type(e).__name__)


def _chunks(ins, cuts):
    cs = [0] + cuts + [len(ins)]
    return [(cs[i], cs[i + 1]) for i in range(len(cs) - 1) if cs[i + 1] > cs[i]]


def _check_steps(ins, bad, tag):
    """Every linework step on one instruction list, Python vs Rust (direct, no fallback)."""
    for dash_safe in (False, True):
        C.DASH_SAFE = dash_safe
        for keep in (True, False):
            C.KEEP_QQ = keep
            x = PY["drop_noop_clips"](ins)
            if x != R.drop_noop_clips(ins):
                bad.append((tag, "noop"))
            for K in (4, 16):
                cx = PY["cut_points"](x, K)
                if cx != R.cut_points(x, K):
                    bad.append((tag, "cuts"))
                ch = _chunks(x, cx)
                if PY["_chunk_keys"](x, ch) != R.chunk_keys(x, ch):
                    bad.append((tag, "keys"))
                for ul in ([1] * len(ch), ([2] + [1] * (len(ch) - 2)) if len(ch) >= 2 else [1] * len(ch),
                           [len(ch)] if ch else []):
                    for el in (True, False):
                        cfg = {"elide": el}
                        if _try(PY["_segments_for_page"], x, ch, ul, cfg) != _try(R.segments_for_page, x, ch, ul, cfg):
                            bad.append((tag, "segments"))
            if PY["dots_closepath"](x) != R.dots_closepath(x):
                bad.append((tag, "dots"))
            for tol in (0.005, 0.01):
                if PY["dash_dots"](list(x), tol=tol) != R.dash_dots(list(x), tol=tol):
                    bad.append((tag, "dashdots"))


def test_linework_fuzz_from_parsed_streams():
    from test_native_parse import _FakePage, _gen  # same generator as the parse tests

    rng = random.Random(5)
    _, rinstr = _gen(rng)
    pdf = pikepdf.new()
    bad: list = []
    n = 0
    for case in range(800):
        data = rng.choice(["\n", " ", "\r\n"]).join(rinstr() for _ in range(rng.randint(1, 40))).encode("latin1")
        page = _FakePage(pdf, data)
        for grid, rnd in ((None, None), ("0.02", 6)):
            C.GRID = Decimal(grid) if grid else None
            r = _try(F._parse_page_fast_py, page, rnd)
            if r[0] != "ok":
                continue
            n += 1
            _check_steps(r[1], bad, case)
    assert n > 1000
    assert not bad, bad[:5]


def _dot(x, y, w):
    return [("q", "q"), (f"{w} w", "w"), ("1 J", "J"), (f"{x} {y} m", "m"), (f"{x} {y} l", "l"), ("S", "S"), ("Q", "Q")]


def test_dash_dots_fuzz():
    rng = random.Random(9)
    bad = []
    changed = 0
    for case in range(3000):
        ins = []
        x, y = rng.choice([0, 10.5]), rng.choice([0, 3.25])
        for _ in range(rng.randint(0, 80)):
            if rng.random() < 0.05:
                ins += [("0 0 m", "m"), ("1 1 l", "l"), ("S", "S")]
                continue
            w = 0.3 if rng.random() < 0.9 else 0.5
            if rng.random() < 0.05:
                x, y = round(rng.uniform(-50, 50), 2), round(rng.uniform(0, 50), 2)
            step = rng.choice([0.5, 0.5, 0.5, 1.0, 0.0, 0.25, 0.5 + rng.uniform(-0.004, 0.004), rng.uniform(0, 2)])
            ang = 0 if case % 3 else rng.choice([0, 1, 0.37])
            x = round(x + step, rng.choice([3, 4, 6]))
            y = round(y + step * ang + (rng.choice([0, 0, 0.003, 0.05]) if rng.random() < 0.1 else 0), rng.choice([3, 4, 6]))
            ins += _dot(x, y, w)
        ins.append(("0 g", "g"))
        for tol in (0.005, 0.01):
            want = PY["dash_dots"](list(ins), tol=tol)
            changed += want != ins
            if want != R.dash_dots(list(ins), tol=tol):
                bad.append((case, tol))
    assert not bad, bad[:5]
    assert changed > 100  # the fuzz really produces dash runs


@pytest.mark.parametrize("name", sorted(p.name for p in FIXTURES.glob("*.pdf")))
def test_linework_fixtures_match_python(name):
    bad: list = []
    with pikepdf.open(FIXTURES / name) as pdf:
        for i, page in enumerate(pdf.pages):
            for grid, rnd in ((None, None), ("0.01", 6)):
                C.GRID = Decimal(grid) if grid else None
                r = _try(F._parse_page_fast_py, page, rnd)
                if r[0] == "ok":
                    _check_steps(r[1], bad, (name, i))
    assert not bad, bad[:5]


def _cad_pdf(path: Path, seed: int) -> None:
    """A small drawing-like PDF: dotted lines, repeated strokes, q/Q blocks, text, dashes."""
    rng = random.Random(seed)
    pdf = pikepdf.new()
    common = b"q 0.25 w 0 0 1 RG 10 10 m 300 10 l S Q\n"
    for p in range(4):
        parts = [b"1 0 0 1 0 0 cm\n", common]
        for d in range(rng.randint(10, 40)):
            x, y = 50 + d * 0.5, 100 + p
            parts.append(f"q 0.3 w 1 J {x:.3f} {y:.3f} m {x:.3f} {y:.3f} l S Q\n".encode())
        for _ in range(30):
            a, b = rng.uniform(0, 500), rng.uniform(0, 700)
            parts.append(f"q {rng.choice([0.13, 0.25, 0.5])} w [3 1] 0 d {a:.4f} {b:.4f} m {a + 20:.4f} {b + 5:.4f} l S Q\n".encode())
        parts.append(b"BT /F1 9 Tf 20 20 Td (SHEET A-10" + str(p).encode() + b") Tj ET\n")
        parts.append(b"0 0 m 10 0 l 10 10 l h W n q 1 g 0 0 5 5 re f Q\n")
        page = pdf.add_blank_page(page_size=(612, 792))
        page.obj.Contents = pdf.make_stream(b"".join(parts) * 3)
    pdf.save(path)


@pytest.mark.parametrize("preset_args", [
    dict(dashdots=False, dots=True, grid=None, round_=None),
    dict(dashdots=True, dots=True, grid="0.01", round_=6),
    dict(dashdots=True, dots=True, grid="0.02", round_=6),
])
def test_cadcomp_output_byte_identical(tmp_path, monkeypatch, preset_args):
    src = tmp_path / "in.pdf"
    _cad_pdf(src, 1)
    outs = {}
    for flag in ("0", "1"):
        monkeypatch.setenv("DPO_RUST", flag)
        dst = tmp_path / f"out{flag}.pdf"
        C.run_cadcomp(str(src), str(dst), preset="best", **preset_args)
        outs[flag] = re.sub(rb"/ID\s*\[<[0-9a-fA-F]+><[0-9a-fA-F]+>\]", b"/ID []", dst.read_bytes())
    assert outs["0"] == outs["1"]


def test_linework_panic_falls_back_to_python(monkeypatch):
    def boom(*_a, **_k):
        native.ext.panic_for_tests()

    monkeypatch.setattr(native.ext, "drop_noop_clips", boom)
    ins = [("q", "q"), ("0 0 m", "m"), ("W", "W"), ("n", "n"), ("Q", "Q"), ("1 1 m", "m"), ("S", "S")]
    assert C.drop_noop_clips(ins) == PY["drop_noop_clips"](ins)
    assert native.FALLBACKS["noop:panic"] == 1
    assert not native.enabled("noop")
    assert native.enabled("dashdots")  # only the piece that panicked is turned off


def test_linework_flag_off_uses_python(monkeypatch):
    monkeypatch.setenv("DPO_RUST_PIECES", "scan,parse")
    called = []
    monkeypatch.setattr(R, "dash_dots", lambda *a, **k: called.append(1))
    ins = [("q", "q"), ("Q", "Q")]
    assert C.dash_dots(ins) == PY["dash_dots"](ins)
    assert not called
