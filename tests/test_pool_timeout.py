"""Cadcomp pool page timeout uses worker start, not submit."""
from __future__ import annotations

from multiprocessing import Array

import pytest

import drawing_pdf_optimiser.cadcomp as cadcomp_mod
from drawing_pdf_optimiser.errors import CadcompPageTimeout, CadcompPoolSpawnStall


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

    with pytest.raises(CadcompPoolSpawnStall):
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


def test_pool_apply_many_pages_no_false_stall_with_windowed_submit(monkeypatch):
    """24 pages / 2 workers / 0.4s each must not trip a 4s stall limit (security repro)."""
    t = {"v": 0.0}
    workers = 2
    page_duration = 0.4
    n_pages = 24
    monkeypatch.setattr(cadcomp_mod, "_POOL_SPAWN_STALL_S", 4.0)
    monkeypatch.setattr(cadcomp_mod.time, "monotonic", lambda: t["v"])

    job_starts = Array("d", [cadcomp_mod._JOB_START_UNSET] * n_pages)
    queued: list = []
    active: list = []
    results: dict = {}

    class _AR:
        def __init__(self, pi: int) -> None:
            self.pi = pi
            self._ready = False

        def ready(self) -> bool:
            return self._ready

        def get(self, timeout: float = 0):
            return results[self.pi]

    def _tick(dt: float) -> None:
        t["v"] += dt
        still_active = []
        for finish_at, ar, pi in active:
            if t["v"] >= finish_at:
                ar._ready = True
                results[pi] = (pi, f"done-{pi}")
                job_starts[pi] = cadcomp_mod._JOB_START_UNSET
            else:
                still_active.append((finish_at, ar, pi))
        active[:] = still_active
        while len(active) < workers and queued:
            ar, pi = queued.pop(0)
            job_starts[pi] = t["v"]
            active.append((t["v"] + page_duration, ar, pi))

    def _sleep(delta: float) -> None:
        _tick(delta)

    monkeypatch.setattr(cadcomp_mod.time, "sleep", _sleep)

    class _Pool:
        def apply_async(self, func, args):
            pi = args[0][2]
            ar = _AR(pi)
            queued.append((ar, pi))
            _tick(0)
            return ar

    tasks = [("src", {}, i) for i in range(n_pages)]
    out = list(
        cadcomp_mod._pool_apply_all(
            _Pool(),
            None,
            tasks,
            timeout_s=300.0,
            page_timeouts=[300.0] * n_pages,
            job_starts=job_starts,
            cancel=None,
            on_each_complete=None,
        )
    )
    assert len(out) == n_pages
    assert t["v"] < 20.0


def test_pool_apply_long_running_pages_no_spawn_stall(monkeypatch):
    """Started workers on long pages must not trip spawn stall (security repro)."""
    t = {"v": 0.0}
    page_duration = 6.0
    n_pages = 2
    monkeypatch.setattr(cadcomp_mod, "_POOL_SPAWN_STALL_S", 3.0)
    monkeypatch.setattr(cadcomp_mod.time, "monotonic", lambda: t["v"])

    job_starts = Array("d", [cadcomp_mod._JOB_START_UNSET] * n_pages)
    queued: list = []
    active: list = []
    results: dict = {}

    class _AR:
        def __init__(self, pi: int) -> None:
            self.pi = pi
            self._ready = False

        def ready(self) -> bool:
            return self._ready

        def get(self, timeout: float = 0):
            return results[self.pi]

    def _tick(dt: float) -> None:
        t["v"] += dt
        still_active = []
        for finish_at, ar, pi in active:
            if t["v"] >= finish_at:
                ar._ready = True
                results[pi] = (pi, [])
                job_starts[pi] = cadcomp_mod._JOB_START_UNSET
            else:
                still_active.append((finish_at, ar, pi))
        active[:] = still_active
        while len(active) < n_pages and queued:
            ar, pi = queued.pop(0)
            job_starts[pi] = t["v"]
            active.append((t["v"] + page_duration, ar, pi))

    monkeypatch.setattr(cadcomp_mod.time, "sleep", _tick)

    class _Pool:
        def apply_async(self, func, args):
            pi = args[0][2]
            ar = _AR(pi)
            queued.append((ar, pi))
            _tick(0)
            return ar

    tasks = [("src", {}, i) for i in range(n_pages)]
    out = list(
        cadcomp_mod._pool_apply_all(
            _Pool(),
            None,
            tasks,
            timeout_s=60.0,
            page_timeouts=[60.0, 60.0],
            job_starts=job_starts,
            cancel=None,
            on_each_complete=None,
        )
    )
    assert len(out) == n_pages
    assert t["v"] >= page_duration
    assert t["v"] < page_duration + 2.0


