"""Parity tests: Rust parse step (dpo_rust.tokenize behind fastparse.parse_page_fast) vs Python.

Skipped when the extension is not installed, unless DPO_REQUIRE_RUST=1 (CI sets it)."""
from __future__ import annotations

import os
import random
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

from drawing_pdf_optimiser import native_parse  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
GRIDS = ((None, None), ("0.02", 6), ("0.01", 6), ("0.05", 6), ("0.025", 6), (None, 3))


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("DPO_RUST", raising=False)
    monkeypatch.delenv("DPO_RUST_PIECES", raising=False)
    monkeypatch.setattr(C, "GRID", C.GRID)
    native._reset_for_tests()
    yield
    native._reset_for_tests()


class _FakePage:  # parse_page_fast only reads page.obj["/Contents"]
    def __init__(self, pdf, data: bytes):
        self.obj = pdf.make_indirect(
            pikepdf.Dictionary(Type=pikepdf.Name.Page, Contents=pdf.make_stream(data)))


def _run(fn, page, rnd):
    try:
        return ("ok", fn(page, rnd))
    except Exception as e:  # compare exceptions too
        return ("err", type(e).__name__)


def _gen(rng: random.Random):
    def rnum(big=False):
        if not big and rng.random() < 0.97:
            ip = str(rng.randint(0, 2000)) if rng.random() < 0.9 else ""
            fp = "".join(rng.choice("0123456789") for _ in range(rng.choice([0, 1, 2, 3, 4, 6, 9])))
            if rng.random() < 0.3:
                return rng.choice(["", "-"]) + ip if ip else "0"
            return rng.choice(["", "-", "+"]) + ip + "." + (fp or ("" if ip else "5"))
        sign = rng.choice(["", "", "-", "+"])
        if rng.random() < 0.3:
            return sign + str(rng.randint(0, 10 ** rng.randint(0, 8)))
        ip = "".join(rng.choice("0123456789") for _ in range(rng.choice([0, 1, 1, 2, 3, 5, 12, 26, 30])))
        fp = "".join(rng.choice("0123456789") for _ in range(rng.choice([0, 1, 2, 3, 4, 6, 9, 20, 30, 41])))
        if not ip and not fp:
            fp = "5"
        if rng.random() < 0.2:
            fp += "0" * rng.randint(1, 5)
        if rng.random() < 0.1:
            ip = "0" * rng.randint(1, 4) + ip
        return sign + ip + "." + fp

    ops = ["m", "l", "c", "re", "w", "RG", "rg", "cm", "S", "f", "q", "Q", "Tj", "TJ", "BT", "ET",
           "Do", "h", "W", "n", "d", "gs", "true", "null", "Td", "'", '"', "BDC", "EMC"]

    def rinstr():
        k = rng.random()
        if k < 0.75:
            ws = rng.choice([" "] * 40 + ["\n", "\t", "  ", "\r\n", "\x0c", "\x00"])
            return ws.join([rnum() for _ in range(rng.randint(0, 6))] + [rng.choice(ops)])
        if k < 0.85:
            return "/" + rng.choice(["GS0", "F1", "Im3", "P#20Q"]) + " " + rng.choice(["gs", "Do", "cs", "CS"])
        if k < 0.9:
            return "(" + rng.choice(["hi", "a\\)b", "n(es)t", "\\\\", ""]) + ") Tj"
        if k < 0.93:
            return "[" + " ".join(rng.choice(["(x)", "-120", "3.5", "<41>"]) for _ in range(3)) + "] TJ"
        if k < 0.95:
            return "<</MCID 3>> BDC"
        if k < 0.952:
            return rng.choice(["1.2.3 l", "5(", "%c\n", "BI /W 1 ID x EI", "1e5 2 m", "..5 w", "- 1 w", "x\x0by m"])
        return rng.choice(["0 0 m", "1 1 l", "S"])

    return rnum, rinstr


def test_parse_fuzz_matches_python():
    rng = random.Random(7)
    _, rinstr = _gen(rng)
    pdf = pikepdf.new()
    bad = []
    for case in range(1500):
        data = rng.choice(["\n", " ", "\r\n"]).join(rinstr() for _ in range(rng.randint(1, 40))).encode("latin1")
        page = _FakePage(pdf, data)
        for grid, rnd in GRIDS:
            C.GRID = Decimal(grid) if grid else None
            a = _run(F._parse_page_fast_py, page, rnd)
            b = _run(lambda p, r: native.call("parse", native_parse.parse_page_fast, F._parse_page_fast_py, p, r), page, rnd)
            if a != b:
                bad.append((case, grid, rnd, data[:120]))
    assert not bad, bad[:3]
    # the Rust tokeniser handled most cases itself (not just the fallback)
    assert native.FALLBACKS["parse:use_python"] < 1500 * len(GRIDS) // 2


def test_number_formatting_matches_fmt_num():
    rng = random.Random(3)
    rnum, _ = _gen(rng)
    bad = []
    for _ in range(20000):
        t = rnum(True).encode()
        for grid in ("0.02", "0.01", "0.05"):
            C.GRID = Decimal(grid)
            try:
                st, out, _, _ = native.ext.tokenize(t + b" m", 6, grid, native_parse._slow)
                if st != 0:
                    continue
                got = out[0][0]
            except Exception as e:
                got = type(e).__name__
            try:
                s = t.decode()
                want = (C.fmt_num(Decimal(s), 6) if "." in s else str(int(s))) + " m"
            except Exception as e:
                want = type(e).__name__
            if got != want:
                bad.append((t, grid, got, want))
    assert not bad, bad[:3]


@pytest.mark.parametrize("name", sorted(p.name for p in FIXTURES.glob("*.pdf")))
@pytest.mark.parametrize("grid,rnd", GRIDS)
def test_parse_fixtures_match_python(name, grid, rnd):
    C.GRID = Decimal(grid) if grid else None
    with pikepdf.open(FIXTURES / name) as pdf:
        for page in pdf.pages:
            assert _run(native_parse.parse_page_fast, page, rnd) == _run(F._parse_page_fast_py, page, rnd)
            assert _run(F.parse_page_fast, page, rnd) == _run(F._parse_page_fast_py, page, rnd)


def test_parse_panic_falls_back_to_python(monkeypatch):
    def boom(*_a):
        native.ext.panic_for_tests()

    monkeypatch.setattr(native.ext, "tokenize", boom)
    with pikepdf.open(FIXTURES / "two_page_lines.pdf") as pdf:
        page = pdf.pages[0]
        assert F.parse_page_fast(page, 6) == F._parse_page_fast_py(page, 6)
    assert native.FALLBACKS["parse:panic"] == 1
    assert not native.enabled("parse")


def test_parse_flag_off_uses_python(monkeypatch):
    monkeypatch.setenv("DPO_RUST_PIECES", "scan")
    called = []
    monkeypatch.setattr(native_parse, "parse_page_fast", lambda *a: called.append(1))
    with pikepdf.open(FIXTURES / "two_page_lines.pdf") as pdf:
        F.parse_page_fast(pdf.pages[0], 6)
    assert not called
