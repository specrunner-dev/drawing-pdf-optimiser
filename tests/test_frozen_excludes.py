"""The Windows build leaves some modules out (see ``excludes`` in the PyInstaller spec).

An encrypted drawing set with XMP metadata used to fail only in that build: the final
save asked pikepdf to update the XMP version, which imports lxml, and lxml is not shipped.
These tests run the real pipeline with every excluded module blocked.
"""
from __future__ import annotations

import ast
import importlib.abc
import sys
from pathlib import Path

import pikepdf
import pytest

from drawing_pdf_optimiser.pdf_access import (
    PdfAccess,
    apply_output_encryption,
    classify_pdf_access,
    encryption_for_output,
)
from drawing_pdf_optimiser.pipeline import optimise

SPEC = Path(__file__).resolve().parents[1] / "packaging" / "drawing_pdf_optimiser.spec"


def _spec_excludes() -> list[str]:
    tree = ast.parse(SPEC.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "excludes" for t in node.targets
        ):
            return list(ast.literal_eval(node.value))
    raise AssertionError("excludes not found in the spec")


class _Blocker(importlib.abc.MetaPathFinder):
    def __init__(self, names: list[str]) -> None:
        self.names = names

    def find_spec(self, fullname, path=None, target=None):
        for n in self.names:
            if fullname == n or fullname.startswith(n + "."):
                raise ImportError(f"{fullname} is not shipped in the Windows build")
        return None


@pytest.fixture
def frozen_excludes_blocked(monkeypatch):
    names = _spec_excludes()
    assert "lxml" in names
    for loaded in list(sys.modules):
        if any(loaded == n or loaded.startswith(n + ".") for n in names):
            monkeypatch.setitem(sys.modules, loaded, None)
    monkeypatch.setattr(sys, "meta_path", [_Blocker(names), *sys.meta_path])
    return names


@pytest.fixture
def locked_pdf_with_xmp(synthetic_vector_pdf, tmp_path) -> Path:
    """Owner-restricted AES-256 PDF whose XMP carries pdf:PDFVersion (as ArchiCAD files do)."""
    plain = tmp_path / "with_xmp.pdf"
    with pikepdf.open(synthetic_vector_pdf) as pdf:
        with pdf.open_metadata() as meta:  # lxml is available here, before blocking
            meta["dc:title"] = "Proposed Apartments"
            meta["pdf:PDFVersion"] = "1.4"
        pdf.save(plain, min_version="1.4")
    locked = tmp_path / "locked_with_xmp.pdf"
    with pikepdf.open(plain) as pdf:
        pdf.save(
            locked,
            encryption=pikepdf.Encryption(
                user="",
                owner="owner-pw",
                R=6,
                allow=pikepdf.Permissions(extract=False, modify_other=False),
            ),
        )
    return locked


def test_encrypting_the_output_does_not_need_lxml(
    locked_pdf_with_xmp, tmp_path, frozen_excludes_blocked
):
    dst = tmp_path / "re-encrypted.pdf"
    with pikepdf.open(locked_pdf_with_xmp) as src:
        enc = encryption_for_output(src)
    apply_output_encryption(str(locked_pdf_with_xmp), str(dst), enc)
    with pikepdf.open(dst) as out:
        assert out.is_encrypted


@pytest.mark.parametrize("skip_checks", [False, True])
def test_optimise_encrypted_pdf_with_xmp_without_excluded_modules(
    locked_pdf_with_xmp, tmp_path, frozen_excludes_blocked, skip_checks
):
    assert classify_pdf_access(locked_pdf_with_xmp) == PdfAccess.PERMISSION_LOCKED
    out = tmp_path / "optimised.pdf"
    r = optimise(
        str(locked_pdf_with_xmp),
        str(out),
        preset="best",
        verify=not skip_checks,
        continue_on_locked=lambda name: True,
    )
    assert r.success or "not smaller" in r.message
    if r.success:
        with pikepdf.open(out) as pdf:
            assert pdf.is_encrypted
            assert not pdf.allow.extract
            assert len(pdf.pages) == 2
