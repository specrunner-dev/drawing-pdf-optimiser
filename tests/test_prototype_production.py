"""Production tests for dash_dots, ppi scan, locks, and pool skips."""
from __future__ import annotations

import random
import secrets
from decimal import Decimal

import pikepdf
import pytest

from drawing_pdf_optimiser import cadcomp
from drawing_pdf_optimiser.cadcomp import _dot_block, dash_dots
from drawing_pdf_optimiser.content_limits import largest_page_decompressed_mib
from drawing_pdf_optimiser import pdf_access
from drawing_pdf_optimiser.pdf_access import PdfAccess, classify_pdf_access
from drawing_pdf_optimiser.pipeline import optimise
from drawing_pdf_optimiser.ppi import placed_min_ppi_by_objnum
def _dash_dots_legacy(ins, tol=0.005, min_run=6, max_period=8):
    """Reference implementation from main (quadratic dot collection)."""
    out = []
    i = 0
    n = len(ins)
    while i < n:
        d0 = _dot_block(ins, i)
        if not d0:
            out.append(ins[i])
            i += 1
            continue
        pts = [(d0[0], d0[1])]
        ends = [d0[3]]
        j = d0[3]
        while len(pts) < 2000:
            d = _dot_block(ins, j)
            if not d or d[2] != d0[2]:
                break
            pts.append((d[0], d[1]))
            ends.append(d[3])
            j = d[3]
        best = None
        m = len(pts)
        if len(pts) >= min_run:
            import math

            x0, y0 = pts[0]
            dx, dy = pts[1][0] - x0, pts[1][1] - y0
            L = math.hypot(dx, dy)
            if L > 0:
                ux, uy = dx / L, dy / L
                t = [0.0]
                m = 1
                for x, y in pts[1:]:
                    tt = (x - x0) * ux + (y - y0) * uy
                    off = -(x - x0) * uy + (y - y0) * ux
                    if abs(off) > tol or tt <= t[-1] + 1e-6:
                        break
                    t.append(tt)
                    m += 1
                gaps = [t[k + 1] - t[k] for k in range(len(t) - 1)]
                for p in range(1, max_period + 1):
                    if len(gaps) < 2 * p:
                        break
                    pat = [sum(gaps[k::p]) / len(gaps[k::p]) for k in range(p)]
                    ok = 1
                    pos = 0.0
                    for k, g in enumerate(gaps):
                        pos += pat[k % p]
                        if abs(pos - t[k + 1]) > tol:
                            break
                        ok = k + 2
                    if ok >= min_run and (best is None or ok > best[0]):
                        best = (ok, pat)
                    if best and best[0] == len(t):
                        break
        if best:
            cnt, pat = best
            tl = sum(pat[k % len(pat)] for k in range(cnt - 1))
            ext = 0.05 * min(pat)
            x1 = x0 + ux * (tl + ext)
            y1 = y0 + uy * (tl + ext)
            f = lambda v: cadcomp.fmt_num(Decimal(repr(round(v, 4))))  # noqa: E731
            out.append(("q", "q"))
            for line in d0[2]:
                out.append((line, line.split()[-1]))
            out.append(("[" + " ".join("0 " + f(g) for g in pat) + "] 0 d", "d"))
            out.append((f"{f(x0)} {f(y0)} m", "m"))
            out.append((f"{f(x1)} {f(y1)} l", "l"))
            out.append(("S", "S"))
            out.append(("Q", "Q"))
            i = ends[cnt - 1]
            continue
        skip = len(pts) if len(pts) < min_run else max(1, m - 1)
        out.extend(ins[i : ends[skip - 1]])
        i = ends[skip - 1]
    return out


def _random_dot_stipple(rng: random.Random, n_dots: int) -> list:
    """Synthetic q...Q dot strokes along a noisy line."""
    ins: list = []
    x = 10.0
    y = 20.0
    for _ in range(n_dots):
        ins.append(("q", "q"))
        ins.append(("1 0 0 RG", "RG"))
        ins.append((cadcomp.fmt_num(x) + " " + cadcomp.fmt_num(y) + " m", "m"))
        ins.append((cadcomp.fmt_num(x) + " " + cadcomp.fmt_num(y) + " l", "l"))
        ins.append(("S", "S"))
        ins.append(("Q", "Q"))
        x += rng.uniform(0.8, 1.4)
        y += rng.uniform(-0.002, 0.002)
    ins.append(("0.5 w", "w"))
    ins.append(("100 100 m", "m"))
    return ins


