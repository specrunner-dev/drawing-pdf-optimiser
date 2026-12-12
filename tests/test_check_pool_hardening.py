"""Check-pool hardening: terminate generation, JSON results, labelling."""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import sys
import threading
import time

import pytest

import drawing_pdf_optimiser.cadcomp as cadcomp
import drawing_pdf_optimiser.gui as gui
import drawing_pdf_optimiser.visual_verify as vv
from drawing_pdf_optimiser.errors import OptimiseCancelled
from drawing_pdf_optimiser.visual_verify import PageVisualResult, limits_for_preset


def _valid_payload(_page=1, **over):
    data = {
        "page": _page,
        "ok": True,
        "text_same": True,
        "px_not_explained": 0,
        "max_px_diff": 0,
        "max_disp_mm": 0.0,
        "reason": "",
        "skipped_render": False,
        "text_ink_lost": False,
        "text_ink_partly_checked": False,
        "text_ink_check_failed": False,
    }
    data.update(over)
    return json.dumps(data)


class _FakeAR:
    def __init__(self, payload=None, ready=True):
        self._payload = payload
        self._ready = ready

    def ready(self):
        return self._ready

    def get(self, timeout=None):
        if not self._ready:
            raise AssertionError("get on unfinished result")
        return self._payload


class _FakeProc:
    def __init__(self, exitcode=None):
        self.exitcode = exitcode
        self.pid = 424242
        self.alive = True
        self.killed = False
        self.joined = False

    def is_alive(self):
        return self.alive

    def kill(self):
        self.alive = False
        self.killed = True

    def join(self, timeout=None):
        self.joined = True
        self.alive = False


class _FakePool:
    def __init__(self, payloads=None, procs=None, join_event=None):
        self._pool = list(procs or [])
        self._payloads = payloads or {}
        self._join_event = join_event
        self.terminated = False
        self.closed = False
        self.join_calls = 0

    def apply_async(self, func, args):
        page = args[0][2]
        if page in self._payloads:
            return _FakeAR(self._payloads[page], ready=True)
        return _FakeAR(None, ready=False)

    def close(self):
        self.closed = True

    def terminate(self):
        self.terminated = True
        for proc in self._pool:
            proc.alive = False

    def join(self):
        self.join_calls += 1
        if self._join_event is not None and self.join_calls == 1:
            self._join_event.wait(30)


def _find_with_pool(monkeypatch, pool, pdf, pages=(1, 2), **kwargs):
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 2)
    monkeypatch.setattr(vv, "_new_check_pool", lambda helpers: pool)
    return vv.find_failing_pages(
        str(pdf),
        str(pdf),
        limits_for_preset("best"),
        pages=list(pages),
        compare_sample_text=False,
        **kwargs,
    )


def test_check_page_worker_returns_json_text_round_trip(synthetic_vector_pdf):
    task = (
        str(synthetic_vector_pdf),
        str(synthetic_vector_pdf),
        1,
        limits_for_preset("good"),
        False,
    )
    raw = vv._check_page_worker(task)
    assert isinstance(raw, str)
    data = json.loads(raw)
    assert set(data) == vv._POOL_RESULT_KEYS
    assert data["page"] == 1
    assert data["ok"] is True
    assert data["text_same"] is True
    assert data["reason"] == ""
    json.dumps(data)


def test_pool_payload_valid_values_pass_validation():
    raw = _valid_payload(
        3, ok=False, text_same=False, px_not_explained=7, max_px_diff=9,
        max_disp_mm=1, reason="text differs",
    )
    result = vv._page_result_from_pool_payload(3, raw)
    assert result.page == 3
    assert result.ok is False
    assert result.text_same is False
    assert result.px_not_explained == 7
    assert result.max_px_diff == 9
    assert result.max_disp_mm == 1.0
    assert result.reason == "text differs"
    none_disp = vv._page_result_from_pool_payload(1, _valid_payload(1, max_disp_mm=None))
    assert none_disp.max_disp_mm is None


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        "123",
        "null",
        json.dumps({"page": 1, "ok": True}),
        _valid_payload(1, extra="x"),
        _valid_payload(1, ok="yes"),
        _valid_payload(1, ok=1),
        _valid_payload(2),
        _valid_payload(1, page=True),
        _valid_payload(1, px_not_explained=-1),
        _valid_payload(1, px_not_explained=True),
        _valid_payload(1, px_not_explained=10**9 + 1),
        _valid_payload(1, max_px_diff=1.5),
        _valid_payload(1, max_px_diff=256),
        _valid_payload(1, max_px_diff=-1),
        _valid_payload(1, max_disp_mm="x"),
        _valid_payload(1, max_disp_mm=-0.5),
        _valid_payload(1, reason=123),
        _valid_payload(1, reason="x" * 201),
        _valid_payload(1, reason="a\rb"),
        {"page": 1},
        123,
        None,
        "x" * (vv._MAX_POOL_RESULT_BYTES + 1),
    ],
)
def test_pool_payload_malformed_fails_closed(raw):
    result = vv._page_result_from_pool_payload(1, raw)
    assert result.page == 1
    assert result.ok is False
    assert result.reason == "invalid check result"
    assert result.text_ink_lost is False
    assert result.text_ink_check_failed is False


