"""Cadcomp worker sizing and page timeout helpers."""
from __future__ import annotations

import pytest

import drawing_pdf_optimiser.cad_workers as cw


def test_cadcomp_page_timeout_best_floor():
    assert cw.cadcomp_page_timeout_s("best", 0) >= 600.0


def test_cadcomp_page_timeout_capped():
    assert cw.cadcomp_page_timeout_s("best", 100 * 1024 * 1024) <= 1800.0


def test_env_page_timeout_clamped_and_rejects_non_finite(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("DPO_CADCOMP_PAGE_TIMEOUT_S", "99999")
    assert cw.cadcomp_page_timeout_s("good", 0) == 1800.0
    monkeypatch.setenv("DPO_CADCOMP_PAGE_TIMEOUT_S", "inf")
    assert cw.cadcomp_page_timeout_s("good", 0) == 120.0
    monkeypatch.setenv("DPO_CADCOMP_PAGE_TIMEOUT_S", "not-a-number")
    assert cw.cadcomp_page_timeout_s("best", 0) >= 600.0


def test_cadcomp_page_timeout_scales_with_size():
    small = cw.cadcomp_page_timeout_s("good", 512 * 1024)
    large = cw.cadcomp_page_timeout_s("good", 4 * 1024 * 1024)
    assert large > small


def test_choose_cadcomp_workers_unknown_memory(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cw, "available_memory_mb", lambda: None)
    monkeypatch.setattr("os.cpu_count", lambda: 16)
    assert cw.choose_cadcomp_workers() == 2


def test_cadcomp_mb_per_worker_formula():
    assert cw.cadcomp_mb_per_worker(None) == 600
    assert cw.cadcomp_mb_per_worker(8) == 300
    assert cw.cadcomp_mb_per_worker(30) == 520
    assert cw.cadcomp_mb_per_worker(200) == 1200


@pytest.mark.parametrize(
    ("avail_mb", "expected"),
    [(2048, 0), (4096, 4), (8192, 8)],
)
def test_choose_cadcomp_workers_budget_600(
    monkeypatch: pytest.MonkeyPatch, avail_mb: int, expected: int
):
    monkeypatch.setattr("os.cpu_count", lambda: 16)
    monkeypatch.setattr(cw, "available_memory_mb", lambda: avail_mb)
    assert cw.choose_cadcomp_workers(mb_per_worker=600) == expected