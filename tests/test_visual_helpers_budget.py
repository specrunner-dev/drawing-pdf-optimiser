"""Visual helper count respects CPU/RAM budget even with DPO_VISUAL_HELPERS."""
from __future__ import annotations

import pytest

import drawing_pdf_optimiser.cad_workers as cw
import drawing_pdf_optimiser.visual_verify as vv


def test_dpo_visual_helpers_cannot_exceed_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DPO_VISUAL_HELPERS", "4")
    monkeypatch.setattr(cw, "available_memory_mb", lambda: 1800)
    monkeypatch.setattr(cw.os, "cpu_count", lambda: 4)
    assert cw.choose_visual_helpers() == 2

    monkeypatch.setattr(cw, "available_memory_mb", lambda: 200)
    assert cw.choose_visual_helpers() == 0


def test_smoke_force_visual_helpers_ignored_outside_shipped_smoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DPO_SMOKE_FORCE_VISUAL_HELPERS", "2")
    monkeypatch.delenv("DPO_SHIPPED_EXE_SMOKE", raising=False)
    monkeypatch.setattr(cw, "available_memory_mb", lambda: 200)
    monkeypatch.setattr(cw.os, "cpu_count", lambda: 2)
    monkeypatch.setattr(vv.sys, "frozen", True, raising=False)
    assert vv.shipped_smoke_force_visual_helpers() is None
    assert vv.resolve_visual_helpers_for_find_failing() == 0


def test_smoke_force_visual_helpers_honoured_in_shipped_smoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DPO_SMOKE_FORCE_VISUAL_HELPERS", "2")
    monkeypatch.setenv("DPO_SHIPPED_EXE_SMOKE", "1")
    monkeypatch.setattr(cw, "available_memory_mb", lambda: 200)
    monkeypatch.setattr(cw.os, "cpu_count", lambda: 2)
    monkeypatch.setattr(vv.sys, "frozen", True, raising=False)
    assert vv.shipped_smoke_force_visual_helpers() == 2
    assert vv.resolve_visual_helpers_for_find_failing() == 2