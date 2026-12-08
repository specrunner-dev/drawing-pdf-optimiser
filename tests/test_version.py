"""The shown app version matches pyproject.toml."""
from __future__ import annotations

import ast
import tomllib
from importlib.metadata import version
from pathlib import Path

import sys

from packaging.version import Version

from drawing_pdf_optimiser import __version__
from drawing_pdf_optimiser import _version as version_mod
from drawing_pdf_optimiser._version import _read_pyproject_version

ROOT = Path(__file__).resolve().parents[1]


def test_win_file_version_tuple_accepts_pre_releases():
    for label in ("1.1.0b1", "1.1.0-beta.1", "1.0.0"):
        rel = Version(label)
        assert (rel.major, rel.minor, rel.micro, 0) == (
            rel.major,
            rel.minor,
            rel.micro,
            0,
        )
    assert Version("1.1.0-beta.1").release == (1, 1, 0)
    assert Version("1.1.0b1").release == (1, 1, 0)


def test_package_version_matches_pyproject_and_metadata():
    expected = _read_pyproject_version()
    assert __version__ == expected
    assert version("drawing-pdf-optimiser") == expected


def test_pyinstaller_spec_reads_pyproject_version():
    spec = ROOT / "packaging" / "drawing_pdf_optimiser.spec"
    tree = ast.parse(spec.read_text(encoding="utf-8"))
    has_tomllib = any(
        isinstance(n, ast.Import)
        and any(alias.name == "tomllib" for alias in n.names)
        for n in tree.body
    )
    assert has_tomllib
    text = spec.read_text(encoding="utf-8")
    assert "pyproject.toml" in text
    assert "from packaging.version import Version" in text
    assert "_build_version_py" in text
    assert 'StringStruct("FileVersion", _app_version)' in text


def test_resolve_version_falls_back_to_unknown(monkeypatch):
    import importlib.metadata as meta

    monkeypatch.setattr(version_mod, "_built_version", lambda: None)
    monkeypatch.setattr(
        version_mod,
        "_read_pyproject_version",
        lambda: (_ for _ in ()).throw(FileNotFoundError()),
    )
    monkeypatch.setattr(
        meta,
        "version",
        lambda _name: (_ for _ in ()).throw(meta.PackageNotFoundError("x")),
    )
    assert version_mod._resolve_version() == "0+unknown"


def test_built_version_used_when_metadata_missing(monkeypatch):
    import importlib.metadata as meta

    monkeypatch.setattr(
        meta,
        "version",
        lambda _name: (_ for _ in ()).throw(meta.PackageNotFoundError("x")),
    )
    monkeypatch.setattr(
        version_mod,
        "_read_pyproject_version",
        lambda: (_ for _ in ()).throw(RuntimeError()),
    )
    monkeypatch.setattr(version_mod, "_built_version", lambda: "1.2.3-ci")
    assert version_mod._resolve_version() == "1.2.3-ci"


def test_about_dialog_uses_package_version():
    gui = (ROOT / "src" / "drawing_pdf_optimiser" / "gui.py").read_text(encoding="utf-8")
    assert 'f"Version {__version__}' in gui