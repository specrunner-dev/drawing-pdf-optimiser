"""Security-related behaviour: PPI limits, render budget, atomic write."""
from __future__ import annotations

import io
import json
import os
import queue
import sys
import tempfile
import threading
import time
from pathlib import Path

import pikepdf
import pytest

from drawing_pdf_optimiser.io_util import atomic_copy_file
from drawing_pdf_optimiser.ppi import _MAX_FORM_VISITS, placed_min_ppi_by_objnum
import subprocess

from drawing_pdf_optimiser import visual_verify as vv
from drawing_pdf_optimiser.frozen_optimise_smoke import (
    can_run_frozen_optimise_smoke,
    is_spawn_smoke_frozen_executable,
)
from drawing_pdf_optimiser.visual_verify import (
    MAX_RENDER_PIXELS,
    _PAGE_SIZE_CACHE_MAX,
    _FrozenJobWorker,
    _MAX_JOB_FRAME_BYTES,
    _ensure_worker_terminated,
    _run_frozen_reexec_job,
    _validated_job_out,
    _write_frame,
    clear_page_size_cache,
    estimated_render_pixels,
    validated_smoke_evidence_path,
    validated_smoke_pdf_in_path,
    validated_smoke_pdf_out_path,
)


def test_ppi_walk_visit_cap(monkeypatch):
    import drawing_pdf_optimiser.ppi as ppi_mod

    monkeypatch.setattr(ppi_mod, "_MAX_FORM_VISITS", 3)
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    page.obj.Contents = pdf.make_stream(b"q Q\n")
    placed_min_ppi_by_objnum(pdf)
    pdf.close()


def test_huge_mediabox_skips_render_budget(fixtures_dir: Path):
    path = fixtures_dir / "huge_page.pdf"
    if not path.exists():
        pdf = pikepdf.new()
        page = pdf.add_blank_page(page_size=(612, 792))
        page.MediaBox = pikepdf.Array([0, 0, 50000, 50000])
        pdf.save(path)
        pdf.close()
    px = estimated_render_pixels(str(path), 0, 100)
    assert px > MAX_RENDER_PIXELS


def test_validated_job_out_must_live_in_system_temp():
    tmp = Path(tempfile.gettempdir())
    good = tmp / "dpo-job-test.npy"
    _validated_job_out(str(good), job="render")
    with pytest.raises(ValueError):
        _validated_job_out("/etc/passwd.npy", job="render")


def test_validated_smoke_evidence_must_live_in_system_temp():
    tmp = Path(tempfile.gettempdir())
    good = tmp / "dpo-evidence.json"
    validated_smoke_evidence_path(str(good))
    with pytest.raises(ValueError):
        validated_smoke_evidence_path("/etc/evidence.json")


def test_validated_smoke_pdf_paths_must_live_in_system_temp(tmp_path: Path):
    tmp = Path(tempfile.gettempdir())
    pdf_in = tmp / "dpo-smoke-in.pdf"
    pdf_in.write_bytes(b"%PDF-1.4\n")
    pdf_out = tmp / "dpo-smoke-out.pdf"
    validated_smoke_pdf_in_path(str(pdf_in))
    validated_smoke_pdf_out_path(str(pdf_out))
    with pytest.raises(ValueError):
        validated_smoke_pdf_in_path("/etc/passwd.pdf")
    with pytest.raises(ValueError):
        validated_smoke_pdf_out_path("/etc/out.pdf")


def test_validated_smoke_pdf_paths_reject_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    real = tmp_path / "real.pdf"
    real.write_bytes(b"%PDF-1.4\n")
    link = tmp_path / "link.pdf"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("cannot create a symlink here")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    with pytest.raises(ValueError):
        validated_smoke_pdf_in_path(str(link))