def test_pool_payload_ok_must_respect_limits():
    good = limits_for_preset("good")
    better = limits_for_preset("better")
    # ok=true while a pixel count exceeds the limit is malformed.
    over_px = _valid_payload(1, px_not_explained=501)
    result = vv._page_result_from_pool_payload(1, over_px, good)
    assert result.ok is False
    assert result.reason == "invalid check result"
    # The same counts with ok=false are a legitimate failed page.
    failed_px = _valid_payload(1, ok=False, px_not_explained=501, reason="render beyond 1 px tolerance")
    assert vv._page_result_from_pool_payload(1, failed_px, good).ok is False
    assert vv._page_result_from_pool_payload(1, failed_px, good).reason == "render beyond 1 px tolerance"
    # At the limit is accepted.
    at_limit = _valid_payload(1, px_not_explained=500)
    assert vv._page_result_from_pool_payload(1, at_limit, good).ok is True
    # Displacement over the limit with ok=true is malformed; the good
    # preset has no displacement limit, so the same payload passes there.
    over_disp = _valid_payload(1, max_disp_mm=3.0)
    assert vv._page_result_from_pool_payload(1, over_disp, better).reason == "invalid check result"
    assert vv._page_result_from_pool_payload(1, over_disp, good).ok is True
    # Without limits, no limit consistency check applies (unit seam).
    assert vv._page_result_from_pool_payload(1, over_px).ok is True


def test_pool_payload_nan_disp_fails_closed():
    raw = _valid_payload(1, max_disp_mm=float("nan"))
    result = vv._page_result_from_pool_payload(1, raw)
    assert result.ok is False
    assert result.reason == "invalid check result"


@pytest.mark.parametrize(
    "over",
    [
        {"text_same": False},
        {"skipped_render": True},
        {"text_ink_lost": True},
        {"text_ink_partly_checked": True},
        {"text_ink_check_failed": True},
        {"reason": "text differs"},
    ],
)
def test_pool_payload_ok_true_contradictions_fail_closed(over):
    # ok=true alongside a failed text, ink, render or reason field is
    # malformed; the page falls back closed as an invalid result.
    result = vv._page_result_from_pool_payload(1, _valid_payload(1, **over))
    assert result.ok is False
    assert result.reason == "invalid check result"
    # The same fields with ok=false are a legitimate failed page.
    failed = vv._page_result_from_pool_payload(
        1, _valid_payload(1, ok=False, **{"reason": "render failed", **over})
    )
    assert failed.ok is False
    assert failed.reason != "invalid check result"


def test_pool_payload_genuine_good_page_still_passes():
    result = vv._page_result_from_pool_payload(1, _valid_payload(1))
    assert result.ok is True
    assert result.reason == ""


def test_malformed_pool_result_fails_only_that_page(
    monkeypatch, synthetic_vector_pdf
):
    pool = _FakePool(payloads={1: _valid_payload(1), 2: "not json"})
    failed, results = _find_with_pool(monkeypatch, pool, synthetic_vector_pdf)
    assert failed == [2]
    by_page = {r.page: r for r in results}
    assert by_page[1].ok is True
    assert by_page[2].ok is False
    assert by_page[2].reason == "invalid check result"
    assert pool.closed


