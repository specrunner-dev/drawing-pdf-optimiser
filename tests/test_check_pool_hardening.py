"""Check-pool hardening: terminate generation, JSON results, labelling."""
from __future__ import annotations

import json
import sys
import threading
import time

import pytest

import drawing_pdf_optimiser.gui as gui
import drawing_pdf_optimiser.visual_verify as vv
from drawing_pdf_optimiser.errors import OptimiseCancelled
from drawing_pdf_optimiser.visual_verify import limits_for_preset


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

    def is_alive(self):
        return self.alive

    def kill(self):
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
        _valid_payload(1, max_px_diff=1.5),
        _valid_payload(1, max_disp_mm="x"),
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


def test_pool_payload_nan_disp_fails_closed():
    raw = _valid_payload(1, max_disp_mm=float("nan"))
    result = vv._page_result_from_pool_payload(1, raw)
    assert result.ok is False
    assert result.reason == "invalid check result"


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
    # Pool creation fails, so every page reruns on threads. A terminate
    # from the progress callback (another thread in the real app) must
    # stop the rerun instead of blocking in as_completed forever.
    def no_pool(helpers):
        raise RuntimeError("no pool")

    monkeypatch.setattr(vv, "_new_check_pool", no_pool)
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 2)
    fired = {"done": False}

    def progress(_frac, _msg):
        if not fired["done"]:
            fired["done"] = True
            vv.terminate_active_visual_helpers()

    start = time.monotonic()
    with pytest.raises(OptimiseCancelled):
        vv.find_failing_pages(
            str(synthetic_vector_pdf),
            str(synthetic_vector_pdf),
            limits_for_preset("best"),
            pages=[1, 2],
            progress=progress,
            compare_sample_text=False,
        )
    assert fired["done"]
    assert time.monotonic() - start < 20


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
