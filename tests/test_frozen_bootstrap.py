"""The spawn-smoke exe must not fall through to the GUI entry point."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_bootstrap():
    path = ROOT / "packaging" / "frozen_bootstrap.py"
    spec = importlib.util.spec_from_file_location("dpo_frozen_bootstrap", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_spawn_smoke_executable_detected(monkeypatch):
    module = _load_bootstrap()
    monkeypatch.setattr(
        sys, "executable", r"C:\dist\DrawingPDFOptimiserSpawnSmoke.exe"
    )
    assert module._is_spawn_smoke_executable() is True
    monkeypatch.setattr(sys, "executable", r"C:\dist\DrawingPDFOptimiser.exe")
    assert module._is_spawn_smoke_executable() is False
