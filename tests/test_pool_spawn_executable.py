"""Cadcomp pool must re-exec the parent PyInstaller bundle on Windows."""
from __future__ import annotations

import pytest

import drawing_pdf_optimiser.cad_workers as cw
import drawing_pdf_optimiser.cadcomp as cadcomp_mod


def test_pool_spawn_executable_matches_parent_frozen_gui(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gui = tmp_path / "DrawingPDFOptimiser" / "DrawingPDFOptimiser.exe"
    spawn = (
        tmp_path
        / "DrawingPDFOptimiserSpawnSmoke"
        / "DrawingPDFOptimiserSpawnSmoke.exe"
    )
    gui.parent.mkdir(parents=True)
    gui.write_bytes(b"x")
    spawn.parent.mkdir(parents=True)
    spawn.write_bytes(b"x")
    monkeypatch.setattr(cadcomp_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(cadcomp_mod.sys, "executable", str(gui), raising=False)
    assert cadcomp_mod._pool_spawn_executable() == str(gui)


@pytest.mark.parametrize("cpus", (4, 8, 16))
def test_cadcomp_uses_pool_on_many_core_hosts(
    monkeypatch: pytest.MonkeyPatch, cpus: int
) -> None:
    monkeypatch.setattr(cw.os, "cpu_count", lambda: cpus)
    monkeypatch.setattr(cw, "available_memory_mb", lambda: 12_000)
    assert cw.choose_cadcomp_workers(mb_per_worker=600) >= 2