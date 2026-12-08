"""Third-party notices stay licence-only; binary hashes live in the provenance doc."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

import drawing_pdf_optimiser.gui as gui

ROOT = Path(__file__).resolve().parents[1]
NOTICES = ROOT / "THIRD-PARTY-NOTICES.md"
PROVENANCE = ROOT / "docs" / "dependency-provenance.md"
WHEEL_SHA256 = "f93d4f5ad439648ba1673f15db3e271cdd08f075c87f43553ffcdde4e634a717"


def test_notices_are_licence_text_only():
    text = NOTICES.read_text(encoding="utf-8")
    assert "Drop-target helper" in text
    assert "https://pypi.org/project/tkinterdnd2/0.7.0/" in text
    assert "https://github.com/Eliav2/tkinterdnd2" in text
    assert "https://github.com/petasis/tkdnd" in text
    assert "2.10.3" in text
    assert "Python wrapper" not in text
    for leak in (
        "files.pythonhosted.org",
        WHEEL_SHA256,
        "libtkdnd",
        "SHA-256",
        "tkdnd-release-test",
        "Squiblydoo",
        "dependency-provenance",
    ):
        assert leak not in text


def test_licences_window_does_not_include_dependency_provenance():
    shown = gui._notices_text()
    assert "Drop-target helper" in shown
    assert WHEEL_SHA256 not in shown
    assert "files.pythonhosted.org" not in shown
    assert "libtkdnd" not in shown
    assert "dependency-provenance" not in shown


def test_provenance_doc_records_tkdnd_windows_dll_hashes():
    tkinterdnd2 = pytest.importorskip("tkinterdnd2")
    text = PROVENANCE.read_text(encoding="utf-8")
    assert "https://pypi.org/project/tkinterdnd2/0.7.0/" in text
    assert "https://github.com/Eliav2/tkinterdnd2" in text
    assert "https://github.com/petasis/tkdnd" in text
    assert WHEEL_SHA256 in text
    assert "2.10.3" in text
    assert "Licences... opens only THIRD-PARTY-NOTICES.md" in text
    root = Path(tkinterdnd2.__file__).resolve().parent / "tkdnd"
    dlls = sorted(root.glob("win-*/libtkdnd2.10.3.dll"))
    assert dlls, "expected Windows tkdnd DLLs in the installed package"
    for dll in dlls:
        digest = hashlib.sha256(dll.read_bytes()).hexdigest()
        assert digest in text, f"missing SHA-256 for {dll.parent.name}/{dll.name}"
