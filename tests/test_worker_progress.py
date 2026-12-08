"""Long-lived PDFium worker, progress reporting, and cancel."""
from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pytest

from drawing_pdf_optimiser import optimise
from drawing_pdf_optimiser.errors import OptimiseCancelled, user_message
from drawing_pdf_optimiser import visual_verify as vv
from drawing_pdf_optimiser.visual_verify import (
    _FrozenJobWorker,
    clear_page_size_cache,
    find_failing_pages,
    limits_for_preset,
)


class _FakeFrozenWorker:
    def __init__(self) -> None:
        self.jobs = 0

    def run_job(self, job, pdf_path, page_index, *, dpi, timeout_s):
        self.jobs += 1
        if job == "render":
            return np.zeros((8, 8), dtype=np.uint8)
        return "text"

    def close(self) -> None:
        pass


def test_frozen_worker_session_started_once_per_visual_pass(
    monkeypatch, synthetic_vector_pdf
):
    session_starts = 0
    fake = _FakeFrozenWorker()

    @contextmanager
    def one_session(cancel=None):
        nonlocal session_starts
        session_starts += 1
        vv._ACTIVE_FROZEN_WORKER = fake
        try:
            yield fake
        finally:
            vv._ACTIVE_FROZEN_WORKER = None

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(vv, "frozen_visual_worker_session", one_session)
    monkeypatch.setattr(vv, "choose_visual_helpers", lambda **_: 1)
    monkeypatch.delenv("DPO_INPROCESS_RENDER", raising=False)
    find_failing_pages(
        str(synthetic_vector_pdf),
        str(synthetic_vector_pdf),
        limits_for_preset("good"),
        pages=[1, 2, 3, 4],
    )
    assert session_starts == 1
    assert fake.jobs >= 8


@pytest.mark.needs_spawn
def test_worker_timeout_respawns(monkeypatch, synthetic_vector_pdf):
    worker = _FrozenJobWorker()
    calls = {"n": 0}

    def flaky_job(self, job, pdf_path, page_index, *, dpi, timeout_s):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("PDFium job timed out")
        return np.zeros((8, 8), dtype=np.uint8) if job == "render" else "x"

    monkeypatch.setattr(_FrozenJobWorker, "run_job", flaky_job)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    vv._ACTIVE_FROZEN_WORKER = worker
    try:
        r = vv.render_grey_safe(str(synthetic_vector_pdf), 0, 100)
        assert r is None
        r2 = vv.render_grey_safe(str(synthetic_vector_pdf), 0, 100)
        assert r2 is not None
        assert calls["n"] >= 2
    finally:
        vv._ACTIVE_FROZEN_WORKER = None
        worker.close()


def test_progress_callback_monotonic(synthetic_vector_pdf, tmp_path: Path):
    out = tmp_path / "out.pdf"
    points: list[float] = []

    def on_progress(frac: float, _step: str) -> None:
        points.append(frac)

    r = optimise(
        str(synthetic_vector_pdf),
        str(out),
        preset="good",
        progress=on_progress,
    )
    assert r.success or r.verify_ok
    assert points
    assert all(
        round(points[i], 6) <= round(points[i + 1], 6) for i in range(len(points) - 1)
    )
    assert abs(points[-1] - 1.0) < 0.01


def test_cancel_mid_run_leaves_no_output(synthetic_vector_pdf, tmp_path: Path):
    out = tmp_path / "two_page_lines-optimised.pdf"
    cancel_after: list[bool] = [False]

    def progress(_frac: float, step: str) -> None:
        if "Checking page" in step and "2" in step:
            cancel_after[0] = True

    def cancel() -> bool:
        return cancel_after[0]

    r = optimise(
        str(synthetic_vector_pdf),
        str(out),
        preset="good",
        progress=progress,
        cancel=cancel,
    )
    assert not r.success
    assert r.details.get("cancelled") is True
    assert not out.exists()
    assert (
        r.message
        == "Cancelled. The original was not changed, and no output file was written."
    )


def test_page_size_cache_single_open(monkeypatch, synthetic_vector_pdf):
    clear_page_size_cache()
    opens = 0
    real_open = vv.pikepdf.open

    def counting_open(path, *args, **kwargs):
        nonlocal opens
        opens += 1
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(vv.pikepdf, "open", counting_open)
    limits = limits_for_preset("good")
    find_failing_pages(
        str(synthetic_vector_pdf),
        str(synthetic_vector_pdf),
        limits,
        pages=[1, 2],
    )
    assert opens == 1


def test_user_message_for_optimise_cancelled():
    msg = user_message(OptimiseCancelled())
    assert msg == (
        "Cancelled. The original was not changed, and no output file was written."
    )


def test_find_failing_pages_raises_on_cancel(synthetic_vector_pdf):
    with pytest.raises(OptimiseCancelled):
        find_failing_pages(
            str(synthetic_vector_pdf),
            str(synthetic_vector_pdf),
            limits_for_preset("good"),
            pages=[1],
            cancel=lambda: True,
        )