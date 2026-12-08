"""Text verification (PDFium thread-safety)."""
from __future__ import annotations

import sys
from contextlib import contextmanager

import pikepdf
import pytest

from drawing_pdf_optimiser import visual_verify as vv
import drawing_pdf_optimiser.verify_checks as vc
from drawing_pdf_optimiser.verify_checks import pages_with_text_diff


def test_text_diff_identical_multipage_pdf_is_empty(synthetic_vector_pdf) -> None:
    path = str(synthetic_vector_pdf)
    assert pages_with_text_diff(path, path) == []


def test_frozen_text_diff_uses_two_helpers_not_per_page_fallback(
    monkeypatch: pytest.MonkeyPatch, synthetic_vector_pdf
) -> None:
    with pikepdf.open(synthetic_vector_pdf) as pdf:
        n_pages = len(pdf.pages)

    page_text_calls = 0
    real_page_text = vv.page_text_safe

    def counting_page_text(pdf_path: str, page_index: int):
        nonlocal page_text_calls
        page_text_calls += 1
        return real_page_text(pdf_path, page_index)

    jobs: list[tuple[int, str, str]] = []

    class _FakeWorker:
        def run_job(self, job, pdf_path, page_index, *, dpi, timeout_s):
            jobs.append((id(self), job, pdf_path))
            if job == "text_all":
                return [""] * n_pages
            return ""

        def ensure_ready(self) -> None:
            pass

        def close(self) -> None:
            pass

    @contextmanager
    def fake_session(cancel=None):
        vv._ACTIVE_FROZEN_WORKER = _FakeWorker()
        try:
            yield vv._ACTIVE_FROZEN_WORKER
        finally:
            vv._ACTIVE_FROZEN_WORKER = None

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv("DPO_INPROCESS_RENDER", raising=False)
    @contextmanager
    def fake_pool(count, cancel=None):
        yield [_FakeWorker() for _ in range(count)]

    def no_session():
        pytest.fail("parallel text check must not need the one-helper session")

    monkeypatch.setattr(vc, "frozen_visual_worker_session", no_session)
    monkeypatch.setattr(vc, "frozen_visual_workers_pool", fake_pool)
    monkeypatch.setattr(vc, "page_text_safe", counting_page_text)

    path = str(synthetic_vector_pdf)
    assert pages_with_text_diff(path, path) == []
    assert page_text_calls == 0
    # reference and candidate each went to its own helper, one text_all job each
    assert sorted(j for _, j, _ in jobs) == ["text_all", "text_all"]
    assert len({w for w, _, _ in jobs}) == 2

    # with the parallel path switched off, the original one-helper session is used
    jobs.clear()
    monkeypatch.setenv("DPO_PARALLEL_TEXT", "0")
    monkeypatch.setattr(vc, "frozen_visual_worker_session", fake_session)
    assert pages_with_text_diff(path, path) == []
    assert len(jobs) == 2 and len({w for w, _, _ in jobs}) == 1


def _texts_worker(texts_by_path):
    class _W:
        def run_job(self, job, pdf_path, page_index, *, dpi, timeout_s):
            assert job == "text_all"
            return texts_by_path[pdf_path]

        def ensure_ready(self) -> None:
            pass

        def close(self) -> None:
            pass

    return _W


def _frozen(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv("DPO_INPROCESS_RENDER", raising=False)
    monkeypatch.delenv("DPO_PARALLEL_TEXT", raising=False)


def test_parallel_text_diff_reports_changed_and_extra_pages(monkeypatch):
    W = _texts_worker({"ref.pdf": ["a", "b", "c"], "cand.pdf": ["a", "X", "c", "d"]})

    @contextmanager
    def fake_pool(count, cancel=None):
        yield [W() for _ in range(count)]

    _frozen(monkeypatch)
    monkeypatch.setattr(vc, "frozen_visual_workers_pool", fake_pool)
    assert pages_with_text_diff("ref.pdf", "cand.pdf") == [2, 4]


def test_parallel_text_falls_back_to_one_helper_when_pool_fails(monkeypatch):
    W = _texts_worker({"ref.pdf": ["a", "b"], "cand.pdf": ["a", "Z"]})

    @contextmanager
    def broken_pool(count, cancel=None):
        raise RuntimeError("helper did not signal ready")
        yield []  # pragma: no cover

    @contextmanager
    def fake_session(cancel=None):
        vv._ACTIVE_FROZEN_WORKER = W()
        try:
            yield vv._ACTIVE_FROZEN_WORKER
        finally:
            vv._ACTIVE_FROZEN_WORKER = None

    _frozen(monkeypatch)
    monkeypatch.setattr(vc, "frozen_visual_workers_pool", broken_pool)
    monkeypatch.setattr(vc, "frozen_visual_worker_session", fake_session)
    assert pages_with_text_diff("ref.pdf", "cand.pdf") == [2]


def test_parallel_text_falls_back_when_one_side_has_no_text(monkeypatch):
    W = _texts_worker({"ref.pdf": None, "cand.pdf": ["a"]})
    sessions = []

    @contextmanager
    def fake_pool(count, cancel=None):
        yield [W() for _ in range(count)]

    @contextmanager
    def fake_session(cancel=None):
        sessions.append(1)
        vv._ACTIVE_FROZEN_WORKER = W()
        try:
            yield vv._ACTIVE_FROZEN_WORKER
        finally:
            vv._ACTIVE_FROZEN_WORKER = None

    class _OnePage:
        pages = [object()]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    _frozen(monkeypatch)
    monkeypatch.setattr(vc, "frozen_visual_workers_pool", fake_pool)
    monkeypatch.setattr(vc, "frozen_visual_worker_session", fake_session)
    monkeypatch.setattr(vc, "page_text_safe", lambda path, i: None)
    monkeypatch.setattr(vc.pikepdf, "open", lambda path: _OnePage())
    assert pages_with_text_diff("ref.pdf", "cand.pdf") == [1]
    assert sessions == [1]  # the original one-helper path ran


def test_cancel_between_reference_and_candidate_text_jobs(
    monkeypatch: pytest.MonkeyPatch, synthetic_vector_pdf
) -> None:
    """Cancel after the reference text_all must be Cancelled, not a failed text check."""
    from drawing_pdf_optimiser.errors import OptimiseCancelled

    with pikepdf.open(synthetic_vector_pdf) as pdf:
        n_pages = len(pdf.pages)
    jobs: list[str] = []

    def cancel() -> bool:
        return len(jobs) >= 1

    class _FakeWorker:
        def run_job(self, job, pdf_path, page_index, *, dpi, timeout_s):
            if job != "text_all":
                raise AssertionError(f"unexpected job {job}")
            if cancel():
                raise OptimiseCancelled()
            jobs.append(pdf_path)
            return [""] * n_pages

        def ensure_ready(self, cancel=None) -> None:
            pass

        def close(self) -> None:
            pass

    @contextmanager
    def fake_session(cancel=None):
        vv._ACTIVE_FROZEN_WORKER = _FakeWorker()
        try:
            yield vv._ACTIVE_FROZEN_WORKER
        finally:
            vv._ACTIVE_FROZEN_WORKER = None

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv("DPO_INPROCESS_RENDER", raising=False)
    monkeypatch.setattr(vc, "frozen_visual_worker_session", fake_session)

    path = str(synthetic_vector_pdf)
    with pytest.raises(OptimiseCancelled):
        pages_with_text_diff(path, path, cancel=cancel)
    assert len(jobs) == 1

    jobs.clear()
    with pytest.raises(OptimiseCancelled):
        vc.verify_output(path, path, cancel=cancel)
    assert len(jobs) == 1
