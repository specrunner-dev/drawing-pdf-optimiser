"""Cadcomp pool stall fallback matches normal output on grid presets."""
from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import patch

import pikepdf
import pytest

import drawing_pdf_optimiser.cad_workers as cw
import drawing_pdf_optimiser.cadcomp as cadcomp_mod
from drawing_pdf_optimiser.errors import CadcompPoolSpawnStall
from drawing_pdf_optimiser.presets import PRESETS


def _mask_pdf_bytes(data: bytes) -> bytes:
    return re.sub(
        rb"/ID\s*\[<[0-9a-fA-F]+><[0-9a-fA-F]+>\]",
        b"/ID [<masked><masked>]",
        data,
    )


def _six_page_linework_pdf(tmp_path: Path, compressible_pdf: Path) -> Path:
    with pikepdf.open(compressible_pdf) as src:
        pdf = pikepdf.new()
        contents = src.pages[0].Contents
        if isinstance(contents, pikepdf.Array):
            raw = b"".join(s.read_raw_bytes() for s in contents)
        else:
            raw = contents.read_raw_bytes()
        for _ in range(6):
            page = pdf.add_blank_page(page_size=(612, 792))
            page.obj.Contents = pdf.make_stream(raw)
        out = tmp_path / "six_page_linework.pdf"
        pdf.save(out, compress_streams=False)
    return out