def test_close_join_timeout_falls_back_to_terminate(
    monkeypatch, synthetic_vector_pdf
):
    join_event = threading.Event()
    pool = _FakePool(
        payloads={1: _valid_payload(1), 2: _valid_payload(2)},
        join_event=join_event,
    )
    monkeypatch.setattr(vv, "_CHECK_POOL_CLOSE_JOIN_TIMEOUT_S", 0.3)
    try:
        start = time.monotonic()
        failed, results = _find_with_pool(monkeypatch, pool, synthetic_vector_pdf)
        assert time.monotonic() - start < 10
        assert failed == []
        assert [r.page for r in results] == [1, 2]
        assert pool.terminated
    finally:
        join_event.set()


def test_worker_crashed_uses_exit_codes_on_all_platforms(monkeypatch):
    clean = _FakeProc(exitcode=0)
    running = _FakeProc(exitcode=None)
    crashed = _FakeProc(exitcode=2)
    neg = _FakeProc(exitcode=-11)
    for platform in ("linux", "win32"):
        monkeypatch.setattr(sys, "platform", platform)
        assert vv._pool_worker_crashed([crashed]) is True
        assert vv._pool_worker_crashed([neg]) is True
        assert vv._pool_worker_crashed([clean, running]) is False
        assert vv._tracked_pool_worker_crashed([clean, crashed]) is True
        assert vv._tracked_pool_worker_crashed([clean, running]) is False


def test_timeout_labelling_with_fake_pool(monkeypatch, synthetic_vector_pdf):
    for exitcode, expected in ((None, "page check timed out"), (2, "check worker crashed")):
        proc = _FakeProc(exitcode=exitcode)
        pool = _FakePool(procs=[proc])
        monkeypatch.setattr(vv, "_CHECK_PAGE_DEADLINE_S", 0.6)
        failed, results = _find_with_pool(monkeypatch, pool, synthetic_vector_pdf)
        assert failed == [1, 2]
        assert all(r.reason == expected for r in results), (exitcode, results)
        assert pool.terminated


def test_timed_out_reasons_locked_registry_does_not_block():
    # Simulate a worker that died holding the registry lock mid-write:
    # labelling must finish promptly, failing closed, not wait forever.
    registry = mp.get_context("spawn").Array("q", [424242, 424242])
    lock = registry.get_lock()
    assert lock.acquire(timeout=0)
    outcome: dict = {}

    def label():
        outcome["reasons"] = vv._timed_out_reasons(
            [1, 2], [_FakeProc(exitcode=None)], registry, {1: 0, 2: 1}
        )

    thread = threading.Thread(target=label, daemon=True)
    try:
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert outcome["reasons"] == {
            1: "page check timed out",
            2: "page check timed out",
        }
    finally:
        lock.release()


def test_timed_out_reasons_raw_array_marks_per_page():
    proc = _FakeProc(exitcode=2)
    registry = mp.get_context("spawn").RawArray("q", [424242, 999999])
    reasons = vv._timed_out_reasons([1, 2], [proc], registry, {1: 0, 2: 1})
    assert reasons == {1: "check worker crashed", 2: "page check timed out"}


def test_idle_terminate_does_not_poison_later_pass(monkeypatch, synthetic_vector_pdf):
    before = vv._CHECK_POOL_TERMINATE_GENERATION
    vv.terminate_active_visual_helpers()
    assert vv._CHECK_POOL_TERMINATE_GENERATION == before + 1
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 0)
    failed, results = vv.find_failing_pages(
        str(synthetic_vector_pdf),
        str(synthetic_vector_pdf),
        limits_for_preset("best"),
        pages=[1, 2],
        compare_sample_text=False,
    )
    assert failed == []
    assert all(r.ok for r in results)


def test_terminate_during_process_pool_pass_stops_promptly(
    monkeypatch, synthetic_vector_pdf
):
    pool = _FakePool()
    timer = threading.Timer(0.5, vv.terminate_active_visual_helpers)
    start = time.monotonic()
    timer.start()
    try:
        with pytest.raises(OptimiseCancelled):
            _find_with_pool(monkeypatch, pool, synthetic_vector_pdf)
    finally:
        timer.cancel()
        timer.join(timeout=5)
    assert time.monotonic() - start < 15
    assert pool.terminated
    assert vv._CHECK_POOL is None


