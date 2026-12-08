"""Parity tests: Rust image-position scanner (dpo_rust.ppi_scan) vs the Python walk.

Skipped when the extension is not installed, unless DPO_REQUIRE_RUST=1 (CI sets it)."""
from __future__ import annotations

import os
import random
from pathlib import Path

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name

from drawing_pdf_optimiser import native, ppi

if native.ext is None:
    if os.environ.get("DPO_REQUIRE_RUST") == "1":
        raise RuntimeError("DPO_REQUIRE_RUST=1 but the dpo_rust extension did not import")
    pytest.skip("dpo_rust extension not installed", allow_module_level=True)

from drawing_pdf_optimiser import native_ppi  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("DPO_RUST", raising=False)
    monkeypatch.delenv("DPO_RUST_PIECES", raising=False)
    native._reset_for_tests()
    yield
    native._reset_for_tests()


def _run(fn, pdf):
    try:
        return ("ok", fn(pdf))
    except Exception as e:  # compare exceptions too
        return ("err", type(e).__name__)


def _fuzz_pdf(rng: random.Random, case: int) -> pikepdf.Pdf:
    def num():
        return rng.choice([
            str(rng.randint(-50, 300)), f"{rng.uniform(-3, 3):.{rng.randint(0, 6)}f}", ".5", "-.25",
            "1.", "+2", "0", "007", "1.000000000000000000001",
            "12345678901234567890" if case % 5 == 0 else "3",
        ])

    def content(names):
        out = []
        for _ in range(rng.randint(1, 60)):
            r = rng.random()
            if r < 0.15: out.append("q")
            elif r < 0.27: out.append("Q")
            elif r < 0.45: out.append(" ".join(num() for _ in range(rng.choice([6, 6, 6, 5, 7]))) + " cm")
            elif r < 0.62: out.append("/" + rng.choice(names) + " Do")
            elif r < 0.66: out.append("Do")
            elif r < 0.72: out.append("0 0 m 10 10 l S")
            elif r < 0.75: out.append("(Do cm q) Tj")
            elif r < 0.77: out.append("[(a) -5 (b)] TJ")
            elif r < 0.79: out.append("/P <</MCID 0>> BDC")
            elif r < 0.80: out.append("/F1 12 Tf")
            elif r < 0.81 and case % 4 == 0:
                out.append(rng.choice([
                    "% comment Do\n", "BI /W 1 /H 1 /BPC 8 /CS /G ID x EI", "/A#20B Do",
                    "1 0 0 1 0 0 foo cm", "true 1 0 0 1 0 cm", "<41> Tj", "1.2.3 w",
                    "1e3 0 0 1 0 0 cm", "{ }", ")",
                ]))
            else: out.append(rng.choice(["1 w", "0 g", "f", "n", "W n"]))
        return rng.choice(["\n", " ", "\r\n"]).join(out).encode("latin1")

    pdf = pikepdf.new()
    names = ["Im1", "Im2", "Fm1", "Fm2", "Missing"]
    xo = Dictionary()
    for nm in ("Im1", "Im2"):
        xo[Name("/" + nm)] = pdf.make_stream(
            b"\x00" * 4, Type=Name.XObject, Subtype=Name.Image, Width=rng.randint(1, 4000),
            Height=rng.randint(1, 3000), BitsPerComponent=8, ColorSpace=Name.DeviceGray)
    forms = []
    for nm in ("Fm1", "Fm2"):
        f = pdf.make_stream(content(names), Type=Name.XObject, Subtype=Name.Form, BBox=[0, 0, 100, 100])
        if rng.random() < 0.5:
            f.Matrix = Array([float(v) if "." in (v := num()) else 1 for _ in range(6)])
        forms.append((nm, f))
    for nm, f in forms:
        xo[Name("/" + nm)] = f
    for _, f in forms:  # shared resources allow form recursion
        f.Resources = Dictionary(XObject=xo)
    for _ in range(rng.randint(1, 3)):
        pdf.pages.append(pikepdf.Page(Dictionary(
            Type=Name.Page, MediaBox=[0, 0, 600, 400],
            Contents=pdf.make_stream(content(names)), Resources=Dictionary(XObject=xo))))
    return pdf


