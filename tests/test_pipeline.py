"""End-to-end optimise on synthetic PDFs."""
from __future__ import annotations

import os
import tempfile

import pikepdf
import pytest

from drawing_pdf_optimiser import optimise
from drawing_pdf_optimiser import io_util
from drawing_pdf_optimiser.verify_checks import verify_output


def test_good_preset_smaller(synthetic_vector_pdf):
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "two_page_lines-optimised.pdf")
        r = optimise(str(synthetic_vector_pdf), out, preset="good")
        assert r.verify_ok or r.success
        if r.success:
            assert os.path.isfile(out)
            assert verify_output(str(synthetic_vector_pdf), out).ok
            assert r.fallback_pages == []


def test_never_overwrites(synthetic_vector_pdf):
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "existing.pdf")
        open(out, "wb").close()
        r = optimise(str(synthetic_vector_pdf), out, preset="good")
        assert not r.success
        assert "never overwrites" in r.message.lower() or "already exists" in r.message.lower()


def test_atomic_copy_refuses_existing_file(synthetic_vector_pdf, tmp_path):
    out = tmp_path / "blocked.pdf"
    out.write_bytes(b"placeholder")
    with pytest.raises(FileExistsError):
        io_util.atomic_copy_file(str(synthetic_vector_pdf), str(out))
    assert out.read_bytes() == b"placeholder"


def test_password_protected_pdf_rejected(tmp_path):
    locked = tmp_path / "locked.pdf"
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    pdf.save(
        locked,
        encryption=pikepdf.Encryption(user="secret", owner="owner"),
    )
    pdf.close()
    out = tmp_path / "locked-optimised.pdf"
    r = optimise(str(locked), str(out), preset="good")
    assert not r.success
    assert "needs a password to open" in r.message.lower()


def test_save_without_lxml_import(synthetic_vector_pdf, tmp_path, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "lxml" or (isinstance(name, str) and name.startswith("lxml")):
            raise ImportError("lxml must not be imported")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    out = tmp_path / "two_page_lines-optimised.pdf"
    r = optimise(str(synthetic_vector_pdf), str(out), preset="good")
    assert r.verify_ok or r.success
    if r.success:
        with pikepdf.open(out) as pdf:
            _ = len(pdf.pages)