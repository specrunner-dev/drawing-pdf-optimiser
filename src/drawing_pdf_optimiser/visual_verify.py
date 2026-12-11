"""Visual verification via pypdfium2 (PDFium)."""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import queue
import random
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

import numpy as np
import pikepdf
import pypdfium2 as pdfium

from .cad_workers import choose_visual_helpers
from .errors import OptimiseCancelled

MAX_RENDER_PIXELS = 30_000_000
_RENDER_TIMEOUT_S = 45
_TEXT_TIMEOUT_S = 45
# A helper that never prints its READY line must not hang the run (or block Cancel).
_HELPER_READY_TIMEOUT_S = 60.0
_HELPER_READY_POLL_S = 0.1

_LAST_FROZEN_WORKER_PID: int | None = None
_FROZEN_WORKER_PROCESS_STARTS = 0
_ACTIVE_FROZEN_WORKER: "_FrozenJobWorker | None" = None
_ACTIVE_FROZEN_WORKER_POOL: list["_FrozenJobWorker"] | None = None
_LAST_FROZEN_VISUAL_POOL_PIDS: list[int] = []
_ACTIVE_VISUAL_POOL: ThreadPoolExecutor | None = None
_MAX_JOB_FRAME_BYTES = 4096
_MAX_REPLY_FRAME_BYTES = 256 * 1024
_MAX_TEXT_ALL_FILE_BYTES = 16 * 1024 * 1024
_PDFIUM_INPROCESS_LOCK = threading.Lock()
_TLS_FROZEN_WORKER = threading.local()
_PAGE_SIZE_CACHE_MAX = 8
_PageSizeCacheKey = tuple[str, int, int]
_PAGE_SIZE_CACHE: dict[_PageSizeCacheKey, list[tuple[float, float, float]]] = {}


def last_frozen_worker_pid() -> int | None:
    return _LAST_FROZEN_WORKER_PID


def frozen_worker_process_starts() -> int:
    return _FROZEN_WORKER_PROCESS_STARTS


def last_frozen_visual_pool_pids() -> list[int]:
    return list(_LAST_FROZEN_VISUAL_POOL_PIDS)


def clear_page_size_cache() -> None:
    _PAGE_SIZE_CACHE.clear()


def _active_frozen_worker() -> "_FrozenJobWorker | None":
    tls = getattr(_TLS_FROZEN_WORKER, "worker", None)
    if tls is not None:
        return tls
    return _ACTIVE_FROZEN_WORKER


def terminate_active_frozen_worker() -> None:
    """Kill any in-flight long-lived PDFium worker (GUI shutdown / atexit)."""
    global _ACTIVE_FROZEN_WORKER, _ACTIVE_FROZEN_WORKER_POOL
    pool = _ACTIVE_FROZEN_WORKER_POOL
    _ACTIVE_FROZEN_WORKER_POOL = None
    if pool is not None:
        for worker in pool:
            try:
                worker.close()
            except Exception:
                pass
    worker = _ACTIVE_FROZEN_WORKER
    if worker is not None:
        try:
            worker.close()
        except Exception:
            pass


def terminate_active_visual_helpers() -> None:
    """Stop unfrozen parallel visual check threads (GUI shutdown / atexit)."""
    global _ACTIVE_VISUAL_POOL
    pool = _ACTIVE_VISUAL_POOL
    _ACTIVE_VISUAL_POOL = None
    if pool is not None:
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass


def _page_size_cache_key(pdf_path: str) -> _PageSizeCacheKey:
    path = os.path.abspath(pdf_path)
    st = os.stat(path)
    return (path, int(st.st_mtime_ns), st.st_size)


def _job_out_meta_path(out: Path) -> Path:
    return out.with_name(out.name + ".worker_meta")


def _reject_symlink_in_path(path: Path, *, label: str) -> None:
    for part in (path, *path.parents):
        if part == part.anchor:
            continue
        try:
            if part.is_symlink():
                raise ValueError(f"{label} must not use a symlink path")
        except OSError:
            raise ValueError(f"{label} path is not valid") from None


def _validated_path_under_system_temp(
    raw: str,
    *,
    suffix: str,
    label: str,
    must_exist: bool = False,
) -> Path:
    out = Path(raw)
    if out.suffix.lower() != suffix.lower():
        raise ValueError(f"{label} must end with {suffix}")
    _reject_symlink_in_path(out, label=label)
    tmp = Path(tempfile.gettempdir()).resolve()
    resolved = out.resolve()
    if resolved != tmp and tmp not in resolved.parents:
        raise ValueError(f"{label} must be under the system temp directory")
    _reject_symlink_in_path(resolved, label=label)
    if must_exist and not resolved.is_file():
        raise ValueError(f"{label} must point to an existing file")
    return resolved


def validated_smoke_pdf_in_path(raw: str) -> Path:
    return _validated_path_under_system_temp(
        raw, suffix=".pdf", label="DPO_SMOKE_PDF", must_exist=True
    )


def validated_smoke_pdf_out_path(raw: str) -> Path:
    return _validated_path_under_system_temp(
        raw, suffix=".pdf", label="DPO_SMOKE_OUT", must_exist=False
    )


def _validated_job_out(raw: str, *, job: str) -> Path:
    if job == "render":
        suffix = ".npy"
    elif job == "text_all":
        suffix = ".json"
    else:
        suffix = ".txt"
    return _validated_path_under_system_temp(raw, suffix=suffix, label="DPO_JOB_OUT")