def test_shipped_exe_ignores_frozen_optimise_smoke_flag(monkeypatch):
    monkeypatch.setattr(
        sys,
        "executable",
        r"C:\dist\DrawingPDFOptimiser\DrawingPDFOptimiser.exe",
        raising=False,
    )
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["DrawingPDFOptimiser.exe", "--dpo-frozen-optimise-smoke"],
        raising=False,
    )
    assert is_spawn_smoke_frozen_executable() is False
    assert can_run_frozen_optimise_smoke() is False


def test_spawn_smoke_exe_accepts_frozen_optimise_smoke_flag(monkeypatch):
    monkeypatch.setattr(
        sys,
        "executable",
        r"C:\dist\DrawingPDFOptimiserSpawnSmoke\DrawingPDFOptimiserSpawnSmoke.exe",
        raising=False,
    )
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "DrawingPDFOptimiserSpawnSmoke.exe",
            "--dpo-frozen-optimise-smoke",
        ],
        raising=False,
    )
    assert can_run_frozen_optimise_smoke() is True


def test_frozen_reexec_cleans_temp_on_timeout(monkeypatch, tmp_path: Path):
    job_out = tmp_path / "job.npy"

    class _Named:
        def __init__(self, name: str) -> None:
            self.name = name

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            pass

    class _FakeProc:
        pid = 4242
        returncode: int | None = None

        def wait(self, timeout=None) -> int:
            raise subprocess.TimeoutExpired(cmd="exe", timeout=timeout or 0)

    def _fake_named_tempfile(*, suffix: str, delete: bool):
        job_out.touch()
        return _Named(str(job_out))

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", _fake_named_tempfile)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: _FakeProc())
    terminated: list[int] = []
    monkeypatch.setattr(
        vv,
        "_ensure_worker_terminated",
        lambda proc: terminated.append(proc.pid),
    )
    with pytest.raises(TimeoutError):
        _run_frozen_reexec_job(
            job="render",
            pdf_path="x.pdf",
            page_index=0,
            dpi=100,
            timeout_s=1,
        )
    assert terminated == [4242]
    assert not job_out.is_file()
    assert not (tmp_path / "job.npy.worker_meta").is_file()


def test_windows_system32_dir_falls_back_when_win32_api_unavailable(monkeypatch):
    monkeypatch.setattr(vv.sys, "platform", "win32")
    assert vv._windows_system32_dir() == Path(r"C:\Windows\System32")


def test_windows_system32_dir_falls_back_when_get_system_directory_returns_zero(
    monkeypatch,
):
    import ctypes
    import sys
    import types

    monkeypatch.setattr(vv.sys, "platform", "win32")

    fake_ctypes = types.ModuleType("ctypes")
    fake_ctypes.create_unicode_buffer = ctypes.create_unicode_buffer
    fake_ctypes.windll = types.SimpleNamespace(
        kernel32=types.SimpleNamespace(GetSystemDirectoryW=lambda _buf, _n: 0)
    )
    monkeypatch.setitem(sys.modules, "ctypes", fake_ctypes)
    assert vv._windows_system32_dir() == Path(r"C:\Windows\System32")


def test_ensure_worker_terminated_falls_back_when_taskkill_fails(monkeypatch):
    class _Proc:
        pid = 66
        kills = 0

        def poll(self):
            return None

        def kill(self) -> None:
            self.kills += 1

        def wait(self, timeout=None) -> int:
            return 0

    proc = _Proc()
    monkeypatch.setattr(vv, "_taskkill_tree", lambda _pid: False)
    _ensure_worker_terminated(proc)  # type: ignore[arg-type]
    assert proc.kills == 1


def test_ensure_worker_terminated_kills_when_wait_times_out_after_taskkill(
    monkeypatch,
):
    class _Proc:
        pid = 88
        kills = 0

        def poll(self):
            return None

        def kill(self) -> None:
            self.kills += 1

        def wait(self, timeout=None) -> int:
            if timeout == vv._POST_KILL_WAIT_S:
                raise subprocess.TimeoutExpired(cmd="exe", timeout=timeout)
            return 0

    proc = _Proc()
    monkeypatch.setattr(vv, "_taskkill_tree", lambda _pid: True)
    _ensure_worker_terminated(proc)  # type: ignore[arg-type]
    assert proc.kills == 1