def test_terminate_during_thread_rerun_stops_promptly(
    monkeypatch, synthetic_vector_pdf
):
    # Pool creation fails, so every page reruns on threads. The checks
    # are deliberately slow (5 s in a worker thread) and the terminate
    # is fired from inside the first check, so the rerun is always in
    # flight when the terminate lands: deterministic under load, unlike
    # finishing two fast pages first. The polling rerun must stop
    # instead of blocking in as_completed forever.
    def no_pool(helpers):
        raise RuntimeError("no pool")

    monkeypatch.setattr(vv, "_new_check_pool", no_pool)
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 2)
    fired = {"done": False}

    def slow_check(_ref, _cand, page, _limits, compare_sample_text=True):
        if not fired["done"]:
            fired["done"] = True
            threading.Timer(0.3, vv.terminate_active_visual_helpers).start()
        time.sleep(5)
        return PageVisualResult(
            page=page, ok=True, text_same=True, px_not_explained=0,
            max_px_diff=0, max_disp_mm=0.0, reason="",
        )

    monkeypatch.setattr(vv, "check_page_visual", slow_check)
    start = time.monotonic()
    with pytest.raises(OptimiseCancelled):
        vv.find_failing_pages(
            str(synthetic_vector_pdf),
            str(synthetic_vector_pdf),
            limits_for_preset("best"),
            pages=[1, 2, 1, 2, 1, 2],
            compare_sample_text=False,
        )
    assert fired["done"]
    assert time.monotonic() - start < 10


def test_gui_exit_terminates_pools_off_gui_thread(monkeypatch):
    release = threading.Event()
    started = threading.Event()
    seen: dict = {}

    class _Frame:
        _cancel = threading.Event()

    def blocking_visual():
        seen["ident"] = threading.get_ident()
        started.set()
        release.wait(timeout=10)

    monkeypatch.setattr(gui, "terminate_active_cadcomp_pool", lambda: None)
    monkeypatch.setattr(gui, "terminate_active_frozen_worker", lambda: None)
    monkeypatch.setattr(gui, "terminate_active_visual_helpers", blocking_visual)
    old_ui = gui._MAIN_UI
    gui._MAIN_UI = _Frame()  # type: ignore[assignment]
    try:
        start = time.monotonic()
        gui._on_app_exit()
        assert time.monotonic() - start < 1.0
        assert started.wait(timeout=3)
        assert seen["ident"] != threading.get_ident()
    finally:
        release.set()
        gui._MAIN_UI = old_ui


def test_gui_at_exit_joins_pool_shutdown_before_returning(monkeypatch):
    # Final teardown (atexit) must give the background termination a
    # bounded chance to finish instead of exiting mid-termination,
    # while the GUI close path above stays non-blocking.
    release = threading.Event()
    started = threading.Event()
    completed = threading.Event()

    class _Frame:
        _cancel = threading.Event()

    def blocking_visual():
        started.set()
        release.wait(timeout=10)
        completed.set()

    monkeypatch.setattr(gui, "terminate_active_cadcomp_pool", lambda: None)
    monkeypatch.setattr(gui, "terminate_active_frozen_worker", lambda: None)
    monkeypatch.setattr(gui, "terminate_active_visual_helpers", blocking_visual)
    monkeypatch.setattr(gui, "_POOL_SHUTDOWN_THREAD", None)
    old_ui = gui._MAIN_UI
    gui._MAIN_UI = _Frame()  # type: ignore[assignment]
    exit_thread = threading.Thread(target=gui._on_app_exit_at_exit, daemon=True)
    try:
        exit_thread.start()
        assert started.wait(timeout=3)
        # Still inside the bounded join: termination has not completed.
        assert exit_thread.is_alive()
        assert not completed.is_set()
        release.set()
        exit_thread.join(timeout=5)
        assert not exit_thread.is_alive()
        # Termination completed before the atexit handler returned.
        assert completed.is_set()
    finally:
        release.set()
        gui._MAIN_UI = old_ui


