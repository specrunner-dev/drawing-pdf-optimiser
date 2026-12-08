"""Estimated time left, from the per-page progress the optimiser already reports."""
from __future__ import annotations

import time
from collections.abc import Callable, Sequence

# Where each stage sits on the 0 to 1 progress scale the optimiser reports.
# These must match the values in pipeline.py (a test checks that they do).
IMAGES_START, IMAGES_END = 0.02, 0.15
LINEWORK_START, LINEWORK_END = 0.17, 0.70
CHECK_PAGES_END = 0.95
CHECK_FILE_END = 0.98

# Rough share of the total time each stage takes. The stages are not equal: checking
# pages and then checking the whole file take about half the time on the drawing sets
# measured. These are estimates from a handful of sets and only set the starting guess.
# The estimate then follows the real pace of the run.
SHARE_IMAGES = 0.12
SHARE_LINEWORK = 0.33
SHARE_CHECK_PAGES = 0.40
SHARE_CHECK_FILE = 0.14
SHARE_SAVE = 0.01

ProgressMap = Callable[[float], float]


def stage_progress_map(*, has_images: bool, checks_on: bool) -> ProgressMap:
    """Map reported progress to the share of total time expected to be used so far."""
    shares = []
    if has_images:
        shares.append((IMAGES_START, IMAGES_END, SHARE_IMAGES))
    shares.append((LINEWORK_START, LINEWORK_END, SHARE_LINEWORK))
    if checks_on:
        shares.append((LINEWORK_END, CHECK_PAGES_END, SHARE_CHECK_PAGES))
        shares.append((CHECK_PAGES_END, CHECK_FILE_END, SHARE_CHECK_FILE))
    shares.append((CHECK_FILE_END if checks_on else LINEWORK_END, 1.0, SHARE_SAVE))
    total = sum(w for _, _, w in shares)
    points: list[tuple[float, float]] = [(0.0, 0.0)]
    done = 0.0
    for start, end, weight in shares:
        if start > points[-1][0]:
            points.append((start, done))
        done += weight / total
        points.append((end, done))
    return lambda f: _interpolate(points, f)


def _interpolate(points: Sequence[tuple[float, float]], f: float) -> float:
    if f <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if f <= x1:
            return y0 if x1 == x0 else y0 + (y1 - y0) * (f - x0) / (x1 - x0)
    return points[-1][1]


class EtaEstimator:
    """Turns progress fractions (0 to 1) into a smoothed 'time left' figure.

    Every progress step the optimiser reports is one more page done in a stage, so
    counting steps is counting pages. Until a few steps are in, it says nothing.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        *,
        min_steps: int = 3,
        min_done: float = 0.03,
        min_seconds: float = 2.0,
        smoothing: float = 0.3,
        progress_map: ProgressMap | None = None,
    ) -> None:
        self._clock = clock
        self._map = progress_map or (lambda f: f)
        self._min_steps = min_steps
        self._min_done = min_done
        self._min_seconds = min_seconds
        self._smoothing = smoothing
        self.start()

    def start(self) -> None:
        self._t0 = self._clock()
        self._last_fraction = 0.0
        self._steps = 0
        self._total_est: float | None = None
        self._left: float | None = None

    def update(self, fraction: float) -> None:
        fraction = max(0.0, min(1.0, fraction))
        if fraction <= self._last_fraction:
            return
        self._last_fraction = fraction
        self._steps += 1
        elapsed = self._clock() - self._t0
        done = self._map(fraction)
        if (
            self._steps < self._min_steps
            or done < self._min_done
            or elapsed < self._min_seconds
        ):
            return
        total = elapsed / done
        if self._total_est is None:
            self._total_est = total
        else:
            a = self._smoothing
            self._total_est = a * total + (1.0 - a) * self._total_est
        self._left = max(0.0, self._total_est - elapsed)

    def seconds_left(self) -> float | None:
        """Seconds left, or None while it is still estimating."""
        if self._left is None:
            return None
        elapsed = self._clock() - self._t0
        assert self._total_est is not None
        return max(0.0, self._total_est - elapsed)


def format_eta(seconds: float | None) -> str:
    if seconds is None:
        return "Estimating"
    if seconds < 60:
        return "Less than 1 min left"
    return f"About {max(1, round(seconds / 60))} min left"