def test_scan_fuzz_matches_python(monkeypatch):
    rng = random.Random(11)
    scanned = [0]
    real = native.ext.ppi_scan

    def counting(*a):
        r = real(*a)
        scanned[0] += r is not None
        return r

    monkeypatch.setattr(native.ext, "ppi_scan", counting)
    bad = []
    for case in range(400):
        pdf = _fuzz_pdf(rng, case)
        for caps in ((8_000_000, 500_000), (rng.randint(1, 40), rng.randint(1, 20))):
            monkeypatch.setattr(ppi, "_TOP_LEVEL_MAX_WALK_OPS", caps[0])
            monkeypatch.setattr(ppi, "_MAX_FORM_VISITS", caps[1])
            a = _run(ppi._placed_min_ppi_by_objnum_py, pdf)
            b = _run(native_ppi.placed_min_ppi_by_objnum, pdf)
            if a != b:
                bad.append((case, caps, a, b))
    assert not bad, bad[:3]
    assert scanned[0] > 1000  # the Rust scanner really ran, not just the fallback


@pytest.mark.parametrize("name", sorted(p.name for p in FIXTURES.glob("*.pdf")))
def test_scan_fixtures_match_python(name):
    with pikepdf.open(FIXTURES / name) as pdf:
        assert native_ppi.placed_min_ppi_by_objnum(pdf) == ppi._placed_min_ppi_by_objnum_py(pdf)
        assert ppi.placed_min_ppi_by_objnum(pdf) == ppi._placed_min_ppi_by_objnum_py(pdf)


def test_scan_panic_falls_back_to_python(monkeypatch):
    def boom(*_a):
        native.ext.panic_for_tests()

    monkeypatch.setattr(native.ext, "ppi_scan", boom)
    with pikepdf.open(FIXTURES / "high_ppi_image.pdf") as pdf:
        want = ppi._placed_min_ppi_by_objnum_py(pdf)
        assert ppi.placed_min_ppi_by_objnum(pdf) == want
    assert native.FALLBACKS["scan:panic"] == 1
    assert not native.enabled("scan")  # turned off for the rest of the run


def test_scan_flag_off_uses_python(monkeypatch):
    monkeypatch.setenv("DPO_RUST", "0")
    called = []
    monkeypatch.setattr(native_ppi, "placed_min_ppi_by_objnum", lambda pdf: called.append(1))
    with pikepdf.open(FIXTURES / "high_ppi_image.pdf") as pdf:
        ppi.placed_min_ppi_by_objnum(pdf)
    assert not called
    monkeypatch.setenv("DPO_RUST", "1")
    monkeypatch.setenv("DPO_RUST_PIECES", "parse")
    assert not native.enabled("scan")


def _content_with_nesting(openers: bytes, closers: bytes, depth: int) -> bytes:
    # Nesting sits in unused operands, then a real Do, so the Python walk can finish too.
    return openers * depth + closers * depth + b" q /Im1 Do Q"


def _pdf_with_contents(body: bytes) -> pikepdf.Pdf:
    pdf = pikepdf.new()
    xo = Dictionary()
    xo[Name("/Im1")] = pdf.make_stream(
        b"\x00" * 4, Type=Name.XObject, Subtype=Name.Image, Width=10,
        Height=10, BitsPerComponent=8, ColorSpace=Name.DeviceGray)
    pdf.pages.append(pikepdf.Page(Dictionary(
        Type=Name.Page, MediaBox=[0, 0, 100, 100],
        Contents=pdf.make_stream(body), Resources=Dictionary(XObject=xo))))
    return pdf


@pytest.mark.parametrize("openers,closers", [(b"[", b"]"), (b"<<", b">>")])
def test_nested_containers_under_cap_use_rust(openers, closers):
    buf = _content_with_nesting(openers, closers, 10)
    assert native.ext.ppi_scan(buf, (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)) is not None
    pdf = _pdf_with_contents(buf)
    assert native_ppi.placed_min_ppi_by_objnum(pdf) == ppi._placed_min_ppi_by_objnum_py(pdf)
    assert ppi.placed_min_ppi_by_objnum(pdf) == ppi._placed_min_ppi_by_objnum_py(pdf)


@pytest.mark.parametrize("openers,closers", [(b"[", b"]"), (b"<<", b">>")])
def test_deep_nested_containers_fall_back_without_crash(openers, closers):
    # Just over the Rust cap: ppi_scan must return None (Python takes over), not overflow.
    over = 300
    buf = _content_with_nesting(openers, closers, over)
    assert native.ext.ppi_scan(buf, (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)) is None
    pdf = _pdf_with_contents(buf)
    assert ppi.placed_min_ppi_by_objnum(pdf) == ppi._placed_min_ppi_by_objnum_py(pdf)

    # Pathological depth must not crash the process (the walker is a loop and returns None past the cap).
    huge = _content_with_nesting(openers, closers, 20_000)
    assert native.ext.ppi_scan(huge, (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)) is None