def test_gui_at_exit_kills_pools_when_terminate_stuck(monkeypatch):
    # A worker ignoring SIGTERM leaves termination stuck past the bounded
    # join: the atexit path must escalate to kill and still return within
    # its bounds.
    release = threading.Event()
    started = threading.Event()
    killed: list = []

    class _Frame:
        _cancel = threading.Event()

    def blocking_visual():
        started.set()
        release.wait(timeout=10)

    def fake_kill():
        killed.append(True)
        release.set()

    monkeypatch.setattr(gui, "terminate_active_cadcomp_pool", lambda: None)
    monkeypatch.setattr(gui, "terminate_active_frozen_worker", lambda: None)
    monkeypatch.setattr(gui, "terminate_active_visual_helpers", blocking_visual)
    monkeypatch.setattr(gui, "_kill_active_pools", fake_kill)
    monkeypatch.setattr(gui, "_POOL_SHUTDOWN_JOIN_TIMEOUT_S", 0.3)
    monkeypatch.setattr(gui, "_POOL_SHUTDOWN_KILL_JOIN_TIMEOUT_S", 0.5)
    monkeypatch.setattr(gui, "_POOL_SHUTDOWN_THREAD", None)
    old_ui = gui._MAIN_UI
    gui._MAIN_UI = _Frame()  # type: ignore[assignment]
    exit_thread = threading.Thread(target=gui._on_app_exit_at_exit, daemon=True)
    try:
        start = time.monotonic()
        exit_thread.start()
        assert started.wait(timeout=3)
        exit_thread.join(timeout=5)
        assert not exit_thread.is_alive()
        assert time.monotonic() - start < 5
        assert killed == [True]
    finally:
        release.set()
        gui._MAIN_UI = old_ui


def test_kill_active_worker_processes_kills_check_pool_workers(monkeypatch):
    proc = _FakeProc()
    pool = _FakePool(procs=[proc])
    monkeypatch.setattr(vv, "_CHECK_POOL", pool)
    monkeypatch.setattr(vv, "_TERMINATING_CHECK_POOL", None)
    monkeypatch.setattr(vv, "_ACTIVE_FROZEN_WORKER_POOL", None)
    monkeypatch.setattr(vv, "_ACTIVE_FROZEN_WORKER", None)
    vv.kill_active_worker_processes()
    assert proc.killed
    assert proc.joined


def test_kill_active_cadcomp_pool_kills_workers(monkeypatch):
    proc = _FakeProc()
    pool = _FakePool(procs=[proc])
    monkeypatch.setattr(cadcomp, "_ACTIVE_CADCOMP_POOL", pool)
    monkeypatch.setattr(cadcomp, "_TERMINATING_CADCOMP_POOL", None)
    cadcomp.kill_active_cadcomp_pool()
    assert proc.killed
    assert proc.joined


class _SlowJoinProc:
    def __init__(self):
        self.killed = False
        self.join_timeouts: list = []

    def kill(self):
        self.killed = True

    def join(self, timeout=None):
        self.join_timeouts.append(timeout)
        time.sleep(0.15)


def test_kill_processes_bounded_shares_one_deadline():
    # The join budget is one shared deadline for the whole list, so the
    # total kill wait stays within budget however many workers there are.
    procs = [_SlowJoinProc() for _ in range(4)]
    start = time.monotonic()
    vv._kill_processes_bounded(procs, timeout_s=0.5)
    assert time.monotonic() - start < 1.0
    timeouts = [proc.join_timeouts[0] for proc in procs]
    assert all(t is not None and t <= 0.5 for t in timeouts)
    assert timeouts[1] < timeouts[0]
    assert timeouts[-1] < timeouts[0] / 2


def _recycled_label_worker(task):
    _ref, _cand, page, _limits, _compare = task
    if page == 3:
        os._exit(3)
    if page == 4:
        time.sleep(30)
    return _valid_payload(page)


def test_per_page_labels_hold_after_worker_recycling(
    monkeypatch, synthetic_vector_pdf
):
    # maxtasksperchild=1 recycles every worker after one task. Pages 1-2
    # pass on the original workers; page 3 crashes and page 4 hangs, both
    # on replacement workers, which must still receive the page registry
    # through the pool initializer args to label per page correctly.
    monkeypatch.setattr(vv, "_CHECK_POOL_MAXTASKS_PER_CHILD", 1)
    monkeypatch.setattr(vv, "_CHECK_PAGE_WORKER", _recycled_label_worker)
    monkeypatch.setattr(vv, "_CHECK_PAGE_DEADLINE_S", 4.0)
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 2)
    start = time.monotonic()
    failed, results = vv.find_failing_pages(
        str(synthetic_vector_pdf),
        str(synthetic_vector_pdf),
        limits_for_preset("best"),
        pages=[1, 2, 3, 4],
        compare_sample_text=False,
    )
    assert time.monotonic() - start < 60
    assert failed == [3, 4]
    by_page = {r.page: r for r in results}
    assert by_page[1].ok
    assert by_page[2].ok
    assert by_page[3].reason == "check worker crashed"
    assert by_page[4].reason == "page check timed out"