def test_pool_apply_unstarted_task_stalls_after_other_pages_finish(monkeypatch):
    """4 pages / 2 workers: one never marks started after others have (security repro)."""
    t = {"v": 0.0}
    workers = 2
    stall_limit = 3.0
    page_timeout = 5.0
    zombie_pi = 1
    n_pages = 4
    monkeypatch.setattr(cadcomp_mod, "_POOL_SPAWN_STALL_S", stall_limit)
    monkeypatch.setattr(cadcomp_mod.time, "monotonic", lambda: t["v"])

    job_starts = Array("d", [cadcomp_mod._JOB_START_UNSET] * n_pages)
    queued: list = []
    active: list = []
    results: dict = {}

    class _AR:
        def __init__(self, pi: int) -> None:
            self.pi = pi
            self._ready = False

        def ready(self) -> bool:
            return self._ready

        def get(self, timeout: float = 0):
            return results[self.pi]

    def _tick(dt: float) -> None:
        t["v"] += dt
        still_active = []
        for finish_at, ar, pi in active:
            if pi == zombie_pi:
                still_active.append((finish_at, ar, pi))
                continue
            if t["v"] >= finish_at:
                ar._ready = True
                results[pi] = (pi, f"done-{pi}")
                job_starts[pi] = cadcomp_mod._JOB_START_UNSET
            else:
                still_active.append((finish_at, ar, pi))
        active[:] = still_active
        while len(active) < workers and queued:
            ar, pi = queued.pop(0)
            if pi != zombie_pi:
                job_starts[pi] = t["v"]
                active.append((t["v"] + 0.2, ar, pi))
            else:
                active.append((t["v"] + 9999.0, ar, pi))

    def _sleep(delta: float) -> None:
        _tick(delta)

    monkeypatch.setattr(cadcomp_mod.time, "sleep", _sleep)

    class _Pool:
        def apply_async(self, func, args):
            pi = args[0][2]
            ar = _AR(pi)
            queued.append((ar, pi))
            _tick(0)
            return ar

    tasks = [("src", {}, i) for i in range(n_pages)]
    with pytest.raises(CadcompPoolSpawnStall) as exc:
        list(
            cadcomp_mod._pool_apply_all(
                _Pool(),
                None,
                tasks,
                timeout_s=page_timeout,
                page_timeouts=[page_timeout] * n_pages,
                job_starts=job_starts,
                cancel=None,
                on_each_complete=None,
            )
        )
    assert "had not started" in str(exc.value).lower()
    assert t["v"] < 45.0


def test_pool_apply_dead_worker_stalls(monkeypatch):
    t = {"v": 0.0}
    monkeypatch.setattr(cadcomp_mod.time, "monotonic", lambda: t["v"])
    monkeypatch.setattr(cadcomp_mod.time, "sleep", lambda dt: t.__setitem__("v", t["v"] + dt))

    job_starts = Array("d", [cadcomp_mod._JOB_START_UNSET])

    class _DeadProc:
        def is_alive(self) -> bool:
            return False

    class _AR:
        def ready(self) -> bool:
            return False

        def get(self, timeout: float = 0):
            return (0, [])

    class _Pool:
        _pool = [_DeadProc()]

        def apply_async(self, func, args):
            job_starts[0] = t["v"]
            return _AR()

    with pytest.raises(CadcompPoolSpawnStall) as exc:
        list(
            cadcomp_mod._pool_apply_all(
                _Pool(),
                None,
                [("src", {}, 0)],
                timeout_s=50.0,
                page_timeouts=[50.0],
                job_starts=job_starts,
                cancel=None,
                on_each_complete=None,
            )
        )
    assert "exited unexpectedly" in str(exc.value).lower()


def test_cadcomp_pool_stall_falls_back_in_process(
    monkeypatch, synthetic_vector_pdf, tmp_path
):
    import drawing_pdf_optimiser.cad_workers as cw

    monkeypatch.setattr(cw, "choose_cadcomp_workers", lambda **_: 2)
    phase = {"n": 0}

    real_pool_apply = cadcomp_mod._pool_apply_all

    def _pool_apply_or_stall(pool, func, tasks, **kwargs):
        phase["n"] += 1
        if phase["n"] == 1:
            raise CadcompPoolSpawnStall("unit-test stall")
        return real_pool_apply(pool, func, tasks, **kwargs)

    monkeypatch.setattr(cadcomp_mod, "_pool_apply_all", _pool_apply_or_stall)
    out = tmp_path / "cad.pdf"
    stats = cadcomp_mod.run_cadcomp(str(synthetic_vector_pdf), str(out))
    assert out.is_file()
    assert stats.get("size", 0) > 0