def test_dash_dots_matches_legacy_on_random():
    rng = random.Random(0)
    for n_dots in (3, 8, 20, 60, 400):
        ins = _random_dot_stipple(rng, n_dots)
        assert dash_dots(list(ins)) == _dash_dots_legacy(list(ins))


def test_dash_dots_content_ends_on_dot():
    """Single trailing dot block must not raise IndexError."""
    ins = [("0.5 w", "w"), ("q", "q"), ("1 G", "G")]
    ins.extend(
        [
            ("10 20 m", "m"),
            ("10 20 l", "l"),
            ("S", "S"),
            ("Q", "Q"),
        ]
    )
    assert dash_dots(ins) == ins


def test_ppi_finds_image_after_many_commands(tmp_path):
    ops = b"q Q " * 55_000
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    from PIL import Image
    import io

    pil = Image.new("RGB", (400, 300), color=(40, 90, 140))
    buf = io.BytesIO()
    pil.save(buf, format="JPEG", quality=90)
    img = pikepdf.Stream(pdf, buf.getvalue())
    img.Type = pikepdf.Name.XObject
    img.Subtype = pikepdf.Name.Image
    img.Width, img.Height = 400, 300
    img.ColorSpace = pikepdf.Name.DeviceRGB
    img.BitsPerComponent = 8
    img.Filter = pikepdf.Name.DCTDecode
    img = pdf.make_indirect(img)
    page.obj.Resources = pikepdf.Dictionary(
        {"/XObject": pikepdf.Dictionary({"/Im0": img})}
    )
    tail = b" q 72 0 0 72 20 20 cm /Im0 Do Q\n"
    page.obj.Contents = pdf.make_stream(ops + tail)
    src = tmp_path / "late_image.pdf"
    pdf.save(src)
    pdf.close()
    with pikepdf.open(src) as opened:
        found = placed_min_ppi_by_objnum(opened)
    assert found, "expected a placed image after many noop operators"
    assert 200 <= min(found.values()) <= 305


def test_largest_page_budget_uses_max_of_estimate_and_probe(tmp_path):
    import zlib

    from drawing_pdf_optimiser.content_limits import page_decompressed_content_bytes

    pdf = pikepdf.new()
    page = pdf.add_blank_page()
    tiny = zlib.compress(b"0.5 w\n")
    stream = pdf.make_stream(tiny)
    stream.Filter = pikepdf.Name.FlateDecode
    stream["/DL"] = 50_000_000
    page.obj.Contents = stream
    path = tmp_path / "dl.pdf"
    pdf.save(path)
    pdf.close()
    with pikepdf.open(path) as opened:
        mib = largest_page_decompressed_mib(opened)
        probe = len(page_decompressed_content_bytes(opened.pages[0]))
    assert mib is not None
    assert mib * 1024 * 1024 >= probe


def test_page_cap_env_clamped(monkeypatch):
    monkeypatch.setenv(
        "DPO_MAX_DECOMPRESSED_PAGE_CONTENT_BYTES", str(200 * 1024 * 1024)
    )
    from drawing_pdf_optimiser.content_limits import _default_max_page_bytes

    assert _default_max_page_bytes() == 96 * 1024 * 1024


def _make_permission_locked(path, *, modify_other: bool = False):
    perms = pikepdf.Permissions(modify_other=modify_other)
    enc = pikepdf.Encryption(
        user="",
        owner=secrets.token_urlsafe(24),
        R=6,
        allow=perms,
        aes=True,
    )
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    pdf.save(path, encryption=enc)
    pdf.close()