def test_ensure_worker_terminated_kills_twice_when_taskkill_fails_and_wait_times_out(
    monkeypatch,
):
    class _Proc:
        pid = 89
        kills = 0

        def poll(self):
            return None

        def kill(self) -> None:
            self.kills += 1

        def wait(self, timeout=None) -> int:
            if timeout == vv._POST_KILL_WAIT_S:
                raise subprocess.TimeoutExpired(cmd="exe", timeout=timeout)
            return 0

    proc = _Proc()
    monkeypatch.setattr(vv, "_taskkill_tree", lambda _pid: False)
    _ensure_worker_terminated(proc)  # type: ignore[arg-type]
    assert proc.kills == 2


def test_frozen_reexec_cleans_temp_on_nonzero_exit(monkeypatch, tmp_path: Path):
    job_out = tmp_path / "job.npy"

    class _Named:
        def __init__(self, name: str) -> None:
            self.name = name

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            pass

    class _FakeProc:
        pid = 1
        returncode = 1

        def wait(self, timeout=None) -> int:
            return 1

    def _fake_named_tempfile(*, suffix: str, delete: bool):
        job_out.touch()
        return _Named(str(job_out))

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", _fake_named_tempfile)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: _FakeProc())
    with pytest.raises(RuntimeError):
        _run_frozen_reexec_job(
            job="render",
            pdf_path="x.pdf",
            page_index=0,
            dpi=100,
            timeout_s=1,
        )
    assert not job_out.is_file()


def test_write_frame_rejects_payload_over_4096_bytes():
    stream = io.BytesIO()
    with pytest.raises(ValueError, match="job frame too large"):
        _write_frame(stream, b"x" * (_MAX_JOB_FRAME_BYTES + 1))


def test_frozen_worker_drops_stale_reply_id():
    worker = _FrozenJobWorker()
    worker._responses.put(
        json.dumps({"status": "ok", "id": 1}).encode("utf-8")
    )
    worker._responses.put(
        json.dumps({"status": "ok", "id": 2}).encode("utf-8")
    )
    data = worker._await_response(1, 2)
    assert data.get("id") == 2


def test_frozen_worker_respawn_clears_stale_queue():
    worker = _FrozenJobWorker()
    worker._responses.put(
        json.dumps({"status": "ok", "id": 99}).encode("utf-8")
    )
    worker._terminate_locked()
    with pytest.raises(TimeoutError):
        worker._await_response(0.05, 99)


def test_old_reader_eof_does_not_reach_new_queue():
    worker = _FrozenJobWorker()
    old_queue = worker._responses
    worker._reader_generation += 1
    new_queue: queue.Queue[bytes] = queue.Queue()
    worker._responses = new_queue
    old_queue.put(b"")
    old_queue.put(json.dumps({"status": "ok", "id": 1}).encode("utf-8"))
    with pytest.raises(TimeoutError):
        worker._await_response(0.05, 1)
    assert new_queue.empty()


def test_force_kill_wakes_response_waiter():
    worker = _FrozenJobWorker()
    worker._responses = queue.Queue()
    waiter: dict[str, bytes | None] = {"frame": None}

    def wait_for_eof() -> None:
        try:
            waiter["frame"] = worker._responses.get(timeout=2.0)
        except queue.Empty:
            waiter["frame"] = None

    t = threading.Thread(target=wait_for_eof, daemon=True)
    t.start()
    worker.force_kill()
    t.join(timeout=2.0)
    assert waiter["frame"] == b""