def validated_smoke_evidence_path(raw: str) -> Path:
    return _validated_path_under_system_temp(
        raw, suffix=".json", label="DPO_SMOKE_EVIDENCE"
    )


_TASKKILL_TIMEOUT_S = 10
_POST_KILL_WAIT_S = 5
_PROC_KILL_WAIT_S = 2
_WIN32_SYSTEM32_FALLBACK = Path(r"C:\Windows\System32")


def _windows_system32_dir() -> Path:
    if sys.platform != "win32":
        return _WIN32_SYSTEM32_FALLBACK
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(260)
        n = ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf))
        if 0 < n < len(buf):
            return Path(buf.value).resolve()
    except (AttributeError, OSError, ValueError):
        pass
    return _WIN32_SYSTEM32_FALLBACK


def _windows_taskkill_exe() -> Path:
    return _windows_system32_dir() / "taskkill.exe"


def _no_window_creationflags() -> int:
    """CREATE_NO_WINDOW on Windows so a child never opens a console window."""
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return subprocess.CREATE_NO_WINDOW
    return 0


def _taskkill_tree(pid: int) -> bool:
    """Run taskkill /T; return True when the tool ran successfully."""
    if sys.platform != "win32":
        import signal

        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except OSError:
            return False
    exe = _windows_taskkill_exe()
    if not exe.is_file():
        return False
    try:
        completed = subprocess.run(
            [str(exe), "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            check=False,
            timeout=_TASKKILL_TIMEOUT_S,
            creationflags=_no_window_creationflags(),
        )
        return completed.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _proc_kill(proc: subprocess.Popen[bytes]) -> None:
    try:
        proc.kill()
    except OSError:
        pass


def _ensure_worker_terminated(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if not _taskkill_tree(proc.pid):
        _proc_kill(proc)
    try:
        proc.wait(timeout=_POST_KILL_WAIT_S)
    except subprocess.TimeoutExpired:
        _proc_kill(proc)
        try:
            proc.wait(timeout=_PROC_KILL_WAIT_S)
        except subprocess.TimeoutExpired:
            pass


@dataclass(frozen=True)
class VisualLimits:
    grey_tolerance: int = 16
    max_px_not_explained_1px: int = 500
    max_dark_displacement_mm: float | None = None
    verify_dpi: int = 100


@dataclass
class PageVisualResult:
    page: int
    ok: bool
    text_same: bool
    px_not_explained: int
    max_px_diff: int
    max_disp_mm: float | None
    reason: str
    skipped_render: bool = False


def sample_page_numbers(n_pages: int, *, seed: int = 7) -> list[int]:
    fixed = [p for p in (1, 11, 30, 47, 53, 96) if p <= n_pages]
    rest = [p for p in range(1, n_pages + 1) if p not in fixed]
    if n_pages <= 24:
        return list(range(1, n_pages + 1))
    random.Random(seed).shuffle(rest)
    return sorted(set(fixed + rest[:20]))


def _page_size_pts(pdf_path: str, page_index: int) -> tuple[float, float, float]:
    sizes = _ensure_page_sizes(pdf_path)
    return sizes[page_index]


def _ensure_page_sizes(pdf_path: str) -> list[tuple[float, float, float]]:
    key = _page_size_cache_key(pdf_path)
    cached = _PAGE_SIZE_CACHE.get(key)
    if cached is not None:
        return cached
    sizes: list[tuple[float, float, float]] = []
    with pikepdf.open(pdf_path) as pdf:
        for page in pdf.pages:
            box = page.obj.get("/MediaBox", page.MediaBox)
            w = abs(float(box[2]) - float(box[0]))
            h = abs(float(box[3]) - float(box[1]))
            user_unit = float(page.obj.get("/UserUnit", 1) or 1)
            sizes.append((w * user_unit, h * user_unit, user_unit))
    if len(_PAGE_SIZE_CACHE) >= _PAGE_SIZE_CACHE_MAX:
        oldest = next(iter(_PAGE_SIZE_CACHE))
        del _PAGE_SIZE_CACHE[oldest]
    _PAGE_SIZE_CACHE[key] = sizes
    return sizes


def _read_exact(stream: Any, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            raise EOFError("unexpected end of worker stream")
        buf.extend(chunk)
    return bytes(buf)


def _write_frame(stream: Any, payload: bytes) -> None:
    if len(payload) > _MAX_JOB_FRAME_BYTES:
        raise ValueError("job frame too large")
    stream.write(len(payload).to_bytes(4, "big"))
    stream.write(payload)
    stream.flush()


def _read_frame(
    stream: Any,
    *,
    max_bytes: int = _MAX_JOB_FRAME_BYTES,
) -> bytes:
    n = int.from_bytes(_read_exact(stream, 4), "big")
    if n <= 0 or n > max_bytes:
        raise ValueError("invalid job frame length")
    return _read_exact(stream, n)


def _load_text_all_payload(path: Path) -> list[str]:
    size = path.stat().st_size
    if size > _MAX_TEXT_ALL_FILE_BYTES:
        raise RuntimeError("text payload too large")
    raw = path.read_text(encoding="utf-8")
    if len(raw.encode("utf-8")) > _MAX_TEXT_ALL_FILE_BYTES:
        raise RuntimeError("text payload too large")
    data = json.loads(raw)
    if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
        raise RuntimeError("PDFium job returned bad text payload")
    return data


def _pdf_all_text_inprocess(pdf_path: str) -> list[str]:
    with _PDFIUM_INPROCESS_LOCK:
        doc = pdfium.PdfDocument(pdf_path)
        try:
            return [
                (doc[i].get_textpage().get_text_bounded() or "") for i in range(len(doc))
            ]
        finally:
            doc.close()


def _execute_isolated_job(
    job: str,
    pdf_path: str,
    page_index: int,
    out: Path,
    dpi: int | None,
) -> None:
    if job == "render":
        arr = _render_grey_inprocess(pdf_path, page_index, dpi or 100)
        np.save(out, arr, allow_pickle=False)
    elif job == "text":
        text = _page_text_inprocess(pdf_path, page_index)
        out.write_text(text, encoding="utf-8")
    elif job == "text_all":
        texts = _pdf_all_text_inprocess(pdf_path)
        payload = json.dumps(texts, ensure_ascii=True)
        if len(payload.encode("utf-8")) > _MAX_TEXT_ALL_FILE_BYTES:
            raise ValueError("text payload too large")
        out.write_text(payload, encoding="utf-8")
    else:
        raise ValueError(f"unknown isolated job {job!r}")


def _worker_reply_json(
    *,
    status: str,
    req_id: int | None = None,
    msg: str | None = None,
) -> bytes:
    body: dict[str, Any] = {"status": status}
    if req_id is not None:
        body["id"] = req_id
    if msg is not None:
        body["msg"] = msg
    return json.dumps(body, ensure_ascii=True).encode("utf-8")


def run_frozen_worker_loop() -> None:
    """Long-lived PyInstaller child: framed PDFium jobs on stdin/stdout."""
    stdout = sys.stdout.buffer
    stdin = sys.stdin.buffer
    stdout.write(f"READY pid={os.getpid()}\n".encode("ascii"))
    stdout.flush()
    while True:
        try:
            body = _read_frame(stdin)
        except EOFError:
            break
        req_id: int | None = None
        try:
            req = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            _write_frame(stdout, _worker_reply_json(status="err", msg="bad request"))
            continue
        job = req.get("job")
        if "id" in req:
            try:
                req_id = int(req["id"])
            except (TypeError, ValueError):
                _write_frame(
                    stdout, _worker_reply_json(status="err", msg="bad request id")
                )
                continue
        if job == "quit":
            _write_frame(stdout, _worker_reply_json(status="ok", req_id=req_id))
            break
        if job not in ("render", "text", "text_all"):
            _write_frame(
                stdout,
                _worker_reply_json(status="err", req_id=req_id, msg="unknown job"),
            )
            continue
        if req_id is None:
            _write_frame(
                stdout,
                _worker_reply_json(status="err", msg="missing request id"),
            )
            continue
        try:
            pdf_path = str(req.get("pdf", ""))
            page_index = int(req.get("page", 0))
            dpi = int(req["dpi"]) if job == "render" else None
            out = _validated_job_out(str(req.get("out", "")), job=job)
            if job == "text_all":
                page_index = 0
        except (TypeError, ValueError) as exc:
            _write_frame(
                stdout,
                _worker_reply_json(status="err", req_id=req_id, msg=str(exc)),
            )
            continue
        try:
            _execute_isolated_job(job, pdf_path, page_index, out, dpi)
            meta = _job_out_meta_path(out)
            meta.write_text(f"pid={os.getpid()}\n", encoding="utf-8")
            _write_frame(stdout, _worker_reply_json(status="ok", req_id=req_id))
        except Exception as exc:
            out.unlink(missing_ok=True)
            _job_out_meta_path(out).unlink(missing_ok=True)
            _write_frame(
                stdout,
                _worker_reply_json(status="err", req_id=req_id, msg=str(exc)),
            )


def estimated_render_pixels(pdf_path: str, page_index: int, dpi: int) -> int:
    w_pt, h_pt, _ = _page_size_pts(pdf_path, page_index)
    w_px = w_pt * dpi / 72.0
    h_px = h_pt * dpi / 72.0
    return int(w_px * h_px)


def _dilate(a: np.ndarray, fn) -> np.ndarray:
    p = np.pad(a, 1, mode="edge")
    r = a.copy()
    for dy in (0, 1, 2):
        for dx in (0, 1, 2):
            r = fn(r, p[dy : dy + a.shape[0], dx : dx + a.shape[1]])
    return r


def _compare_grey(ref: np.ndarray, cand: np.ndarray, *, tol: int = 16) -> dict[str, int]:
    if ref.shape != cand.shape:
        return {"shape_mismatch": 1, "px_not_explained_by_1px_shift": 10**9, "max": 255}
    d = np.abs(ref.astype(np.int16) - cand.astype(np.int16))
    lo = _dilate(ref, np.minimum).astype(np.int16)
    hi = _dilate(ref, np.maximum).astype(np.int16)
    c = cand.astype(np.int16)
    untol = int(((c < lo - tol) | (c > hi + tol)).sum())
    return {
        "px_diff": int((d > 0).sum()),
        "max": int(d.max()),
        "px_not_explained_by_1px_shift": untol,
    }


def _render_grey_inprocess(pdf_path: str, page_index: int, dpi: int) -> np.ndarray:
    with _PDFIUM_INPROCESS_LOCK:
        doc = pdfium.PdfDocument(pdf_path)
        try:
            page = doc[page_index]
            scale = dpi / 72.0
            bitmap = page.render(scale=scale, rev_byteorder=True)
            pil = bitmap.to_pil().convert("L")
            return np.asarray(pil, dtype=np.uint8)
        finally:
            doc.close()


def _page_text_inprocess(pdf_path: str, page_index: int) -> str:
    with _PDFIUM_INPROCESS_LOCK:
        doc = pdfium.PdfDocument(pdf_path)
        try:
            tp = doc[page_index].get_textpage()
            return tp.get_text_bounded() or ""
        finally:
            doc.close()


def run_frozen_isolated_worker_if_requested() -> None:
    """PyInstaller child: long-lived worker or one-shot job (no multiprocessing.spawn)."""
    if os.environ.get("DPO_ISOLATED_WORKER") == "1":
        run_frozen_worker_loop()
        os._exit(0)
    mode = os.environ.get("DPO_ISOLATED_JOB")
    if mode not in ("render", "text"):
        return
    out: Path | None = None
    meta: Path | None = None
    try:
        pdf_path = os.environ.get("DPO_JOB_PDF", "")
        page_index = int(os.environ.get("DPO_JOB_PAGE", "0"))
        out = _validated_job_out(os.environ.get("DPO_JOB_OUT", ""), job=mode)
        meta = _job_out_meta_path(out)
        if mode == "render":
            dpi = int(os.environ.get("DPO_JOB_DPI", "100"))
            arr = _render_grey_inprocess(pdf_path, page_index, dpi)
            np.save(out, arr)
        else:
            text = _page_text_inprocess(pdf_path, page_index)
            out.write_text(text, encoding="utf-8")
        meta.write_text(f"pid={os.getpid()}\n", encoding="utf-8")
    except Exception:
        if out is not None:
            out.write_text("ERR:worker", encoding="utf-8")
        os._exit(1)
    os._exit(0)


class _FrozenJobWorker:
    """One long-lived frozen child process for many PDFium jobs."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None
        self._live_proc: subprocess.Popen[bytes] | None = None
        self.child_pid: int | None = None
        self._responses: queue.Queue[bytes] = queue.Queue()
        self._reader: threading.Thread | None = None
        self._reader_generation = 0
        self._next_job_id = 0
        self._lock = threading.Lock()
        self._kill_lock = threading.Lock()
        self._shutting_down = False
        self._cancel: Callable[[], bool] | None = None

    def _reader_loop(
        self,
        generation: int,
        responses: queue.Queue[bytes],
        proc: subprocess.Popen[bytes],
    ) -> None:
        if proc.stdout is None:
            return
        try:
            while proc.poll() is None and self._reader_generation == generation:
                frame = _read_frame(proc.stdout, max_bytes=_MAX_REPLY_FRAME_BYTES)
                if self._reader_generation != generation:
                    return
                responses.put(frame)
        except Exception:
            pass
        if self._reader_generation == generation:
            responses.put(b"")

    def _set_live_proc(self, proc: subprocess.Popen[bytes] | None) -> None:
        with self._kill_lock:
            self._live_proc = proc

    def force_kill(self) -> None:
        """Kill the worker child immediately without waiting on the job lock."""
        self._reader_generation += 1
        wake_queue = self._responses
        with self._kill_lock:
            proc = self._live_proc
        wake_queue.put(b"")
        if proc is not None and proc.poll() is None:
            _ensure_worker_terminated(proc)

    def _wait_ready_line(
        self,
        proc: subprocess.Popen[bytes],
        cancel: Callable[[], bool] | None = None,
    ) -> bytes:
        """Read the helper's READY line without blocking forever.

        The blocking readline runs on a daemon thread; this waits up to
        _HELPER_READY_TIMEOUT_S, checking Cancel, shutdown and an early exit of the helper.
        On timeout or Cancel the caller's except block kills the helper, which ends the read."""
        from .errors import OptimiseCancelled

        box: queue.Queue[bytes] = queue.Queue(maxsize=1)

        def _read() -> None:
            try:
                line = proc.stdout.readline() if proc.stdout is not None else b""
            except Exception:
                line = b""
            box.put(line)

        threading.Thread(target=_read, name="dpo-helper-ready", daemon=True).start()
        deadline = time.monotonic() + _HELPER_READY_TIMEOUT_S
        generation = self._reader_generation
        while True:
            try:
                return box.get(timeout=_HELPER_READY_POLL_S)
            except queue.Empty:
                pass
            if cancel is not None and cancel():
                raise OptimiseCancelled()
            if self._shutting_down or self._reader_generation != generation:
                raise RuntimeError("PDFium worker is shutting down")
            if proc.poll() is not None:
                try:  # exited: take whatever it printed, if anything
                    return box.get(timeout=1.0)
                except queue.Empty:
                    return b""
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"PDFium worker did not become ready within {_HELPER_READY_TIMEOUT_S:g} s"
                )

    def _spawn(self, cancel: Callable[[], bool] | None = None) -> None:
        global _LAST_FROZEN_WORKER_PID, _FROZEN_WORKER_PROCESS_STARTS
        self._terminate_locked()
        _FROZEN_WORKER_PROCESS_STARTS += 1
        _LAST_FROZEN_WORKER_PID = None
        env = os.environ.copy()
        env["DPO_ISOLATED_WORKER"] = "1"
        env.pop("DPO_ISOLATED_JOB", None)
        env.pop("DPO_FROZEN_SPAWN_SMOKE", None)
        env.pop("DPO_SHIPPED_EXE_SMOKE", None)
        env.pop("DPO_INPROCESS_RENDER", None)
        proc = subprocess.Popen(
            [sys.executable],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            creationflags=_no_window_creationflags(),
        )
        if self._shutting_down:
            _ensure_worker_terminated(proc)
            raise RuntimeError("PDFium worker is shutting down")
        try:
            self._proc = proc
            self._set_live_proc(proc)
            assert proc.stdout is not None
            ready = self._wait_ready_line(proc, cancel)
            if not ready.startswith(b"READY "):
                raise RuntimeError("PDFium worker did not become ready")
            for part in ready.decode("ascii", errors="replace").strip().split():
                if part.startswith("pid="):
                    try:
                        pid = int(part[4:])
                        self.child_pid = pid
                        _LAST_FROZEN_WORKER_PID = pid
                    except ValueError:
                        pass
            generation = self._reader_generation
            responses = self._responses
            self._reader = threading.Thread(
                target=self._reader_loop,
                args=(generation, responses, proc),
                daemon=True,
            )
            self._reader.start()
        except Exception:
            _ensure_worker_terminated(proc)
            self._proc = None
            self._set_live_proc(None)
            raise

    def _send_request(self, payload: bytes) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise RuntimeError("PDFium worker is not running")
        _write_frame(proc.stdin, payload)

    def _await_response(
        self,
        timeout_s: int,
        expected_id: int | None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("PDFium job timed out") from None
            try:
                frame = self._responses.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError("PDFium job timed out") from None
            if not frame:
                raise RuntimeError("PDFium worker exited unexpectedly")
            try:
                data = json.loads(frame.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError("PDFium worker returned bad response") from exc
            if not isinstance(data, dict):
                raise RuntimeError("PDFium worker returned bad response")
            if expected_id is not None and data.get("id") != expected_id:
                continue
            return data

    def _terminate_locked(self) -> None:
        self._reader_generation += 1
        proc = self._proc
        if proc is not None and proc.poll() is None:
            _ensure_worker_terminated(proc)
        self._proc = None
        self._set_live_proc(None)
        self._responses = queue.Queue()

    def ensure_ready(self, cancel: Callable[[], bool] | None = None) -> None:
        """Start the helper child once so later jobs reuse the same process."""
        with self._lock:
            self._cancel = cancel
            if self._shutting_down:
                raise RuntimeError("PDFium worker is shutting down")
            if self._proc is None or self._proc.poll() is not None:
                self._spawn(self._cancel)

    @property
    def job_count(self) -> int:
        return self._next_job_id

    def run_job(
        self,
        job: str,
        pdf_path: str,
        page_index: int,
        *,
        dpi: int | None,
        timeout_s: int,
    ) -> Any:
        with self._lock:
            if self._cancel is not None and self._cancel():
                raise OptimiseCancelled()
            if self._proc is None or self._proc.poll() is not None:
                self._spawn(self._cancel)
            if job == "render":
                suffix = ".npy"
            elif job == "text_all":
                suffix = ".json"
            else:
                suffix = ".txt"
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
                out = Path(tf.name)
            meta = _job_out_meta_path(out)
            self._next_job_id += 1
            job_id = self._next_job_id
            req = {
                "id": job_id,
                "job": job,
                "pdf": pdf_path,
                "page": page_index,
                "out": str(out),
            }
            if job == "render":
                req["dpi"] = int(dpi or 100)
            if job == "text_all":
                req["page"] = 0
            payload = json.dumps(req, ensure_ascii=True).encode("utf-8")
            if len(payload) > _MAX_JOB_FRAME_BYTES:
                out.unlink(missing_ok=True)
                meta.unlink(missing_ok=True)
                raise ValueError("job request too large")
            try:
                self._send_request(payload)
                data = self._await_response(timeout_s, job_id)
                if data.get("status") != "ok":
                    msg = str(data.get("msg", "worker error"))
                    raise RuntimeError(msg)
                if not out.is_file():
                    raise RuntimeError("PDFium job produced no data")
                if meta.is_file():
                    global _LAST_FROZEN_WORKER_PID
                    for line in meta.read_text(encoding="utf-8").splitlines():
                        if line.startswith("pid="):
                            try:
                                _LAST_FROZEN_WORKER_PID = int(line[4:].strip())
                            except ValueError:
                                pass
                if job == "render":
                    return np.load(out, allow_pickle=False)
                if job == "text_all":
                    return _load_text_all_payload(out)
                text = out.read_text(encoding="utf-8")
                if text.startswith("ERR:"):
                    raise RuntimeError(text[4:])
                return text
            except (TimeoutError, RuntimeError, OSError, ValueError):
                self._terminate_locked()
                raise
            finally:
                out.unlink(missing_ok=True)
                meta.unlink(missing_ok=True)

    def close(self) -> None:
        self._shutting_down = True
        self.force_kill()
        if self._lock.acquire(blocking=False):
            try:
                self._proc = None
                self._set_live_proc(None)
                self._responses = queue.Queue()
            finally:
                self._lock.release()


@contextmanager
def frozen_visual_worker_session(
    cancel: Callable[[], bool] | None = None,
) -> Iterator[_FrozenJobWorker | None]:
    global _ACTIVE_FROZEN_WORKER
    if not getattr(sys, "frozen", False):
        yield None
        return
    worker = _FrozenJobWorker()
    try:
        _ACTIVE_FROZEN_WORKER = worker
        worker.ensure_ready(cancel)
        yield worker
    finally:
        _ACTIVE_FROZEN_WORKER = None
        worker.close()


@contextmanager
def frozen_visual_workers_pool(
    count: int,
    cancel: Callable[[], bool] | None = None,
) -> Iterator[list[_FrozenJobWorker]]:
    """Up to `count` long-lived frozen PDFium workers for parallel visual checks."""
    global _ACTIVE_FROZEN_WORKER_POOL, _LAST_FROZEN_VISUAL_POOL_PIDS
    if not getattr(sys, "frozen", False) or count < 1:
        yield []
        return
    workers = [_FrozenJobWorker() for _ in range(count)]
    try:
        _ACTIVE_FROZEN_WORKER_POOL = workers
        for worker in workers:
            worker.ensure_ready(cancel)
        yield workers
    except Exception:
        _ACTIVE_FROZEN_WORKER_POOL = None
        for worker in workers:
            try:
                worker.force_kill()
            except Exception:
                pass
        raise
    finally:
        _LAST_FROZEN_VISUAL_POOL_PIDS = [
            w.child_pid for w in workers if w.child_pid is not None
        ]
        _ACTIVE_FROZEN_WORKER_POOL = None
        for worker in workers:
            try:
                worker.close()
            except Exception:
                pass


def _run_frozen_reexec_job(
    *,
    job: str,
    pdf_path: str,
    page_index: int,
    dpi: int | None,
    timeout_s: int,
) -> Any:
    global _LAST_FROZEN_WORKER_PID
    if not getattr(sys, "frozen", False):
        raise RuntimeError("frozen re-exec requested outside frozen build")
    _LAST_FROZEN_WORKER_PID = None
    suffix = ".npy" if job == "render" else ".txt"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
        out = Path(tf.name)
    meta = _job_out_meta_path(out)
    env = os.environ.copy()
    env["DPO_ISOLATED_JOB"] = job
    env["DPO_JOB_PDF"] = pdf_path
    env["DPO_JOB_PAGE"] = str(page_index)
    env["DPO_JOB_OUT"] = str(out)
    env.pop("DPO_FROZEN_SPAWN_SMOKE", None)
    env.pop("DPO_SHIPPED_EXE_SMOKE", None)
    env.pop("DPO_INPROCESS_RENDER", None)
    if job == "render":
        env["DPO_JOB_DPI"] = str(dpi or 100)
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            [sys.executable],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_no_window_creationflags(),
        )
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _ensure_worker_terminated(proc)
            raise TimeoutError("PDFium job timed out") from None
        if proc.returncode != 0:
            raise RuntimeError(f"isolated worker exited {proc.returncode}")
        if not out.is_file():
            raise RuntimeError("PDFium job produced no data")
        if meta.is_file():
            for line in meta.read_text(encoding="utf-8").splitlines():
                if line.startswith("pid="):
                    try:
                        _LAST_FROZEN_WORKER_PID = int(line[4:].strip())
                    except ValueError:
                        pass
        if job == "render":
            payload = np.load(out, allow_pickle=False)
        else:
            text = out.read_text(encoding="utf-8")
            if text.startswith("ERR:"):
                raise RuntimeError(text[4:])
            payload = text
        return payload
    finally:
        out.unlink(missing_ok=True)
        meta.unlink(missing_ok=True)


def _run_spawn_job(
    target: Callable[..., None],
    args: tuple[Any, ...],
    *,
    timeout_s: int,
) -> Any:
    parent, child = mp.Pipe(duplex=False)
    proc = mp.get_context("spawn").Process(target=target, args=(*args, child))
    proc.start()
    child.close()
    if not parent.poll(timeout_s):
        if proc.is_alive():
            proc.kill()
        proc.join()
        parent.close()
        raise TimeoutError("PDFium job timed out")
    kind, payload = parent.recv()
    parent.close()
    if proc.is_alive():
        proc.join(timeout=5)
    if kind == "err":
        raise RuntimeError(payload)
    return payload


def _render_worker(
    pdf_path: str, page_index: int, dpi: int, conn
) -> None:
    try:
        arr = _render_grey_inprocess(pdf_path, page_index, dpi)
        conn.send(("ok", arr))
    except Exception as exc:
        conn.send(("err", str(exc)))
    finally:
        conn.close()


def _text_worker(pdf_path: str, page_index: int, conn) -> None:
    try:
        text = _page_text_inprocess(pdf_path, page_index)
        conn.send(("ok", text))
    except Exception as exc:
        conn.send(("err", str(exc)))
    finally:
        conn.close()


def render_grey_safe(pdf_path: str, page_index: int, dpi: int) -> np.ndarray | None:
    px = estimated_render_pixels(pdf_path, page_index, dpi)
    if px > MAX_RENDER_PIXELS or px <= 0:
        return None
    if os.environ.get("DPO_INPROCESS_RENDER") == "1":
        try:
            return _render_grey_inprocess(pdf_path, page_index, dpi)
        except Exception:
            return None
    try:
        if getattr(sys, "frozen", False):
            worker = _active_frozen_worker()
            if worker is not None:
                return worker.run_job(
                    "render",
                    pdf_path,
                    page_index,
                    dpi=dpi,
                    timeout_s=_RENDER_TIMEOUT_S,
                )
            return _run_frozen_reexec_job(
                job="render",
                pdf_path=pdf_path,
                page_index=page_index,
                dpi=dpi,
                timeout_s=_RENDER_TIMEOUT_S,
            )
        return _run_spawn_job(
            _render_worker,
            (pdf_path, page_index, dpi),
            timeout_s=_RENDER_TIMEOUT_S,
        )
    except OptimiseCancelled:
        raise
    except Exception:
        return None


def _text_all_timeout_s(pdf_path: str) -> int:
    try:
        with pikepdf.open(pdf_path) as pdf:
            n = len(pdf.pages)
    except Exception:
        n = 1
    return max(_TEXT_TIMEOUT_S, min(600, _TEXT_TIMEOUT_S + n * 2))


def pdf_all_texts_safe(pdf_path: str) -> list[str] | None:
    timeout_s = _text_all_timeout_s(pdf_path)
    if os.environ.get("DPO_INPROCESS_RENDER") == "1":
        try:
            return _pdf_all_text_inprocess(pdf_path)
        except Exception:
            return None
    try:
        if getattr(sys, "frozen", False):
            worker = _active_frozen_worker()
            if worker is not None:
                return worker.run_job(
                    "text_all",
                    pdf_path,
                    0,
                    dpi=None,
                    timeout_s=timeout_s,
                )
            return None
        return _pdf_all_text_inprocess(pdf_path)
    except OptimiseCancelled:
        raise
    except Exception:
        return None


def page_text_safe(pdf_path: str, page_index: int) -> str | None:
    if os.environ.get("DPO_INPROCESS_RENDER") == "1":
        try:
            return _page_text_inprocess(pdf_path, page_index)
        except Exception:
            return None
    try:
        if getattr(sys, "frozen", False):
            worker = _active_frozen_worker()
            if worker is not None:
                return worker.run_job(
                    "text",
                    pdf_path,
                    page_index,
                    dpi=None,
                    timeout_s=_TEXT_TIMEOUT_S,
                )
            return _run_frozen_reexec_job(
                job="text",
                pdf_path=pdf_path,
                page_index=page_index,
                dpi=None,
                timeout_s=_TEXT_TIMEOUT_S,
            )
        return _run_spawn_job(
            _text_worker,
            (pdf_path, page_index),
            timeout_s=_TEXT_TIMEOUT_S,
        )
    except OptimiseCancelled:
        raise
    except Exception:
        return None


def _approx_max_displacement_mm(ref: np.ndarray, cand: np.ndarray, dpi: int) -> float:
    ri = ref < 128
    cl = cand < 224
    if not ri.any():
        return 0.0
    max_miss_px = 0
    radius = max(3, int(dpi / 50))
    coords = np.argwhere(ri)
    step = max(1, len(coords) // 4000)
    for y, x in coords[::step]:
        y0, y1 = max(0, y - radius), min(ref.shape[0], y + radius + 1)
        x0, x1 = max(0, x - radius), min(ref.shape[1], x + radius + 1)
        if cl[y0:y1, x0:x1].any():
            continue
        max_miss_px = max(max_miss_px, radius)
    return max_miss_px * 25.4 / dpi


def _page_text_same(ref_path: str, cand_path: str, page_index: int) -> bool:
    tr = page_text_safe(ref_path, page_index)
    tc = page_text_safe(cand_path, page_index)
    if tr is None or tc is None:
        return False
    return tr == tc


def check_page_visual(
    ref_path: str,
    cand_path: str,
    page_number: int,
    limits: VisualLimits,
    *,
    compare_sample_text: bool = True,
) -> PageVisualResult:
    idx = page_number - 1
    if compare_sample_text:
        text_same = _page_text_same(ref_path, cand_path, idx)
    else:
        text_same = True
    skipped = False
    try:
        if (
            estimated_render_pixels(ref_path, idx, limits.verify_dpi)
            > MAX_RENDER_PIXELS
            or estimated_render_pixels(cand_path, idx, limits.verify_dpi)
            > MAX_RENDER_PIXELS
        ):
            skipped = True
            return PageVisualResult(
                page=page_number,
                ok=False,
                text_same=text_same,
                px_not_explained=0,
                max_px_diff=0,
                max_disp_mm=None,
                reason="render skipped (page too large)",
                skipped_render=True,
            )
        ref_g = render_grey_safe(ref_path, idx, limits.verify_dpi)
        cand_g = render_grey_safe(cand_path, idx, limits.verify_dpi)
        if ref_g is None or cand_g is None:
            skipped = True
            return PageVisualResult(
                page=page_number,
                ok=False,
                text_same=text_same,
                px_not_explained=0,
                max_px_diff=0,
                max_disp_mm=None,
                reason="render failed",
                skipped_render=True,
            )
    except Exception:
        return PageVisualResult(
            page=page_number,
            ok=False,
            text_same=text_same,
            px_not_explained=0,
            max_px_diff=0,
            max_disp_mm=None,
            reason="render failed",
            skipped_render=skipped,
        )

    cmp = _compare_grey(ref_g, cand_g, tol=limits.grey_tolerance)
    disp_mm = _approx_max_displacement_mm(ref_g, cand_g, limits.verify_dpi)

    ok = text_same
    reason = ""
    if not text_same:
        reason = "text differs"
    elif cmp.get("shape_mismatch"):
        ok = False
        reason = "render size mismatch"
    elif cmp["px_not_explained_by_1px_shift"] > limits.max_px_not_explained_1px:
        ok = False
        reason = "render beyond 1 px tolerance"
    elif (
        limits.max_dark_displacement_mm is not None
        and disp_mm > limits.max_dark_displacement_mm
    ):
        ok = False
        reason = f"linework displacement {disp_mm:.2f} mm"

    return PageVisualResult(
        page=page_number,
        ok=ok,
        text_same=text_same,
        px_not_explained=int(cmp.get("px_not_explained_by_1px_shift", 0)),
        max_px_diff=int(cmp.get("max", 0)),
        max_disp_mm=round(disp_mm, 4),
        reason=reason,
        skipped_render=False,
    )


def shipped_smoke_force_visual_helpers() -> int | None:
    """CI shipped-exe smoke only: bypass budget when DPO_SHIPPED_EXE_SMOKE is set."""
    if not getattr(sys, "frozen", False):
        return None
    if os.environ.get("DPO_SHIPPED_EXE_SMOKE") != "1":
        return None
    raw = os.environ.get("DPO_SMOKE_FORCE_VISUAL_HELPERS")
    if raw is None:
        return None
    try:
        n = int(raw)
    except ValueError:
        return None
    if n < 2:
        return None
    return min(4, n)


def resolve_visual_helpers_for_find_failing() -> int:
    helpers = choose_visual_helpers()
    frozen = getattr(sys, "frozen", False)
    forced = shipped_smoke_force_visual_helpers()
    if forced is not None:
        return forced
    if os.environ.get("DPO_SMOKE_VISUAL_POOL") == "1" and frozen and helpers >= 2:
        return min(4, max(2, helpers))
    return helpers


def find_failing_pages(
    ref_path: str,
    cand_path: str,
    limits: VisualLimits,
    *,
    pages: list[int] | None = None,
    progress: Callable[[float, str], None] | None = None,
    cancel: Callable[[], bool] | None = None,
    compare_sample_text: bool = True,
) -> tuple[list[int], list[PageVisualResult]]:
    from .errors import OptimiseCancelled

    n = len(_ensure_page_sizes(cand_path))
    page_list = pages if pages is not None else sample_page_numbers(n)
    n_check = len(page_list)
    results: list[PageVisualResult] = []
    helpers = resolve_visual_helpers_for_find_failing()
    frozen = getattr(sys, "frozen", False)
    use_parallel = helpers > 1
    completed = 0
    _thread_frozen: dict[int, _FrozenJobWorker] = {}
    _thread_frozen_lock = threading.Lock()

    def _bump_progress() -> None:
        nonlocal completed
        completed += 1
        if progress:
            progress(
                completed / n_check,
                f"Checking pages ({completed} of {n_check})",
            )

    def _assign_frozen_worker(
        workers: list[_FrozenJobWorker],
    ) -> _FrozenJobWorker:
        tid = threading.get_ident()
        with _thread_frozen_lock:
            if tid not in _thread_frozen:
                _thread_frozen[tid] = workers[len(_thread_frozen) % len(workers)]
            return _thread_frozen[tid]

    def _check_page(
        page_number: int,
        workers: list[_FrozenJobWorker] | None,
    ) -> PageVisualResult:
        if workers:
            _TLS_FROZEN_WORKER.worker = _assign_frozen_worker(workers)
        try:
            return check_page_visual(
                ref_path,
                cand_path,
                page_number,
                limits,
                compare_sample_text=compare_sample_text,
            )
        finally:
            if workers:
                _TLS_FROZEN_WORKER.worker = None

    def _run_serial(workers: list[_FrozenJobWorker] | None) -> None:
        for i, p in enumerate(page_list):
            if cancel and cancel():
                raise OptimiseCancelled()
            if progress:
                progress(
                    (i + 1) / n_check,
                    f"Checking page {p} ({i + 1} of {n_check})",
                )
            results.append(_check_page(p, workers))

    def _run_parallel(workers: list[_FrozenJobWorker] | None) -> None:
        from concurrent.futures import as_completed

        global _ACTIVE_VISUAL_POOL
        pending: dict = {}
        with ThreadPoolExecutor(max_workers=helpers) as pool:
            _ACTIVE_VISUAL_POOL = pool
            try:
                for p in page_list:
                    if cancel and cancel():
                        raise OptimiseCancelled()
                    fut = pool.submit(_check_page, p, workers)
                    pending[fut] = p
                for fut in as_completed(pending):
                    if cancel and cancel():
                        raise OptimiseCancelled()
                    results.append(fut.result())
                    _bump_progress()
            finally:
                if _ACTIVE_VISUAL_POOL is pool:
                    _ACTIVE_VISUAL_POOL = None
        results.sort(key=lambda r: r.page)

    if use_parallel and frozen:
        with frozen_visual_workers_pool(helpers, cancel=cancel) as workers:
            _run_parallel(workers)
    elif use_parallel:
        _run_parallel(None)
    elif frozen:
        with frozen_visual_worker_session(cancel=cancel):
            _run_serial(None)
    else:
        _run_serial(None)
    failed = [r.page for r in results if not r.ok]
    return failed, results


def limits_for_preset(preset: str) -> VisualLimits:
    if preset == "good":
        return VisualLimits(
            max_px_not_explained_1px=500,
            max_dark_displacement_mm=None,
            verify_dpi=100,
        )
    if preset == "better":
        return VisualLimits(
            max_px_not_explained_1px=12_000,
            max_dark_displacement_mm=2.5,
            verify_dpi=100,
        )
    return VisualLimits(
        max_px_not_explained_1px=20_000,
        max_dark_displacement_mm=2.5,
        verify_dpi=100,
    )