def test_open_password_skipped(tmp_path):
    path = tmp_path / "secret.pdf"
    pdf = pikepdf.new()
    pdf.add_blank_page()
    pdf.save(path, encryption=pikepdf.Encryption(user="secret", owner="owner"))
    pdf.close()
    out = tmp_path / "secret-optimised.pdf"
    r = optimise(str(path), str(out), preset="good")
    assert not r.success
    assert "needs a password to open" in r.message
    assert not out.exists()


def test_locked_pdf_skipped_by_default(tmp_path):
    path = tmp_path / "locked.pdf"
    _make_permission_locked(path)
    out = tmp_path / "locked-optimised.pdf"
    r = optimise(str(path), str(out), preset="good")
    assert not r.success
    assert "Skipped." in r.message
    assert "locked for editing" in r.message
    assert not out.exists()


def test_encrypted_file_always_needs_continue_prompt(tmp_path):
    path = tmp_path / "encrypted.pdf"
    perms = pikepdf.Permissions(modify_other=True, modify_form=True)
    enc = pikepdf.Encryption(
        user="",
        owner=secrets.token_urlsafe(24),
        R=6,
        allow=perms,
        aes=True,
    )
    pdf = pikepdf.new()
    pdf.add_blank_page()
    pdf.save(path, encryption=enc)
    pdf.close()
    assert classify_pdf_access(path) == PdfAccess.PERMISSION_LOCKED


def test_encrypt_metadata_false_preserved_on_output(synthetic_vector_pdf, tmp_path):
    path = tmp_path / "no_meta_encrypt.pdf"
    perms = pikepdf.Permissions(modify_other=False)
    enc = pikepdf.Encryption(
        user="",
        owner=secrets.token_urlsafe(24),
        R=6,
        allow=perms,
        aes=True,
        metadata=False,
    )
    with pikepdf.open(synthetic_vector_pdf) as src:
        src.save(path, encryption=enc)
    out = tmp_path / "no_meta_encrypt-optimised.pdf"
    r = optimise(str(path), str(out), preset="good", continue_on_locked=lambda _n: True)
    assert r.success
    with pikepdf.open(out) as pdf:
        trailer_enc = pdf.trailer.get("/Encrypt", None)
        assert trailer_enc is not None
        assert trailer_enc.get("/EncryptMetadata", True) is False
    with pikepdf.open(path) as src:
        assert pdf_access._source_encrypt_metadata(src) is False


def test_locked_pdf_continue_keeps_permissions(synthetic_vector_pdf, tmp_path):
    path = tmp_path / "locked.pdf"
    perms = pikepdf.Permissions(
        modify_other=False,
        modify_form=False,
        extract=False,
        print_lowres=True,
        print_highres=True,
    )
    enc = pikepdf.Encryption(
        user="",
        owner=secrets.token_urlsafe(24),
        R=6,
        allow=perms,
        aes=True,
        metadata=False,
    )
    with pikepdf.open(synthetic_vector_pdf) as src:
        src.save(path, encryption=enc)
    out = tmp_path / "locked-optimised.pdf"
    r = optimise(str(path), str(out), preset="good", continue_on_locked=lambda _n: True)
    assert r.success
    with pikepdf.open(out) as pdf:
        assert pdf.is_encrypted
        assert pdf.allow == perms
        assert pdf.encryption.R == 6
        assert pdf.encryption.bits == 256
    with pikepdf.open(out, password="") as _opened:
        pass


def test_skipped_page_count_in_result(synthetic_vector_pdf, tmp_path, monkeypatch):
    import drawing_pdf_optimiser.cadcomp as cadcomp_mod

    orig = cadcomp_mod._page_instrs

    def _fail_page2(pdf, pi, cfg, **kw):
        if pi == 1:
            raise IndexError("simulated")
        return orig(pdf, pi, cfg, **kw)

    monkeypatch.setattr(cadcomp_mod, "_page_instrs", _fail_page2)
    monkeypatch.setattr(cadcomp_mod, "choose_cadcomp_workers", lambda **_: 0)
    out = tmp_path / "out.pdf"
    stats = cadcomp_mod.run_cadcomp(str(synthetic_vector_pdf), str(out))
    assert stats.get("skipped_page_count") == 1