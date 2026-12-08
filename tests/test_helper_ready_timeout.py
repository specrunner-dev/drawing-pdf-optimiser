"""A frozen PDFium helper that never signals READY must not hang the run, and Cancel works."""
from __future__ import annotations

import subprocess
import sys
import threading
import time

import pytest

from drawing_pdf_optimiser import visual_verify as vv
from drawing_pdf_optimiser.errors import OptimiseCancelled

_REAL_POPEN = subprocess.Popen


def _fake_helper(monkeypatch, code: str) -> list[subprocess.Popen]:
    """Make _spawn start `python -c code` instead of the frozen exe."""
    started: list[subprocess.Popen] = []

    def popen(args, **kwargs):
        # Only the helper spawn (`[sys.executable]`) is faked. Patching vv.subprocess.Popen
        # patches subprocess.Popen everywhere, so other calls (taskkill on Windows) pass through.
        if list(args) != [sys.executable]:
            return _REAL_POPEN(args, **kwargs)
        p = _REAL_POPEN([sys.executable, "-c", code], **kwargs)
        started.append(p)
        return p

    monkeypatch.setattr(vv.subprocess, "Popen", popen)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    return started


SILENT = "import time; time.sleep(60)"
READY = "import sys, time; sys.stdout.write('READY pid=4242\\n'); sys.stdout.flush(); time.sleep(60)"
EXITS = "import sys; sys.exit(0)"


def _assert_dead(p: subprocess.Popen) -> None:
    deadline = time.monotonic() + 10
    while p.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert p.poll() is not None, "helper should have been killed"


def test_silent_helper_times_out(monkeypatch):
    started = _fake_helper(monkeypatch, SILENT)
    monkeypatch.setattr(vv, "_HELPER_READY_TIMEOUT_S", 0.5)
    w = vv._FrozenJobWorker()
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="did not become ready within"):
        w.ensure_ready()
    assert time.monotonic() - t0 < 5
    _assert_dead(started[0])
    w.close()


def test_cancel_stops_wait_for_ready(monkeypatch):
    started = _fake_helper(monkeypatch, SILENT)
    monkeypatch.setattr(vv, "_HELPER_READY_TIMEOUT_S", 60.0)
    t0 = time.monotonic()
    w = vv._FrozenJobWorker()
    with pytest.raises(OptimiseCancelled):
        w.ensure_ready(cancel=lambda: time.monotonic() - t0 > 0.3)
    assert time.monotonic() - t0 < 5
    _assert_dead(started[0])
    w.close()


def test_pool_start_honours_cancel(monkeypatch):
    started = _fake_helper(monkeypatch, SILENT)
    monkeypatch.setattr(vv, "_HELPER_READY_TIMEOUT_S", 60.0)
    t0 = time.monotonic()
    with pytest.raises(OptimiseCancelled):
        with vv.frozen_visual_workers_pool(2, cancel=lambda: time.monotonic() - t0 > 0.3):
            pytest.fail("pool must not start")
    assert time.monotonic() - t0 < 5
    for p in started:
        _assert_dead(p)


def test_serial_session_honours_cancel(monkeypatch):
    started = _fake_helper(monkeypatch, SILENT)
    monkeypatch.setattr(vv, "_HELPER_READY_TIMEOUT_S", 60.0)
    t0 = time.monotonic()
    with pytest.raises(OptimiseCancelled):
        with vv.frozen_visual_worker_session(cancel=lambda: time.monotonic() - t0 > 0.3):
            pytest.fail("session must not start")
    assert time.monotonic() - t0 < 5
    for p in started:
        _assert_dead(p)


def test_close_from_another_thread_stops_wait(monkeypatch):
    started = _fake_helper(monkeypatch, SILENT)
    monkeypatch.setattr(vv, "_HELPER_READY_TIMEOUT_S", 60.0)
    w = vv._FrozenJobWorker()
    threading.Timer(0.3, w.close).start()  # e.g. app exit: terminate_active_frozen_worker
    t0 = time.monotonic()
    with pytest.raises(RuntimeError):
        w.ensure_ready()
    assert time.monotonic() - t0 < 5
    _assert_dead(started[0])


def test_ready_helper_still_starts(monkeypatch):
    started = _fake_helper(monkeypatch, READY)
    w = vv._FrozenJobWorker()
    w.ensure_ready()
    assert w.child_pid == 4242
    w.close()
    _assert_dead(started[0])


def test_helper_that_exits_without_ready_fails_fast(monkeypatch):
    _fake_helper(monkeypatch, EXITS)
    monkeypatch.setattr(vv, "_HELPER_READY_TIMEOUT_S", 60.0)
    w = vv._FrozenJobWorker()
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="did not become ready"):
        w.ensure_ready()
    assert time.monotonic() - t0 < 5
    w.close()


def test_run_job_spawn_honours_cancel(monkeypatch):
    started = _fake_helper(monkeypatch, SILENT)
    monkeypatch.setattr(vv, "_HELPER_READY_TIMEOUT_S", 60.0)
    t0 = time.monotonic()
    w = vv._FrozenJobWorker()
    w._cancel = lambda: time.monotonic() - t0 > 0.3
    with pytest.raises(OptimiseCancelled):
        w.run_job("text_all", "x.pdf", 0, dpi=None, timeout_s=5)
    assert time.monotonic() - t0 < 5
    for proc in started:
        _assert_dead(proc)
    w.close()


def test_text_check_session_honours_cancel(monkeypatch, tmp_path):
    from drawing_pdf_optimiser import verify_checks as vc

    started = _fake_helper(monkeypatch, SILENT)
    monkeypatch.setattr(vv, "_HELPER_READY_TIMEOUT_S", 60.0)
    t0 = time.monotonic()
    with pytest.raises(OptimiseCancelled):
        vc.pages_with_text_diff(
            str(tmp_path / "a.pdf"),
            str(tmp_path / "b.pdf"),
            cancel=lambda: time.monotonic() - t0 > 0.3,
        )
    assert time.monotonic() - t0 < 5
    for proc in started:
        _assert_dead(proc)


def test_parallel_text_start_honours_cancel(monkeypatch):
    from drawing_pdf_optimiser import verify_checks as vc

    started = _fake_helper(monkeypatch, SILENT)
    monkeypatch.setattr(vv, "_HELPER_READY_TIMEOUT_S", 60.0)
    t0 = time.monotonic()
    with pytest.raises(OptimiseCancelled):
        vc.pages_with_text_diff(
            "a.pdf",
            "b.pdf",
            cancel=lambda: time.monotonic() - t0 > 0.3,
        )
    assert time.monotonic() - t0 < 5
    for proc in started:
        _assert_dead(proc)

