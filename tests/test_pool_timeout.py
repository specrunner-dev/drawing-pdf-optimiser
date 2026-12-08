"""Cadcomp pool page timeout uses worker start, not submit."""
from __future__ import annotations

from multiprocessing import Array

import pytest

import drawing_pdf_optimiser.cadcomp as cadcomp_mod
from drawing_pdf_optimiser.errors import CadcompPageTimeout


def test_task_page_timeout_uses_per_page_limits():
    limits = [100.0, 200.0, 300.0]
    assert cadcomp_mod._task_page_timeout_s(("a", {}, 1), limits, 50.0) == 200.0
    assert cadcomp_mod._task_page_timeout_s(("a", {}, 9), limits, 50.0) == 50.0


def test_pool_apply_timeout_measures_worker_runtime(monkeypatch):
    monkeypatch.setattr(cadcomp_mod.time, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(cadcomp_mod.time, "sleep", lambda _: None)

    job_starts = {0: 900.0}
    cfg = {"job_starts": job_starts}
    tasks = [("src", cfg, 0)]

    class _AR:
        def ready(self) -> bool:
            return False

        def get(self, timeout: float = 0):
            return (0, [])

    class _Pool:
        def apply_async(self, func, args):
            return _AR()

    with pytest.raises(CadcompPageTimeout):
        list(
            cadcomp_mod._pool_apply_all(
                _Pool(),
                None,
                tasks,
                timeout_s=50.0,
                page_timeouts=[50.0],
                cancel=None,
                on_each_complete=None,
            )
        )


def test_pool_apply_spawn_stall(monkeypatch):
    t = {"v": 0.0}

    def _mono() -> float:
        return t["v"]

    def _sleep(delta: float) -> None:
        t["v"] += delta

    monkeypatch.setattr(cadcomp_mod.time, "monotonic", _mono)
    monkeypatch.setattr(cadcomp_mod.time, "sleep", _sleep)
    monkeypatch.setattr(cadcomp_mod, "_POOL_SPAWN_STALL_S", 5.0)

    job_starts = Array("d", [cadcomp_mod._JOB_START_UNSET])
    tasks = [("src", {}, 0)]

    class _AR:
        def ready(self) -> bool:
            return False

        def get(self, timeout: float = 0):
            return (0, [])

    class _Pool:
        def apply_async(self, func, args):
            return _AR()

    with pytest.raises(CadcompPageTimeout):
        list(
            cadcomp_mod._pool_apply_all(
                _Pool(),
                None,
                tasks,
                timeout_s=50.0,
                page_timeouts=[50.0],
                job_starts=job_starts,
                cancel=None,
                on_each_complete=None,
            )
        )