def test_spawn_aborts_when_shutting_down_before_live_proc(monkeypatch):
    worker = _FrozenJobWorker()
    worker._shutting_down = True
    terminated: list[int] = []

    class _FakeProc:
        pid = 77

        def poll(self):
            return None

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: _FakeProc())
    monkeypatch.setattr(
        vv,
        "_ensure_worker_terminated",
        lambda proc: terminated.append(proc.pid),
    )
    with pytest.raises(RuntimeError, match="shutting down"):
        worker._spawn()
    assert terminated == [77]


def test_spawn_kills_child_when_ready_line_missing(monkeypatch):
    terminated: list[int] = []

    class _FakeStdout:
        def readline(self) -> bytes:
            return b"not-ready\n"

    class _FakeProc:
        pid = 101
        stdout = _FakeStdout()
        stdin = io.BytesIO()

        def poll(self):
            return None

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: _FakeProc())
    monkeypatch.setattr(
        vv,
        "_ensure_worker_terminated",
        lambda proc: terminated.append(proc.pid),
    )
    worker = _FrozenJobWorker()
    with pytest.raises(RuntimeError, match="ready"):
        worker._spawn()
    assert terminated == [101]
    assert worker._proc is None


def test_frozen_session_clears_global_when_spawn_fails(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    terminated: list[int] = []

    class _FakeStdout:
        def readline(self) -> bytes:
            return b"\n"

    class _FakeProc:
        pid = 202
        stdout = _FakeStdout()
        stdin = io.BytesIO()

        def poll(self):
            return None

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: _FakeProc())
    monkeypatch.setattr(
        vv,
        "_ensure_worker_terminated",
        lambda proc: terminated.append(proc.pid),
    )
    with pytest.raises(RuntimeError, match="ready"):
        with vv.frozen_visual_worker_session():
            pytest.fail("session should not yield")
    assert vv._ACTIVE_FROZEN_WORKER is None
    assert terminated == [202]


def test_frozen_pool_kills_helpers_and_clears_global_when_spawn_fails(
    monkeypatch,
):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    terminated: list[int] = []
    spawn_calls = {"n": 0}

    class _FakeStdout:
        def readline(self) -> bytes:
            return b"READY pid=303\n"

    class _FakeProc:
        pid = 303
        stdout = _FakeStdout()
        stdin = io.BytesIO()

        def poll(self):
            return None

    class _BadStdout:
        def readline(self) -> bytes:
            return b"\n"

    class _BadProc:
        pid = 404
        stdout = _BadStdout()
        stdin = io.BytesIO()

        def poll(self):
            return None

    def popen_side_effect(*_a, **_k):
        spawn_calls["n"] += 1
        return _BadProc() if spawn_calls["n"] > 1 else _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", popen_side_effect)
    monkeypatch.setattr(
        vv,
        "_ensure_worker_terminated",
        lambda proc: terminated.append(proc.pid),
    )
    with pytest.raises(RuntimeError, match="ready"):
        with vv.frozen_visual_workers_pool(2):
            pytest.fail("pool should not yield")
    assert vv._ACTIVE_FROZEN_WORKER_POOL is None
    assert 303 in terminated
    assert 404 in terminated


