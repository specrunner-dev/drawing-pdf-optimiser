"""Estimated time left."""
from __future__ import annotations

from drawing_pdf_optimiser.eta import EtaEstimator, format_eta


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def test_estimating_until_a_few_pages_are_done():
    clock = Clock()
    eta = EtaEstimator(clock)
    clock.t += 5
    eta.update(0.05)
    clock.t += 5
    eta.update(0.08)
    assert eta.seconds_left() is None
    assert format_eta(eta.seconds_left()) == "Estimating"
    clock.t += 5
    eta.update(0.12)
    assert eta.seconds_left() is not None


def test_steady_pace_gives_the_right_answer():
    clock = Clock()
    eta = EtaEstimator(clock)
    for i in range(1, 11):  # 10 pages, 6 s each, 100 pages in total
        clock.t += 6
        eta.update(i / 100)
    assert abs(eta.seconds_left() - 6 * 90) < 1.0


def test_countdown_continues_between_updates():
    clock = Clock()
    eta = EtaEstimator(clock)
    for i in range(1, 6):
        clock.t += 10
        eta.update(i / 20)
    before = eta.seconds_left()
    clock.t += 30
    assert abs((before - eta.seconds_left()) - 30) < 1e-6


def test_never_negative_and_ignores_going_backwards():
    clock = Clock()
    eta = EtaEstimator(clock)
    for f in (0.2, 0.4, 0.6, 0.8):
        clock.t += 10
        eta.update(f)
    clock.t += 1000
    assert eta.seconds_left() == 0.0
    eta.update(0.1)  # a smaller number is ignored
    assert eta.seconds_left() == 0.0


def test_restart_forgets_the_last_file():
    clock = Clock()
    eta = EtaEstimator(clock)
    for i in range(1, 6):
        clock.t += 10
        eta.update(i / 10)
    assert eta.seconds_left() is not None
    eta.start()
    assert eta.seconds_left() is None


def test_one_big_jump_is_smoothed():
    clock = Clock()
    eta = EtaEstimator(clock)
    for i in range(1, 6):
        clock.t += 10
        eta.update(i * 0.02)  # 10 s per 2%: 500 s in total
    clock.t += 10
    eta.update(0.5)  # a stage finished early
    left = eta.seconds_left()
    assert 0 < left < 450  # moved down, not straight to 'elapsed / fraction'


def test_format_eta():
    assert format_eta(None) == "Estimating"
    assert format_eta(0) == "Less than 1 min left"
    assert format_eta(59) == "Less than 1 min left"
    assert format_eta(60) == "About 1 min left"
    assert format_eta(89) == "About 1 min left"
    assert format_eta(91) == "About 2 min left"
    assert format_eta(600) == "About 10 min left"