def _run_cadcomp_preset(
    monkeypatch: pytest.MonkeyPatch,
    src: Path,
    dst: Path,
    preset: str,
    *,
    workers: int,
    stall_phase2: bool,
) -> None:
    monkeypatch.setattr(cw, "choose_cadcomp_workers", lambda **_: workers)
    if stall_phase2:
        calls = {"n": 0}
        real_apply = cadcomp_mod._pool_apply_all

        def _apply(pool, func, tasks, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise CadcompPoolSpawnStall("unit-test phase-2 stall")
            return real_apply(pool, func, tasks, **kwargs)

        monkeypatch.setattr(cadcomp_mod, "_pool_apply_all", _apply)
    cc = PRESETS[preset].cadcomp  # type: ignore[index]
    cadcomp_mod.run_cadcomp(
        str(src),
        str(dst),
        preset=preset,
        elide=cc["elide"],
        share=cc["share"],
        K=cc["K"],
        keep_qq=cc["keep_qq"],
        dashdots=cc["dashdots"],
        grid=cc["grid"],
        dash_tol=cc["dash_tol"],
        dots=cc["dots"],
    )


def _zombie_pool_apply_all(tasks, *, job_starts, stall_limit: float, zombie_pi: int):
    """Simulate pool where one page never marks started; trips idle stall."""
    t = {"v": 0.0}
    workers = 2
    n_pages = len(tasks)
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
                results[pi] = (pi, [])
                job_starts[pi] = cadcomp_mod._JOB_START_UNSET
            else:
                still_active.append((finish_at, ar, pi))
        active[:] = still_active
        while len(active) < workers and queued:
            ar, pi = queued.pop(0)
            if pi != zombie_pi:
                job_starts[pi] = t["v"]
                active.append((t["v"] + 0.15, ar, pi))
            else:
                active.append((t["v"] + 9999.0, ar, pi))

    class _Pool:
        def apply_async(self, func, args):
            pi = args[0][2]
            ar = _AR(pi)
            queued.append((ar, pi))
            _tick(0)
            return ar

    with (
        patch.object(cadcomp_mod.time, "monotonic", lambda: t["v"]),
        patch.object(cadcomp_mod.time, "sleep", lambda dt: _tick(dt)),
        patch.object(cadcomp_mod, "_POOL_SPAWN_STALL_S", stall_limit),
    ):
        return list(
            cadcomp_mod._pool_apply_all(
                _Pool(),
                None,
                tasks,
                timeout_s=60.0,
                page_timeouts=[60.0] * n_pages,
                job_starts=job_starts,
                cancel=None,
                on_each_complete=None,
            )
        )


def test_unstarted_task_stall_falls_back_in_process(
    monkeypatch: pytest.MonkeyPatch,
    synthetic_vector_pdf: Path,
    tmp_path: Path,
) -> None:
    import drawing_pdf_optimiser.cad_workers as cw
    from multiprocessing import Array

    monkeypatch.setattr(cw, "choose_cadcomp_workers", lambda **_: 2)
    real_apply = cadcomp_mod._pool_apply_all
    phase = {"n": 0}

    def _apply_or_zombie(pool, func, tasks, **kwargs):
        phase["n"] += 1
        if phase["n"] == 1:
            npages = len(tasks)
            job_starts = Array("d", [cadcomp_mod._JOB_START_UNSET] * npages)
            zombie_pi = min(1, npages - 1)
            _zombie_pool_apply_all(
                tasks,
                job_starts=job_starts,
                stall_limit=3.0,
                zombie_pi=zombie_pi,
            )
        return real_apply(pool, func, tasks, **kwargs)

    monkeypatch.setattr(cadcomp_mod, "_pool_apply_all", _apply_or_zombie)
    out = tmp_path / "cad-zombie-stall.pdf"
    stats = cadcomp_mod.run_cadcomp(str(synthetic_vector_pdf), str(out))
    assert out.is_file()
    assert stats.get("size", 0) > 0


@pytest.mark.parametrize("preset", ("better", "best"))
def test_phase2_stall_fallback_matches_pool_output(
    monkeypatch: pytest.MonkeyPatch,
    compressible_pdf: Path,
    tmp_path: Path,
    preset: str,
) -> None:
    src = _six_page_linework_pdf(tmp_path, compressible_pdf)
    baseline = tmp_path / f"{preset}-pool.pdf"
    fallback = tmp_path / f"{preset}-phase2-stall.pdf"
    _run_cadcomp_preset(
        monkeypatch, src, baseline, preset, workers=2, stall_phase2=False
    )
    _run_cadcomp_preset(
        monkeypatch, src, fallback, preset, workers=2, stall_phase2=True
    )
    assert _mask_pdf_bytes(baseline.read_bytes()) == _mask_pdf_bytes(
        fallback.read_bytes()
    )


@pytest.mark.parametrize("preset", ("better", "best"))
def test_phase2_mid_stall_fallback_matches_pool_output(
    monkeypatch: pytest.MonkeyPatch,
    compressible_pdf: Path,
    tmp_path: Path,
    preset: str,
) -> None:
    """Phase-2 stall after some pool results already returned."""
    from multiprocessing import Array

    src = _six_page_linework_pdf(tmp_path, compressible_pdf)
    baseline = tmp_path / f"{preset}-pool-mid.pdf"
    fallback = tmp_path / f"{preset}-phase2-mid-stall.pdf"

    _run_cadcomp_preset(
        monkeypatch, src, baseline, preset, workers=2, stall_phase2=False
    )
    real_apply = cadcomp_mod._pool_apply_all
    calls = {"n": 0}

    def _apply(pool, func, tasks, **kwargs):
        calls["n"] += 1
        if calls["n"] != 2:
            yield from real_apply(pool, func, tasks, **kwargs)
            return
        mid = max(1, len(tasks) // 2)
        yield from real_apply(pool, func, tasks[:mid], **kwargs)
        job_starts = kwargs.get("job_starts")
        if job_starts is None:
            job_starts = Array("d", [cadcomp_mod._JOB_START_UNSET] * 64)
        zombie_pi = tasks[mid][2]
        _zombie_pool_apply_all(
            tasks[mid:],
            job_starts=job_starts,
            stall_limit=3.0,
            zombie_pi=zombie_pi,
        )

    monkeypatch.setattr(cadcomp_mod, "_pool_apply_all", _apply)
    cc = PRESETS[preset].cadcomp  # type: ignore[index]
    cadcomp_mod.run_cadcomp(
        str(src),
        str(fallback),
        preset=preset,
        elide=cc["elide"],
        share=cc["share"],
        K=cc["K"],
        keep_qq=cc["keep_qq"],
        dashdots=cc["dashdots"],
        grid=cc["grid"],
        dash_tol=cc["dash_tol"],
        dots=cc["dots"],
    )
    assert _mask_pdf_bytes(baseline.read_bytes()) == _mask_pdf_bytes(
        fallback.read_bytes()
    )