def test_pages_with_text_diff_after_failed_frozen_session(
    monkeypatch, synthetic_vector_pdf
):
    import drawing_pdf_optimiser.verify_checks as vc
    from contextlib import contextmanager

    from drawing_pdf_optimiser.verify_checks import pages_with_text_diff

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv("DPO_INPROCESS_RENDER", raising=False)
    terminated: list[int] = []

    class _BadStdout:
        def readline(self) -> bytes:
            return b"\n"

    class _BadProc:
        pid = 505
        stdout = _BadStdout()
        stdin = io.BytesIO()

        def poll(self):
            return None

    class _FakeWorker:
        def run_job(self, job, pdf_path, page_index, *, dpi, timeout_s):
            if job == "text_all":
                return ["", ""]
            return ""

        def ensure_ready(self) -> None:
            pass

        def close(self) -> None:
            pass

    bad_popen = True

    def popen_side_effect(*_a, **_k):
        if bad_popen:
            return _BadProc()
        pytest.fail("second session must not spawn")

    monkeypatch.setattr(subprocess, "Popen", popen_side_effect)
    monkeypatch.setattr(
        vv,
        "_ensure_worker_terminated",
        lambda proc: terminated.append(proc.pid),
    )

    with pytest.raises(RuntimeError, match="ready"):
        with vv.frozen_visual_worker_session():
            pytest.fail("first session should fail")
    assert vv._ACTIVE_FROZEN_WORKER is None

    @contextmanager
    def good_session(cancel=None):
        vv._ACTIVE_FROZEN_WORKER = _FakeWorker()
        try:
            yield vv._ACTIVE_FROZEN_WORKER
        finally:
            vv._ACTIVE_FROZEN_WORKER = None

    @contextmanager
    def good_pool(count, cancel=None):
        yield [_FakeWorker() for _ in range(count)]

    bad_popen = False
    monkeypatch.setattr(vc, "frozen_visual_worker_session", good_session)
    monkeypatch.setattr(vc, "frozen_visual_workers_pool", good_pool)
    page_calls = 0

    def counting_page_text(pdf_path: str, page_index: int):
        nonlocal page_calls
        page_calls += 1
        return ""

    monkeypatch.setattr(vc, "page_text_safe", counting_page_text)
    path = str(synthetic_vector_pdf)
    assert pages_with_text_diff(path, path) == []
    assert page_calls == 0


def test_close_does_not_block_while_job_lock_held(monkeypatch):
    worker = _FrozenJobWorker()
    terminated: list[int] = []

    class _FakeProc:
        pid = 4242

        def poll(self):
            return None

    fake = _FakeProc()
    worker._proc = fake  # type: ignore[assignment]
    worker._set_live_proc(fake)  # type: ignore[arg-type]
    monkeypatch.setattr(
        vv, "_ensure_worker_terminated", lambda p: terminated.append(p.pid)
    )
    assert worker._lock.acquire(blocking=False)
    try:
        t0 = time.monotonic()
        worker.close()
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
        assert terminated == [4242]
    finally:
        worker._lock.release()


def test_page_size_cache_evicts_oldest_at_cap(monkeypatch, tmp_path: Path):
    import drawing_pdf_optimiser.visual_verify as vv_mod

    clear_page_size_cache()
    assert vv_mod._PAGE_SIZE_CACHE_MAX == _PAGE_SIZE_CACHE_MAX
    paths: list[Path] = []
    for i in range(_PAGE_SIZE_CACHE_MAX + 1):
        p = tmp_path / f"p{i}.pdf"
        pdf = pikepdf.new()
        pdf.add_blank_page(page_size=(200 + i, 200))
        pdf.save(p)
        pdf.close()
        paths.append(p)
    for p in paths:
        estimated_render_pixels(str(p), 0, 100)
    assert len(vv_mod._PAGE_SIZE_CACHE) == _PAGE_SIZE_CACHE_MAX
    assert vv_mod._page_size_cache_key(str(paths[0])) not in vv_mod._PAGE_SIZE_CACHE


def test_atomic_write_refuses_second_target(tmp_path: Path):
    src = tmp_path / "source.pdf"
    dst = tmp_path / "OUT.pdf"
    src.write_bytes(b"%PDF-1.4\n% test\n")
    atomic_copy_file(str(src), str(dst))
    assert dst.read_bytes() == src.read_bytes()
    dst2 = tmp_path / "out.pdf"
    if os.path.normcase(str(dst)) == os.path.normcase(str(dst2)):
        with pytest.raises(FileExistsError):
            atomic_copy_file(str(src), str(dst2))
    else:
        atomic_copy_file(str(src), str(dst2))
        assert dst2.read_bytes() == src.read_bytes()