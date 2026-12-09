"""Non-GUI smoke for the shipped windowed PyInstaller bundle (CI / manual)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from drawing_pdf_optimiser.cadcomp import _ensure_spawn_executable, run_cadcomp
from drawing_pdf_optimiser.cad_workers import choose_visual_helpers
from drawing_pdf_optimiser.visual_verify import (
    find_failing_pages,
    frozen_visual_worker_session,
    last_frozen_visual_pool_pids,
    last_frozen_worker_pid,
    limits_for_preset,
    page_text_safe,
    render_grey_safe,
    shipped_smoke_force_visual_helpers,
    validated_smoke_evidence_path,
)


def _visual_helper_pids_still_alive(pids: list[int]) -> list[int]:
    alive: list[int] = []
    for pid in pids:
        if pid <= 0:
            continue
        if sys.platform == "win32":
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                continue
            try:
                code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    if code.value == 259:
                        alive.append(pid)
            finally:
                kernel32.CloseHandle(handle)
        else:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                alive.append(pid)
            else:
                alive.append(pid)
    return alive


def _spawn_helper_exe() -> Path | None:
    if not getattr(sys, "frozen", False):
        return None
    root = Path(sys.executable).resolve().parent
    for candidate in (
        root.parent / "DrawingPDFOptimiserSpawnSmoke" / "DrawingPDFOptimiserSpawnSmoke.exe",
        root / "DrawingPDFOptimiserSpawnSmoke" / "DrawingPDFOptimiserSpawnSmoke.exe",
        root / "DrawingPDFOptimiserSpawnSmoke.exe",
    ):
        if candidate.is_file():
            return candidate
    return None


def _cadcomp_spawn_pool_smoke(pdf_path: str) -> bool:
    """Run one cadcomp page job in a spawn Pool inside this frozen executable."""
    import multiprocessing as mp

    from drawing_pdf_optimiser.cadcomp import _w_phase1_page

    _ensure_spawn_executable()
    cfg = dict(
        grid=None,
        round=None,
        keep_qq=True,
        dashdots=False,
        dash_tol=0.005,
        dots=False,
        elide=True,
        share=True,
        K=16,
    )
    pool = mp.get_context("spawn").Pool(1)
    try:
        async_result = pool.apply_async(
            _w_phase1_page,
            ((pdf_path, cfg, 0),),
        )
        pi, _keys = async_result.get(timeout=120)
        return pi == 0
    finally:
        pool.terminate()
        pool.join()


def run_cadcomp_pool_smoke_only() -> None:
    """Minimal entry: cadcomp Pool(1) in a clean process (no PDFium session)."""
    _apply_smoke_pdf_from_argv()
    pdf = os.environ.get("DPO_SMOKE_PDF", "")
    if not pdf or not os.path.isfile(pdf):
        os._exit(2)
    _ensure_spawn_executable()
    try:
        ok = _cadcomp_spawn_pool_smoke(pdf)
    except Exception as exc:
        print(f"cadcomp pool smoke failed: {exc!r}", file=sys.stderr)
        ok = False
    os._exit(0 if ok else 1)


def _apply_smoke_pdf_from_argv() -> None:
    for arg in sys.argv[1:]:
        if arg.startswith("--dpo-smoke-pdf="):
            os.environ["DPO_SMOKE_PDF"] = arg.split("=", 1)[1]


def _smoke_progress_path(evidence: Path) -> Path:
    return evidence.with_name(f"{evidence.stem}-progress.jsonl")


def _smoke_log_progress(evidence: Path, phase: str, **extra: object) -> None:
    try:
        path = _smoke_progress_path(evidence)
        payload = {
            "phase": phase,
            "ts": time.time(),
            "pid": os.getpid(),
            "cpu_count": os.cpu_count(),
            **extra,
        }
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=True) + "\n")
    except OSError:
        pass


def _frozen_cadcomp_pool_smoke(pdf_path: str) -> tuple[bool, str]:
    """Run Pool(1) cadcomp smoke using the console spawn helper when frozen."""
    helper = _spawn_helper_exe()
    if helper is None:
        try:
            return _cadcomp_spawn_pool_smoke(pdf_path), ""
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"
    creationflags = 0
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        creationflags = subprocess.CREATE_NO_WINDOW
    env = os.environ.copy()
    env["DPO_CADCOMP_POOL_SMOKE"] = "1"
    env["DPO_SMOKE_PDF"] = pdf_path
    try:
        completed = subprocess.run(
            [
                str(helper),
                "--dpo-cadcomp-pool-smoke",
                f"--dpo-smoke-pdf={pdf_path}",
            ],
            env=env,
            cwd=str(helper.parent),
            creationflags=creationflags,
            timeout=180,
            capture_output=True,
        )
        if completed.returncode == 0:
            return True, ""
        err = (completed.stderr or b"").decode("utf-8", "replace").strip()
        if err:
            return False, err[:500]
        return False, f"exit {completed.returncode}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _write_smoke_evidence(
    evidence: Path,
    *,
    parent_pid: int,
    ok: bool,
    **fields: object,
) -> None:
    body = {"parent_pid": parent_pid, "ok": ok, **fields}
    evidence.write_text(json.dumps(body, ensure_ascii=True), encoding="utf-8")


def run_shipped_exe_smoke() -> None:
    fixture = Path(os.environ.get("DPO_SMOKE_PDF", ""))
    if not fixture.is_file():
        sys.exit(2)
    try:
        evidence = validated_smoke_evidence_path(os.environ.get("DPO_SMOKE_EVIDENCE", ""))
    except ValueError:
        sys.exit(2)
    _ensure_spawn_executable()
    parent_pid = os.getpid()
    os.environ.pop("DPO_FROZEN_SPAWN_SMOKE", None)
    os.environ.pop("DPO_INPROCESS_RENDER", None)
    pdf = str(fixture.resolve())
    jobs_ok = 0
    worker_job_count = 0
    cadcomp_ok = False
    cadcomp_workers = 0
    cadcomp_pool_smoke = False
    cadcomp_err = ""
    cadcomp_pool_err = ""
    smoke_err = ""
    visual_helper_pids: list[int] = []
    arr = None
    child_pid: int | None = None
    distinct_visual_helpers: list[int] = []
    visual_helper_pids_alive_after_pool: list[int] = []
    visual_parallel_smoke = False
    _smoke_log_progress(evidence, "start", pdf=pdf)
    try:
        with frozen_visual_worker_session() as worker:
            arr = render_grey_safe(pdf, 0, 100)
            if arr is not None:
                jobs_ok += 1
            text = page_text_safe(pdf, 0)
            if text is not None:
                jobs_ok += 1
            if worker is not None:
                worker_job_count = worker.job_count
        _smoke_log_progress(evidence, "pdfium_session", jobs_ok=jobs_ok)
        forced_helpers = shipped_smoke_force_visual_helpers()
        visual_parallel_smoke = (
            forced_helpers is not None and forced_helpers >= 2
        ) or choose_visual_helpers() >= 2
        if visual_parallel_smoke:
            os.environ["DPO_SMOKE_VISUAL_POOL"] = "1"
        else:
            os.environ.pop("DPO_SMOKE_VISUAL_POOL", None)
        find_failing_pages(
            pdf,
            pdf,
            limits_for_preset("good"),
            pages=[1, 2],
            compare_sample_text=False,
        )
        visual_helper_pids = last_frozen_visual_pool_pids()
        distinct_visual_helpers = sorted(set(visual_helper_pids))
        visual_helper_pids_alive_after_pool = _visual_helper_pids_still_alive(
            distinct_visual_helpers
        )
        _smoke_log_progress(
            evidence,
            "visual_pool",
            visual_parallel_smoke=visual_parallel_smoke,
            visual_helper_pids=distinct_visual_helpers,
        )
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "smoke_cad.pdf")
            try:
                stats = run_cadcomp(pdf, out)
                cadcomp_ok = os.path.isfile(out) and stats.get("size", 0) > 0
                cadcomp_workers = int(stats.get("workers", 0) or 0)
            except Exception as exc:
                cadcomp_ok = False
                cadcomp_err = type(exc).__name__
        _smoke_log_progress(
            evidence,
            "cadcomp",
            cadcomp_ok=cadcomp_ok,
            cadcomp_workers=cadcomp_workers,
            cadcomp_err=cadcomp_err,
        )
        cadcomp_pool_smoke, cadcomp_pool_err = _frozen_cadcomp_pool_smoke(pdf)
        child_pid = last_frozen_worker_pid()
        ok = (
            arr is not None
            and child_pid is not None
            and child_pid != parent_pid
            and jobs_ok >= 2
            and worker_job_count >= 2
            and (
                not visual_parallel_smoke
                or (
                    len(distinct_visual_helpers) >= 2
                    and not visual_helper_pids_alive_after_pool
                )
            )
            and cadcomp_ok
            and (cadcomp_workers >= 1 or cadcomp_pool_smoke)
        )
        _write_smoke_evidence(
            evidence,
            parent_pid=parent_pid,
            ok=ok,
            worker_pid=child_pid,
            render_ok=arr is not None,
            jobs_ok=jobs_ok,
            worker_job_count=worker_job_count,
            visual_helper_pids=distinct_visual_helpers,
            visual_helper_pids_alive_after_pool=visual_helper_pids_alive_after_pool,
            visual_parallel_smoke=visual_parallel_smoke,
            cadcomp_ok=cadcomp_ok,
            cadcomp_workers=cadcomp_workers,
            cadcomp_pool_smoke=cadcomp_pool_smoke,
            cadcomp_pool_err=cadcomp_pool_err,
            cadcomp_err=cadcomp_err,
            smoke_err=smoke_err,
        )
        _smoke_log_progress(evidence, "done", ok=ok)
        os._exit(0 if ok else 1)
    except BaseException as exc:
        smoke_err = f"{type(exc).__name__}: {exc}"
        _smoke_log_progress(evidence, "failed", error=smoke_err)
        child_pid = last_frozen_worker_pid()
        try:
            _write_smoke_evidence(
                evidence,
                parent_pid=parent_pid,
                ok=False,
                worker_pid=child_pid,
                render_ok=arr is not None,
                jobs_ok=jobs_ok,
                worker_job_count=worker_job_count,
                visual_helper_pids=distinct_visual_helpers,
                visual_helper_pids_alive_after_pool=visual_helper_pids_alive_after_pool,
                visual_parallel_smoke=visual_parallel_smoke,
                cadcomp_ok=cadcomp_ok,
                cadcomp_workers=cadcomp_workers,
                cadcomp_pool_smoke=cadcomp_pool_smoke,
                cadcomp_pool_err=cadcomp_pool_err,
                cadcomp_err=cadcomp_err,
                smoke_err=smoke_err,
            )
        except OSError:
            pass
        if isinstance(exc, SystemExit):
            raise
        os._exit(1)