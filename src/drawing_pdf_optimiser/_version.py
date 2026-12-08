"""Application version (single source: pyproject.toml [project].version)."""
from __future__ import annotations

from pathlib import Path

_UNKNOWN_VERSION = "0+unknown"


def _read_pyproject_version() -> str:
    import tomllib

    root = Path(__file__).resolve().parents[2]
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    version = data.get("project", {}).get("version")
    if not isinstance(version, str) or not version:
        raise RuntimeError("pyproject.toml is missing [project].version")
    return version


def _built_version() -> str | None:
    try:
        from . import _build_version
    except Exception:
        return None
    raw = getattr(_build_version, "__version__", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _resolve_version() -> str:
    try:
        from importlib.metadata import version

        return version("drawing-pdf-optimiser")
    except Exception:
        pass
    built = _built_version()
    if built is not None:
        return built
    try:
        return _read_pyproject_version()
    except Exception:
        return _UNKNOWN_VERSION


__version__ = _resolve_version()