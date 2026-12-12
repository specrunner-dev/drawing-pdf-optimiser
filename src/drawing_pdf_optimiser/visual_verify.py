"""Visual verification via pypdfium2 (PDFium)."""
from __future__ import annotations

import json
import logging
import math
import multiprocessing as mp
import os
import queue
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
# A process-pool page check gets the render timeout plus the text timeout to
# produce its result; past that the page fails closed (see _run_process_pool).
_CHECK_PAGE_DEADLINE_S = _RENDER_TIMEOUT_S + _TEXT_TIMEOUT_S
_CHECK_POLL_S = 0.2
_CHECK_POOL_CLOSE_JOIN_TIMEOUT_S = 10.0
_MAX_POOL_RESULT_BYTES = 1024 * 1024
_MAX_POOL_RESULT_REASON_CHARS = 200
# Plausible ranges for worker pixel counts: px_not_explained is bounded by
# the shape-mismatch sentinel _compare_grey returns, max_px_diff is a
# grey difference and so at most 255.
_MAX_POOL_PX_NOT_EXPLAINED = 10**9
_MAX_POOL_PX_DIFF = 255
# A helper that never prints its READY line must not hang the run (or block Cancel).
_HELPER_READY_TIMEOUT_S = 60.0
_HELPER_READY_POLL_S = 0.1

_LAST_FROZEN_WORKER_PID: int | None = None
_FROZEN_WORKER_PROCESS_STARTS = 0
_ACTIVE_FROZEN_WORKER: "_FrozenJobWorker | None" = None
_ACTIVE_FROZEN_WORKER_POOL: list["_FrozenJobWorker"] | None = None
_LAST_FROZEN_VISUAL_POOL_PIDS: list[int] = []
_ACTIVE_VISUAL_POOL: ThreadPoolExecutor | None = None
_CHECK_POOL: Any | None = None
_CHECK_POOL_HELPERS = 0
# Pool currently inside _terminate_check_pool (the active global is cleared
# first); the atexit kill escalation reads worker processes from here.
_TERMINATING_CHECK_POOL: Any | None = None
# Incremented on every external terminate request. A check pass snapshots
# the generation when it starts and stops when the value differs from its
# snapshot, so a terminate that lands just after the snapshot is never
# lost, while one that landed before the snapshot (an idle terminate with
# no pass running) is part of the snapshot and cannot poison a later pass.
_CHECK_POOL_TERMINATE_GENERATION = 0
_CHECK_PASS_ACTIVE = False
_WORKER_PARENT_PID: int | None = None
_WORKER_PAGE_REGISTRY: Any | None = None
_PENDING_WORKER_REGISTRY: Any | None = None
_MAX_JOB_FRAME_BYTES = 4096
_MAX_REPLY_FRAME_BYTES = 256 * 1024
_MAX_TEXT_ALL_FILE_BYTES = 16 * 1024 * 1024
# Rects payloads get their own explicit bound, sized for the ink raw cap
# (_TEXT_INK_MAX_RAW_RECTS, 500,000 rects): at most 128 bytes of JSON per rect
# (four float reprs plus separators, worst case) is 64,000,000 bytes, under
# this 64 MiB limit. A page past the raw cap is reported over-cap by the worker
# as a tiny marker payload instead, so it never serialises past this bound.
_MAX_RECTS_PAYLOAD_BYTES = 64 * 1024 * 1024
_PDFIUM_INPROCESS_LOCK = threading.Lock()
_TLS_FROZEN_WORKER = threading.local()
_PAGE_SIZE_CACHE_MAX = 8
_PageSizeCacheKey = tuple[str, int, int]
_PAGE_SIZE_CACHE: dict[_PageSizeCacheKey, list[tuple[float, float, float]]] = {}
_LOG = logging.getLogger(__name__)

_CANCEL_TYPE_NAMES = {"CancelledError", "CancelError"}


def _is_cancel_error(exc: BaseException) -> bool:
    """True for OptimiseCancelled and any other cancel-type exception.

    Broad excepts in the check path must re-raise these instead of turning a
    user cancel into a failed page or a swallowed result.
    """
    return isinstance(exc, OptimiseCancelled) or type(exc).__name__ in _CANCEL_TYPE_NAMES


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


def _request_check_pool_termination() -> int:
    """Record an external terminate request; return the new generation."""
    global _CHECK_POOL_TERMINATE_GENERATION
    _CHECK_POOL_TERMINATE_GENERATION += 1
    return _CHECK_POOL_TERMINATE_GENERATION


def terminate_active_visual_helpers() -> None:
    """Stop unfrozen parallel visual check threads (GUI shutdown / atexit)."""
    global _ACTIVE_VISUAL_POOL
    # Generation first, then kill the pools: a thread polling results wakes
    # within one poll interval, sees the generation move past its snapshot
    # and raises OptimiseCancelled instead of blocking on a result that
    # will never arrive. The bump is unconditional: a pass that starts
    # later snapshots the new value, so an idle terminate (shutdown with
    # no run in flight) cannot poison the next pass, and a terminate that
    # lands just after a pass snapshot is still seen by that pass.
    _request_check_pool_termination()
    pool = _ACTIVE_VISUAL_POOL
    _ACTIVE_VISUAL_POOL = None
    if pool is not None:
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
    _terminate_check_pool()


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
    elif job in ("text_all", "rects"):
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
    text_ink_lost: bool = False
    text_ink_partly_checked: bool = False
    text_ink_check_failed: bool = False


def _detail_field(detail: Any, name: str, default: Any = None) -> Any:
    if isinstance(detail, dict):
        return detail.get(name, default)
    return getattr(detail, name, default)


def user_fallback_reason(detail: Any) -> str:
    """Short plain reason a page was left as the original, for display.

    Accepts a PageVisualResult or its plain-dict form (the shape stored in
    result.details). The ink-check outcome flags are checked first: a
    failed ink check (including a timed-out or crashed text fetch, which
    the check reports as failed) and an over-cap partly checked page both
    carry the internal reason "text ink lost", but the user must see the
    real reason instead. Unknown internal reasons then fall back to the
    recorded flags, then to a generic phrase. Only fixed plain phrases
    are returned, never free text from a check result, so the result is
    safe to show and safe to write to the run log.
    """
    if _detail_field(detail, "text_ink_check_failed", False):
        return "text check could not finish"
    if _detail_field(detail, "text_ink_partly_checked", False):
        return "too much text to check"
    raw = str(_detail_field(detail, "reason", "") or "")
    if raw == "text differs":
        return "text changed"
    if raw == "text ink lost":
        return "text ink lost"
    if raw == "render failed":
        return "render failed"
    if raw == "render skipped (page too large)":
        return "page too large to check"
    if raw == "render size mismatch":
        return "page size changed"
    if raw == "render beyond 1 px tolerance":
        return "image changed"
    if raw.startswith("linework displacement"):
        return "lines moved"
    if raw == "page check timed out":
        return "page check timed out"
    if raw == "check worker crashed":
        return "check worker crashed"
    if raw == "invalid check result":
        return "page check failed"
    if _detail_field(detail, "text_ink_lost", False):
        return "text ink lost"
    if _detail_field(detail, "text_same", True) is False:
        return "text changed"
    if _detail_field(detail, "skipped_render", False):
        return "render failed"
    return "page looks different"


# Checking is render-bound, so the number of pages checked is capped. Sets up to
# CHECK_ALL_PAGES_UP_TO pages are checked in full. Bigger sets are sampled up to
# MAX_CHECKED_PAGES pages (anchors, a spread of text pages, then an even coverage
# spread over the whole set), so a 449 page set checks 120 pages instead of the
# old 26. That costs roughly four to five times the old checking time on a set
# that large, in exchange for not missing damage that only affects a handful of
# sampled-out pages.
CHECK_ALL_PAGES_UP_TO = 60
MAX_CHECKED_PAGES = 120
_TEXT_PAGE_BUDGET = 54
_SAMPLE_ANCHORS = (1, 11, 30, 47, 53, 96)


def _evenly_spaced(pages: list[int], count: int) -> list[int]:
    ordered = sorted(set(pages))
    if count <= 0:
        return []
    if count >= len(ordered):
        return list(ordered)
    if count == 1:
        return [ordered[0]]
    picked = {round(i * (len(ordered) - 1) / (count - 1)) for i in range(count)}
    return [ordered[i] for i in sorted(picked)]


def _coverage_order(pages: list[int]) -> list[int]:
    """Ends first, then midpoints outward: truncating this order still covers the range."""
    ordered = sorted(set(pages))
    if not ordered:
        return []
    order: list[int] = []
    seen: set[int] = set()

    def emit(index: int) -> None:
        if index not in seen:
            seen.add(index)
            order.append(ordered[index])

    emit(0)
    if len(ordered) > 1:
        emit(len(ordered) - 1)
    queue: list[tuple[int, int]] = [(0, len(ordered) - 1)]
    head = 0
    while head < len(queue):
        lo, hi = queue[head]
        head += 1
        if hi - lo < 2:
            continue
        mid = (lo + hi) // 2
        emit(mid)
        queue.append((lo, mid))
        queue.append((mid, hi))
    return order


def sample_page_numbers(
    n_pages: int,
    *,
    seed: int = 7,
    text_pages: list[int] | None = None,
) -> list[int]:
    """Pages to check visually, including a spread of pages that carry text.

    Text pages come from text_page_numbers, whose scan is budget-bounded, so the
    text spread is best effort: when the scan finds no text pages the sample is
    the anchors plus the coverage spread alone. The seed is kept for signature
    compatibility; selection is deterministic.
    """
    if n_pages <= CHECK_ALL_PAGES_UP_TO:
        return list(range(1, n_pages + 1))
    chosen: set[int] = {p for p in _SAMPLE_ANCHORS if p <= n_pages}
    if text_pages:
        in_range = [p for p in text_pages if 1 <= p <= n_pages]
        chosen.update(_evenly_spaced(in_range, min(len(in_range), _TEXT_PAGE_BUDGET)))
    for page in _coverage_order(list(range(1, n_pages + 1))):
        if len(chosen) >= MAX_CHECKED_PAGES:
            break
        chosen.add(page)
    return sorted(chosen)


def _resources_have_font(resources) -> bool:
    try:
        fonts = resources.get("/Font") if resources is not None else None
        return fonts is not None and len(fonts) > 0
    except Exception:
        return False


# A page scan stops at the first text hit and never examines more than this many
# XObjects in one resources dictionary, so a page with thousands of XObjects
# cannot make the scan quadratic in pages times XObjects. The examination budget
# is split evenly over the pages of the file and each page's share is a hard
# allowance for that page alone: no shared pool is decremented, so early pages
# cannot spend the examinations later pages reserved. The share is at most the
# per-dictionary cap and at most the total divided by the page count, so the
# whole file stays within _TEXT_FONT_SCAN_TOTAL_MAX_XOBJECTS examinations by
# construction (for files with more pages than that total, the share is one
# examination per page and the wall-time budget below is the binding limit).
# A scan stopped by a limit has not finished: its result is never cached, so
# later pages sharing that resources object rescan with their own share. A
# soft wall-time budget bounds the whole scan on top of that (checked between
# XObjects, so one slow call can overrun it slightly), enforced inside each
# page's XObject walk as well as between pages; when it runs out the caller
# falls back to the default sampling with no text pages at all. Text behind a
# form XObject past the per-dictionary cap is best effort only.
_TEXT_FONT_SCAN_MAX_XOBJECTS = 200
_TEXT_FONT_SCAN_TOTAL_MAX_XOBJECTS = 20_000
_TEXT_PAGE_SCAN_TIME_BUDGET_S = 2.0


def _resources_cache_key(resources):
    """Identity of an indirect resources object within one opened file, or None."""
    try:
        objgen = resources.objgen
    except Exception:
        return None
    if objgen and objgen[0]:
        return (int(objgen[0]), int(objgen[1]))
    return None


def _resources_have_text_font(resources, cache: dict, budget: dict) -> bool:
    """Font in these resources or in a form XObject under them (capped, cached).

    Only a finished walk is cached. A walk stopped by a limit (the page share,
    the per-dictionary cap or the wall-time deadline) may have missed a text
    form it never reached, so caching its False would poison every later page
    sharing this resources object.
    """
    key = _resources_cache_key(resources) if resources is not None else None
    if key is not None and key in cache:
        return cache[key]
    result, completed = _scan_resources_for_font(resources, budget)
    if key is not None and completed:
        cache[key] = result
    return result


def _scan_time_expired(budget: dict) -> bool:
    """True once the scan deadline has passed; stamps the budget so callers stop."""
    if budget.get("expired"):
        return True
    deadline = budget.get("deadline")
    if deadline is not None and time.monotonic() > deadline:
        budget["expired"] = True
        return True
    return False


def _scan_resources_for_font(resources, budget: dict) -> tuple[bool, bool]:
    """(has_text_font, completed) for one resources dictionary.

    completed is False when a limit stopped the walk before every key was
    examined and no text form was found: the False result is then provisional
    and must not be cached. The page share in budget["page_left"] is a hard
    allowance for this page alone, decremented here and never refilled by
    other pages.
    """
    if _resources_have_font(resources):
        return True, True
    try:
        xobjects = resources.get("/XObject") if resources is not None else None
    except Exception:
        xobjects = None
    if xobjects is None:
        return False, True
    examined = 0
    # Walk keys lazily and fetch each value only when examined: listing every
    # value up front costs a wrapper per XObject even when the scan stops at 200.
    try:
        keys = iter(xobjects)
    except Exception:
        return False, True
    truncated = False
    for key in keys:
        # The wall-time budget is enforced inside the walk, not only between
        # pages: one page with a huge resources dictionary must not run past it
        # just because the between-pages check has not had a turn yet.
        if _scan_time_expired(budget):
            truncated = True
            break
        if examined >= _TEXT_FONT_SCAN_MAX_XOBJECTS or budget["page_left"] <= 0:
            truncated = True
            break
        examined += 1
        budget["page_left"] -= 1
        try:
            value = xobjects.get(key)
            if value.get("/Subtype") == pikepdf.Name.Form and _resources_have_font(
                value.get("/Resources")
            ):
                return True, True
        except Exception:
            continue
    return False, not truncated


def _page_has_text(page, cache: dict, budget: dict) -> bool:
    try:
        resources = page.Resources
    except Exception:
        return False
    return _resources_have_text_font(resources, cache, budget)


def text_page_numbers(
    pdf_path: str,
    *,
    time_budget_s: float = _TEXT_PAGE_SCAN_TIME_BUDGET_S,
) -> list[int]:
    """1-based numbers of pages whose resources (or a form XObject) carry a font.

    Identical indirect resources shared by many pages are scanned once, and
    only a finished walk is cached (see _resources_have_text_font). The cache
    lives for this one call, keyed by object identity inside the opened file.
    Each page gets a hard share of the examination budget, reserved for that
    page alone, so no page can spend another page's share. The whole scan also
    has a wall-time budget: when it runs out the scan gives up and returns an
    empty list, so the caller falls back to the default sampling.
    """
    out: list[int] = []
    cache: dict = {}
    started = time.monotonic()
    with pikepdf.open(pdf_path) as pdf:
        n_pages = len(pdf.pages)
        share = min(
            _TEXT_FONT_SCAN_MAX_XOBJECTS,
            max(1, _TEXT_FONT_SCAN_TOTAL_MAX_XOBJECTS // max(1, n_pages)),
        )
        budget = {
            "page_left": share,
            "deadline": started + time_budget_s,
            "expired": False,
        }
        for i, page in enumerate(pdf.pages):
            if time.monotonic() - started > time_budget_s:
                return []
            budget["page_left"] = share
            budget["expired"] = False
            if _page_has_text(page, cache, budget):
                out.append(i + 1)
            # A budget that ran out mid-walk discards the partial scan, exactly
            # like one that runs out between pages.
            if budget.get("expired") or _scan_time_expired(budget):
                return []
    return out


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


def _validate_rects_payload(data) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("rects"), list):
        raise RuntimeError("rects payload malformed")
    rects: list[list[float]] = []
    for item in data["rects"]:
        if not isinstance(item, (list, tuple)) or len(item) != 4:
            raise RuntimeError("rects payload malformed")
        values = [float(v) for v in item]
        if not all(math.isfinite(v) for v in values):
            raise RuntimeError("rects payload has a non-finite value")
        rects.append(values)
    crop = data.get("crop")
    crop_out = None
    if isinstance(crop, (list, tuple)) and len(crop) == 4:
        crop_values = [float(v) for v in crop]
        if not all(math.isfinite(v) for v in crop_values):
            raise RuntimeError("rects payload has a non-finite value")
        crop_out = crop_values
    rotation = data.get("rotation", 0)
    if isinstance(rotation, bool) or not isinstance(rotation, (int, float)) or not math.isfinite(float(rotation)):
        raise RuntimeError("rects payload has a bad rotation")
    return {
        "rects": rects,
        "crop": crop_out,
        "rotation": int(rotation),
        "over_cap": bool(data.get("over_cap")),
    }


# Returned when a rects payload arrived but failed validation. The ink check treats
# it as text ink lost for that one page (the page falls back to the original)
# instead of letting a bad value break the whole run.
_INVALID_RECTS_PAYLOAD = {"rects": [], "crop": None, "rotation": 0, "invalid": True}


def _validated_or_invalid(data) -> dict:
    try:
        return _validate_rects_payload(data)
    except Exception:
        return dict(_INVALID_RECTS_PAYLOAD)


def _load_rects_payload(path: Path) -> dict:
    size = path.stat().st_size
    if size > _MAX_RECTS_PAYLOAD_BYTES:
        raise RuntimeError("rects payload too large")
    return _validate_rects_payload(json.loads(path.read_text(encoding="utf-8")))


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
    elif job == "rects":
        payload = json.dumps(_page_text_rects_inprocess(pdf_path, page_index), ensure_ascii=True)
        if len(payload.encode("utf-8")) > _MAX_RECTS_PAYLOAD_BYTES:
            raise ValueError("rects payload too large")
        out.write_text(payload, encoding="utf-8")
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
        if job not in ("render", "text", "text_all", "rects"):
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


def _page_text_rects_inprocess(pdf_path: str, page_index: int) -> dict:
    """Text run boxes of one page in PDF points, with its crop box and rotation.

    Any nonzero rotation is reported and no boxes are collected for a rotated page;
    the ink check only maps boxes to pixels where PDF coordinates line up with the
    render of an unrotated page. A page with more rects than the ink raw cap
    reports over_cap instead of collecting (and serialising) every rect.
    """
    with _PDFIUM_INPROCESS_LOCK:
        doc = pdfium.PdfDocument(pdf_path)
        try:
            page = doc[page_index]
            try:
                rotation = int(page.get_rotation() or 0)
            except Exception:
                rotation = 0
            try:
                crop = page.get_cropbox()
                crop_out = [float(crop[0]), float(crop[1]), float(crop[2]), float(crop[3])]
            except Exception:
                crop_out = None
            rects: list[list[float]] = []
            if rotation == 0:
                tp = page.get_textpage()
                try:
                    total = tp.count_rects()
                    if total > _TEXT_INK_MAX_RAW_RECTS:
                        return {
                            "rects": [],
                            "crop": crop_out,
                            "rotation": rotation,
                            "over_cap": True,
                        }
                    for i in range(total):
                        rect = tp.get_rect(i)
                        rects.append([float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3])])
                finally:
                    tp.close()
            return {"rects": rects, "crop": crop_out, "rotation": rotation}
        finally:
            doc.close()


def run_frozen_isolated_worker_if_requested() -> None:
    """PyInstaller child: long-lived worker or one-shot job (no multiprocessing.spawn)."""
    if os.environ.get("DPO_ISOLATED_WORKER") == "1":
        run_frozen_worker_loop()
        os._exit(0)
    mode = os.environ.get("DPO_ISOLATED_JOB")
    if mode not in ("render", "text", "rects"):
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
        elif mode == "rects":
            payload = json.dumps(_page_text_rects_inprocess(pdf_path, page_index), ensure_ascii=True)
            out.write_text(payload, encoding="utf-8")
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
            elif job in ("text_all", "rects"):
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
                if job == "rects":
                    return _load_rects_payload(out)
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
    suffix = ".npy" if job == "render" else ".json" if job == "rects" else ".txt"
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
        elif job == "rects":
            payload = _load_rects_payload(out)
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
    except OptimiseCancelled:
        raise
    except Exception as exc:
        conn.send(("err", str(exc)))
    finally:
        conn.close()


def _text_worker(pdf_path: str, page_index: int, conn) -> None:
    try:
        text = _page_text_inprocess(pdf_path, page_index)
        conn.send(("ok", text))
    except OptimiseCancelled:
        raise
    except Exception as exc:
        conn.send(("err", str(exc)))
    finally:
        conn.close()


def _rects_worker(pdf_path: str, page_index: int, conn) -> None:
    try:
        payload = _page_text_rects_inprocess(pdf_path, page_index)
        conn.send(("ok", payload))
    except OptimiseCancelled:
        raise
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
        except OptimiseCancelled:
            raise
        except Exception as exc:
            if _is_cancel_error(exc):
                raise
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
    except Exception as exc:
        if _is_cancel_error(exc):
            raise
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
        except OptimiseCancelled:
            raise
        except Exception as exc:
            if _is_cancel_error(exc):
                raise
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
    except Exception as exc:
        if _is_cancel_error(exc):
            raise
        return None


def page_text_safe(pdf_path: str, page_index: int) -> str | None:
    if os.environ.get("DPO_INPROCESS_RENDER") == "1":
        try:
            return _page_text_inprocess(pdf_path, page_index)
        except OptimiseCancelled:
            raise
        except Exception as exc:
            if _is_cancel_error(exc):
                raise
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
    except Exception as exc:
        if _is_cancel_error(exc):
            raise
        return None


def text_rects_safe(pdf_path: str, page_index: int) -> dict | None:
    """Text run boxes for one page via the same isolation routes as page text.

    Every failure to deliver usable boxes becomes the invalid sentinel, so
    only that page fails closed as a failed ink check: a payload that arrives
    but fails validation, a payload over the size limit, a worker timeout or
    crash, and a missing result all take that path on every route. Nothing is
    silently skipped.
    """
    if os.environ.get("DPO_INPROCESS_RENDER") == "1":
        try:
            raw = _page_text_rects_inprocess(pdf_path, page_index)
        except OptimiseCancelled:
            raise
        except Exception as exc:
            if _is_cancel_error(exc):
                raise
            return dict(_INVALID_RECTS_PAYLOAD)
        return _validated_or_invalid(raw)
    try:
        if getattr(sys, "frozen", False):
            worker = _active_frozen_worker()
            if worker is not None:
                try:
                    result = worker.run_job(
                        "rects",
                        pdf_path,
                        page_index,
                        dpi=None,
                        timeout_s=_TEXT_TIMEOUT_S,
                    )
                except OptimiseCancelled:
                    raise
                except Exception as exc:
                    if _is_cancel_error(exc):
                        raise
                    return dict(_INVALID_RECTS_PAYLOAD)
                return _validated_or_invalid(result)
            try:
                return _run_frozen_reexec_job(
                    job="rects",
                    pdf_path=pdf_path,
                    page_index=page_index,
                    dpi=None,
                    timeout_s=_TEXT_TIMEOUT_S,
                )
            except OptimiseCancelled:
                raise
            except Exception as exc:
                if _is_cancel_error(exc):
                    raise
                return dict(_INVALID_RECTS_PAYLOAD)
        payload = _run_spawn_job(
            _rects_worker,
            (pdf_path, page_index),
            timeout_s=_TEXT_TIMEOUT_S,
        )
        return _validated_or_invalid(payload)
    except OptimiseCancelled:
        raise
    except Exception as exc:
        if _is_cancel_error(exc):
            raise
        return dict(_INVALID_RECTS_PAYLOAD)


# Ink in a text run box means a pixel darker than this grey value. 170 catches black
# and dark coloured text on a white page (the usual drawing sheet) while ignoring
# antialiasing fringes above it. Runs with almost no ink in the original are skipped,
# so faint text that was barely visible to start with cannot fail a page.
_TEXT_INK_GREY = 170
_TEXT_INK_MIN_REF_PX = 30
_TEXT_INK_MIN_LOSS_PX = 15
_TEXT_INK_MIN_PRESERVED = 0.4
# Every distinct box is checked: each one is an O(1) integral-image lookup, so
# sampling would only create gaps a lost label could hide in (on a dense page
# any single lost label has roughly a 1 - sampled/count chance of being
# missed). The one bound is a raw entry cap high enough that real sheets never
# reach it (real dense sheets carry tens of thousands of rects, not hundreds of
# thousands). Past it the page is partly checked and fails closed, which is
# safe at that size. There is no area cap: a lookup costs the same whatever the
# box size, so an area limit could only skip boxes, and it must not be able to
# fire on normal dense sheets.
_TEXT_INK_MAX_RAW_RECTS = 500_000


def _integral_image(mask: np.ndarray) -> np.ndarray:
    return np.pad(mask.astype(np.int64), ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)


def _integral_box_sum(integral: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> int:
    return int(
        integral[y1, x1] - integral[y0, x1] - integral[y1, x0] + integral[y0, x0]
    )


def _text_ink_check(
    ref: np.ndarray,
    cand: np.ndarray,
    payload: dict | None,
    dpi: int,
) -> tuple[bool, bool, bool]:
    """(ink_lost, partly_checked, check_failed) for one page. See _text_ink_lost.

    Every distinct box is summed, each in O(1) through the integral images; no
    box is sampled or skipped, whatever the page density. The raw scan stops
    after _TEXT_INK_MAX_RAW_RECTS entries: a page past that cap is partly
    checked and fails closed (ink lost), so the caller falls back on that page
    alone and records the partly-checked flag in the run log summary.
    partly_checked is True only in that over-cap case. A missing payload
    (None), a non-dict payload, and an invalid payload (non-finite values,
    malformed entries) are a failed check instead: also ink lost and fail
    closed, but reported separately and never counted as partly checked. A
    worker-reported over_cap marker is the over-cap case without the rects.
    """
    if ref.shape != cand.shape:
        return False, False, False
    if not isinstance(payload, dict):
        return True, False, True
    if payload.get("invalid"):
        return True, False, True
    if payload.get("over_cap"):
        return True, True, False
    rotation = payload.get("rotation", 0)
    if not isinstance(rotation, (int, float)) or not math.isfinite(float(rotation)):
        return True, False, True
    if int(rotation) != 0:
        return False, False, False
    rects = payload.get("rects") or []
    if not rects:
        return False, False, False
    crop = payload.get("crop")
    if crop and len(crop) == 4:
        crop_values = [float(crop[0]), float(crop[1]), float(crop[2]), float(crop[3])]
        if not all(math.isfinite(v) for v in crop_values):
            return True, False, True
        crop_left, crop_top = crop_values[0], crop_values[3]
    else:
        crop_left = 0.0
        crop_top = ref.shape[0] * 72.0 / dpi
    scale = dpi / 72.0
    height, width = ref.shape
    boxes: list[tuple[int, int, int, int]] = []
    seen: set[tuple[int, int, int, int]] = set()
    raw_seen = 0
    for rect in rects:
        raw_seen += 1
        if raw_seen > _TEXT_INK_MAX_RAW_RECTS:
            # Over the raw cap the page is only partly checked, and it fails
            # closed rather than risking an unchecked box hiding lost text.
            return True, True, False
        if not isinstance(rect, (list, tuple)) or len(rect) != 4:
            return True, False, True
        left, bottom, right, top = (float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3]))
        if not all(math.isfinite(v) for v in (left, bottom, right, top)):
            return True, False, True
        x0 = max(0, int((left - crop_left) * scale) - 2)
        x1 = min(width, int(np.ceil((right - crop_left) * scale)) + 2)
        y0 = max(0, int((crop_top - top) * scale) - 2)
        y1 = min(height, int(np.ceil((crop_top - bottom) * scale)) + 2)
        if x1 <= x0 or y1 <= y0:
            continue
        box = (x0, y0, x1, y1)
        if box in seen:
            continue
        seen.add(box)
        boxes.append(box)
    if not boxes:
        return False, False, False
    ref_ink = ref < _TEXT_INK_GREY
    preserved_mask = ref_ink & (cand < _TEXT_INK_GREY)
    ref_integral = _integral_image(ref_ink)
    preserved_integral = _integral_image(preserved_mask)
    # Vectorised per-box sums over the integral images: the same int64
    # arithmetic and the same float comparison as summing each box in a loop,
    # so the outcome is bit-identical, only faster on dense pages.
    coords = np.array(boxes, dtype=np.int64)
    x0s, y0s, x1s, y1s = coords[:, 0], coords[:, 1], coords[:, 2], coords[:, 3]
    ref_counts = (
        ref_integral[y1s, x1s] - ref_integral[y0s, x1s]
        - ref_integral[y1s, x0s] + ref_integral[y0s, x0s]
    )
    preserved_counts = (
        preserved_integral[y1s, x1s] - preserved_integral[y0s, x1s]
        - preserved_integral[y1s, x0s] + preserved_integral[y0s, x0s]
    )
    lost = bool(
        (
            (ref_counts >= _TEXT_INK_MIN_REF_PX)
            & (preserved_counts < _TEXT_INK_MIN_PRESERVED * ref_counts)
            & ((ref_counts - preserved_counts) >= _TEXT_INK_MIN_LOSS_PX)
        ).any()
    )
    return lost, False, False


def _text_ink_lost(
    ref: np.ndarray,
    cand: np.ndarray,
    payload: dict | None,
    dpi: int,
) -> bool:
    """True when a text run that is dark in the original is barely dark in the output.

    Comparing the extracted text cannot catch this case: the text is still in the file,
    it is only painted in (nearly) the background colour. So each run box from the
    original is compared in the two renders: of the dark pixels the original has in
    the box, fewer than 40% still dark in the output (with a real absolute loss)
    means the text has visually disappeared. Every distinct box is checked; only
    past the raw cap does the page fail closed instead (see _text_ink_check).
    """
    lost, _partly, _failed = _text_ink_check(ref, cand, payload, dpi)
    return lost


def _approx_max_displacement_mm(
    ref: np.ndarray,
    cand: np.ndarray,
    dpi: int,
    *,
    limit_mm: float | None = None,
) -> float:
    """Largest displacement of sampled dark pixels, searched out to the limit radius.

    The old search radius was 3 px at 100 dpi, so this could never report more than
    about 0.76 mm and a 2.5 mm limit could never trip. The search now extends to the
    limit itself (2.5 mm when no limit is given): 0.0 means every sampled dark pixel
    in the reference has a candidate dark pixel within the limit radius, and the
    returned radius in mm (just over the limit) means at least one does not. The
    exact distance beyond the radius is not measured, which is enough to enforce
    the limit honestly.
    """
    ri = ref < 128
    cl = cand < 224
    if not ri.any():
        return 0.0
    search_mm = limit_mm if limit_mm is not None else 2.5
    radius = max(3, int(np.ceil(search_mm * dpi / 25.4)))
    yy, xx = np.ogrid[-radius : radius + 1, -radius : radius + 1]
    disc = xx * xx + yy * yy <= radius * radius
    padded = np.pad(cl, radius, mode="constant", constant_values=False)
    coords = np.argwhere(ri)
    step = max(1, len(coords) // 4000)
    for y, x in coords[::step]:
        py, px = int(y) + radius, int(x) + radius
        if (padded[py - radius : py + radius + 1, px - radius : px + radius + 1] & disc).any():
            continue
        return radius * 25.4 / dpi
    return 0.0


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
    except OptimiseCancelled:
        raise
    except Exception as exc:
        if _is_cancel_error(exc):
            raise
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
    disp_mm = _approx_max_displacement_mm(
        ref_g,
        cand_g,
        limits.verify_dpi,
        limit_mm=limits.max_dark_displacement_mm,
    )
    shape_mismatch = bool(cmp.get("shape_mismatch"))
    pixel_failed = (
        not shape_mismatch
        and cmp["px_not_explained_by_1px_shift"] > limits.max_px_not_explained_1px
    )
    disp_failed = (
        limits.max_dark_displacement_mm is not None
        and disp_mm > limits.max_dark_displacement_mm
    )
    ink_lost = False
    ink_partly_checked = False
    ink_check_failed = False
    # Short-circuit: when the page has already failed on text, pixel count or
    # displacement it falls back anyway, and those reasons outrank ink loss in
    # the result below, so the expensive rects fetch and ink sums cannot change
    # the outcome. Skip them; pass/fail and reason are identical.
    if not shape_mismatch and text_same and not pixel_failed and not disp_failed:
        try:
            ink_lost, ink_partly_checked, ink_check_failed = _text_ink_check(
                ref_g, cand_g, text_rects_safe(ref_path, idx), limits.verify_dpi
            )
        except OptimiseCancelled:
            raise
        except Exception as exc:
            if _is_cancel_error(exc):
                raise
            # A bad rect value fails only this page closed (it falls back to the
            # original page); it must not stop the whole run. A raised check is
            # a failed check, reported separately: it is not counted as partly
            # checked, which is reserved for the over-cap case.
            ink_lost = True
            ink_partly_checked = False
            ink_check_failed = True

    ok = text_same
    reason = ""
    if not text_same:
        reason = "text differs"
    elif shape_mismatch:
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
    elif ink_lost:
        ok = False
        reason = "text ink lost"

    return PageVisualResult(
        page=page_number,
        ok=ok,
        text_same=text_same,
        px_not_explained=int(cmp.get("px_not_explained_by_1px_shift", 0)),
        max_px_diff=int(cmp.get("max", 0)),
        max_disp_mm=round(disp_mm, 4),
        reason=reason,
        skipped_render=False,
        text_ink_lost=ink_lost,
        text_ink_partly_checked=ink_partly_checked,
        text_ink_check_failed=ink_check_failed,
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


def _init_check_worker(registry=None) -> None:
    # Each pool worker is its own process, so the in-process PDFium route runs
    # there without contending for the parent process lock.
    global _WORKER_PARENT_PID, _WORKER_PAGE_REGISTRY
    _WORKER_PAGE_REGISTRY = registry
    os.environ["DPO_INPROCESS_RENDER"] = "1"
    # Record the real parent at worker start. Comparing against this (rather
    # than against init) keeps workers alive when the app itself runs as
    # PID 1, for example in a container.
    _WORKER_PARENT_PID = os.getppid()
    if sys.platform.startswith("linux"):
        # Do not outlive a killed parent: ask the kernel to SIGTERM this
        # worker when the parent thread that created it dies. Pool workers
        # are daemon processes too, which covers a normal parent exit; this
        # covers SIGKILL of the parent, where daemon cleanup never runs.
        try:
            import ctypes

            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            libc.prctl(1, 15)  # PR_SET_PDEATHSIG, SIGTERM
        except Exception:
            pass


def _check_page_worker(task) -> str:
    """Run one page check in a pool worker; return a JSON text result.

    The payload is built from plain primitives and serialised with json,
    never pickle, so nothing but JSON-safe values crosses back to the
    parent. The parent re-validates every field (see
    _page_result_from_pool_payload) before building the PageVisualResult.
    """
    if _WORKER_PARENT_PID is not None and os.getppid() != _WORKER_PARENT_PID:
        os._exit(1)
    ref_path, cand_path, page_number, limits, compare_sample_text = task
    result = check_page_visual(
        ref_path,
        cand_path,
        page_number,
        limits,
        compare_sample_text=compare_sample_text,
    )
    payload = {
        "page": result.page,
        "ok": result.ok,
        "text_same": result.text_same,
        "px_not_explained": result.px_not_explained,
        "max_px_diff": result.max_px_diff,
        "max_disp_mm": result.max_disp_mm,
        "reason": result.reason,
        "skipped_render": result.skipped_render,
        "text_ink_lost": result.text_ink_lost,
        "text_ink_partly_checked": result.text_ink_partly_checked,
        "text_ink_check_failed": result.text_ink_check_failed,
    }
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


# The task function submitted to pool workers. Tests may substitute a
# simulating worker by monkeypatching this name in the parent.
_CHECK_PAGE_WORKER = _check_page_worker


def _check_page_entry(task, worker_fn, slot):
    """Mark which worker pid picked up this page, then run the page worker.

    The mark lets the parent label a timed-out page per worker: a page
    whose marked pid shows a crash exit code crashed, while a page whose
    marked pid is still running timed out. The registry reaches the
    worker through the pool initializer (the only way a shared array may
    be shared with spawn workers); marking never affects the check
    itself and any registry problem is ignored.
    """
    try:
        if _WORKER_PAGE_REGISTRY is not None:
            _WORKER_PAGE_REGISTRY[slot] = os.getpid()
    except Exception:
        pass
    return worker_fn(task)

_POOL_RESULT_KEYS = frozenset(
    {
        "page",
        "ok",
        "text_same",
        "px_not_explained",
        "max_px_diff",
        "max_disp_mm",
        "reason",
        "skipped_render",
        "text_ink_lost",
        "text_ink_partly_checked",
        "text_ink_check_failed",
    }
)


def _invalid_pool_result(page_number: int) -> PageVisualResult:
    return PageVisualResult(
        page=page_number,
        ok=False,
        text_same=False,
        px_not_explained=0,
        max_px_diff=0,
        max_disp_mm=None,
        reason="invalid check result",
        skipped_render=False,
    )


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _page_result_from_pool_payload(
    page_number: int, raw: Any, limits: VisualLimits | None = None
) -> PageVisualResult:
    """Build a result from a worker JSON payload, failing closed if malformed.

    Only a JSON text payload within the size bound, decoding to an object
    with exactly the expected keys and plain-typed values for the expected
    page, within plausible numeric ranges, is accepted. Anything else
    (bad JSON, wrong types, missing or extra keys, a different page,
    oversize, out-of-range numbers) returns a failed result for this
    page only, so the page falls back to the original. When ``limits``
    is given, a payload claiming ok while its pixel count or displacement
    exceeds those limits is likewise malformed, as is an ok payload whose
    text, ink, render or reason fields contradict the claim.
    """
    try:
        if isinstance(raw, (str, bytes, bytearray)):
            if len(raw) > _MAX_POOL_RESULT_BYTES:
                return _invalid_pool_result(page_number)
            payload = json.loads(raw)
        else:
            return _invalid_pool_result(page_number)
        if not isinstance(payload, dict) or set(payload) != _POOL_RESULT_KEYS:
            return _invalid_pool_result(page_number)
        if not _is_plain_int(payload["page"]) or payload["page"] != page_number:
            return _invalid_pool_result(page_number)
        for key in (
            "ok",
            "text_same",
            "skipped_render",
            "text_ink_lost",
            "text_ink_partly_checked",
            "text_ink_check_failed",
        ):
            if not isinstance(payload[key], bool):
                return _invalid_pool_result(page_number)
        if not _is_plain_int(payload["px_not_explained"]) or not (
            0 <= payload["px_not_explained"] <= _MAX_POOL_PX_NOT_EXPLAINED
        ):
            return _invalid_pool_result(page_number)
        if not _is_plain_int(payload["max_px_diff"]) or not (
            0 <= payload["max_px_diff"] <= _MAX_POOL_PX_DIFF
        ):
            return _invalid_pool_result(page_number)
        disp = payload["max_disp_mm"]
        if disp is not None:
            if isinstance(disp, bool) or not isinstance(disp, (int, float)):
                return _invalid_pool_result(page_number)
            if not math.isfinite(float(disp)) or float(disp) < 0:
                return _invalid_pool_result(page_number)
            disp = float(disp)
        if payload["ok"] and limits is not None:
            if payload["px_not_explained"] > limits.max_px_not_explained_1px:
                return _invalid_pool_result(page_number)
            if (
                disp is not None
                and limits.max_dark_displacement_mm is not None
                and disp > limits.max_dark_displacement_mm
            ):
                return _invalid_pool_result(page_number)
        reason = payload["reason"]
        if not isinstance(reason, str) or len(reason) > _MAX_POOL_RESULT_REASON_CHARS:
            return _invalid_pool_result(page_number)
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in reason):
            return _invalid_pool_result(page_number)
        if payload["ok"]:
            # A genuine passing page has matching text, a completed render
            # and ink check, and no failure reason (see check_page_visual);
            # a payload claiming ok alongside any of these is malformed.
            if (
                not payload["text_same"]
                or payload["skipped_render"]
                or payload["text_ink_lost"]
                or payload["text_ink_partly_checked"]
                or payload["text_ink_check_failed"]
                or reason != ""
            ):
                return _invalid_pool_result(page_number)
        return PageVisualResult(
            page=page_number,
            ok=payload["ok"],
            text_same=payload["text_same"],
            px_not_explained=payload["px_not_explained"],
            max_px_diff=payload["max_px_diff"],
            max_disp_mm=disp,
            reason=reason,
            skipped_render=payload["skipped_render"],
            text_ink_lost=payload["text_ink_lost"],
            text_ink_partly_checked=payload["text_ink_partly_checked"],
            text_ink_check_failed=payload["text_ink_check_failed"],
        )
    except Exception:
        return _invalid_pool_result(page_number)


def _pool_worker_processes(pool) -> list:
    """Worker process objects of a multiprocessing Pool (empty if unknown)."""
    procs = getattr(pool, "_pool", None)
    if procs is None:
        procs = getattr(pool, "_processes", None)
    if not isinstance(procs, list):
        return []
    return list(procs)


def _proc_crashed(proc: Any) -> bool:
    """True when a worker process object shows a crash exit.

    Real worker processes expose exitcode on every platform (None while
    running, 0 for a clean exit or a maxtasksperchild recycle, nonzero for
    a crash), so the label is right on Windows too. Objects without an
    exitcode attribute fall back to liveness.
    """
    if hasattr(proc, "exitcode"):
        try:
            code = proc.exitcode
        except Exception:
            return False
        return code is not None and code != 0
    try:
        return not proc.is_alive()
    except Exception:
        return False


def _pool_worker_crashed(workers: Any) -> bool:
    """True when any tracked pool worker crashed.

    ``workers`` may be a pool, a list of worker process objects, or (legacy
    pid-only form) a list of pids. Process objects are checked by exit
    code, which works after a worker is replaced and on Windows. Bare pids
    carry no exit code, so they keep the old POSIX existence check and
    cannot report a crash on Windows; callers should track process
    objects instead (see _refresh_tracked_pool_workers).
    """
    if workers is None:
        return False
    if not isinstance(workers, (list, tuple)):
        return any(_proc_crashed(proc) for proc in _pool_worker_processes(workers))
    items = list(workers)
    if items and all(_is_plain_int(item) for item in items):
        if sys.platform.startswith("win"):
            return False
        for pid in items:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except OSError:
                pass
        return False
    return any(_proc_crashed(proc) for proc in items)


def _refresh_tracked_pool_workers(pool, tracked: list) -> None:
    """Remember every worker process object the pool has used so far.

    The pool replaces recycled (maxtasksperchild) and crashed workers in
    its live list, so checking only the current list would miss a crash
    whose process object has already been swapped out. Keeping a
    reference to each object seen keeps its exit code readable.
    """
    for proc in _pool_worker_processes(pool):
        if not any(known is proc for known in tracked):
            tracked.append(proc)


def _tracked_pool_worker_crashed(tracked: list) -> bool:
    return any(_proc_crashed(proc) for proc in tracked)


def _registry_marks(registry, count: int) -> list:
    """Snapshot per-page worker pid marks without ever blocking.

    Production uses a RawArray (no shared lock), so a worker dying
    mid-write cannot strand the parent. A synchronized array is read
    only when its lock is free right now: if a dead worker left it held,
    the marks are treated as unreadable instead of waiting forever.
    """
    if registry is None or count <= 0:
        return []
    lock = None
    get_lock = getattr(registry, "get_lock", None)
    if callable(get_lock):
        try:
            lock = get_lock()
        except Exception:
            lock = None
    acquired = False
    if lock is not None:
        try:
            acquired = lock.acquire(timeout=0)
        except TypeError:
            try:
                acquired = lock.acquire(blocking=False)
            except Exception:
                return []
        except Exception:
            return []
        if not acquired:
            return []
    try:
        marks = []
        for slot in range(count):
            try:
                marks.append(registry[slot])
            except Exception:
                marks.append(0)
        return marks
    except Exception:
        return []
    finally:
        if acquired:
            try:
                lock.release()
            except Exception:
                pass


def _timed_out_reasons(timed_out, tracked, registry, slot_by_page) -> dict[int, str]:
    """Crash or timeout label per timed-out page.

    When workers marked the pid that picked up each page, the label is
    per page: crashed only when that page's own worker shows a crash
    exit. Without marks (for example a fake pool in tests) the
    pass-level label applies: crashed when any tracked worker crashed.
    """
    crashed_pids = {
        proc.pid
        for proc in tracked
        if _proc_crashed(proc) and _is_plain_int(getattr(proc, "pid", None))
    }
    count = max(slot_by_page.values(), default=-1) + 1 if slot_by_page else 0
    marks = _registry_marks(registry, count)
    if not any(marks):
        label = (
            "check worker crashed"
            if _tracked_pool_worker_crashed(tracked)
            else "page check timed out"
        )
        return {page: label for page in timed_out}
    reasons: dict[int, str] = {}
    for page in timed_out:
        slot = slot_by_page.get(page)
        pid = marks[slot] if slot is not None and 0 <= slot < len(marks) else 0
        reasons[page] = (
            "check worker crashed" if pid in crashed_pids else "page check timed out"
        )
    return reasons


def _terminate_check_pool(pool=None) -> None:
    """Terminate a check pool (the given one, else the active pool), bounded.

    Termination must never block the caller: a worker stuck in native PDFium
    code may not act on SIGTERM (signal handlers run between bytecodes), and
    Pool.join() has no timeout. Poll worker liveness for a short window,
    SIGKILL any survivors, poll again briefly, then stop waiting regardless
    and let the caller continue (deadline paths rerun pages on threads).
    """
    global _CHECK_POOL, _CHECK_POOL_HELPERS, _TERMINATING_CHECK_POOL
    if pool is None:
        pool = _CHECK_POOL
    if _CHECK_POOL is pool:
        _CHECK_POOL = None
        _CHECK_POOL_HELPERS = 0
    if pool is None:
        return
    _TERMINATING_CHECK_POOL = pool
    # Pool.terminate() itself can block (its finalizer drains the task queue
    # in competition with live workers), so run it, and the final join, on
    # daemon threads with timeouts and never wait unboundedly.
    _run_bounded_quietly(pool.terminate, timeout_s=5.0)

    def _alive_workers() -> list:
        procs = _pool_worker_processes(pool)
        alive = []
        for proc in procs:
            try:
                if proc.is_alive():
                    alive.append(proc)
            except Exception:
                pass
        return alive

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and _alive_workers():
        time.sleep(0.05)
    for proc in _alive_workers():
        try:
            proc.kill()
        except Exception:
            pass
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and _alive_workers():
        time.sleep(0.05)

    _run_bounded_quietly(pool.join, timeout_s=5.0)
    if _TERMINATING_CHECK_POOL is pool:
        _TERMINATING_CHECK_POOL = None


def _kill_processes_bounded(procs: list, *, timeout_s: float = 2.0) -> None:
    """SIGKILL each process, then share one bounded wait for their exits.

    The join budget is a single deadline for the whole list, not per
    process, so the caller's total wait stays within timeout_s however
    many workers there are.
    """
    killed = []
    for proc in procs:
        try:
            proc.kill()
        except Exception:
            continue
        killed.append(proc)
    deadline = time.monotonic() + max(0.0, timeout_s)
    for proc in killed:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            join = getattr(proc, "join", None)
            if callable(join):
                join(timeout=remaining)
            else:
                proc.wait(timeout=remaining)
        except Exception:
            pass


def kill_active_worker_processes(*, timeout_s: float = 2.0) -> None:
    """Last-resort SIGKILL for check-pool and frozen workers at exit.

    Used by the GUI atexit path after the bounded terminate wait: a
    worker ignoring SIGTERM must not outlive the interpreter. Covers a
    pool still inside termination via _TERMINATING_CHECK_POOL. The
    join wait across all workers shares the timeout_s budget.
    """
    procs: list = []
    pool = _TERMINATING_CHECK_POOL or _CHECK_POOL
    if pool is not None:
        procs.extend(_pool_worker_processes(pool))
    workers = list(_ACTIVE_FROZEN_WORKER_POOL or [])
    if _ACTIVE_FROZEN_WORKER is not None:
        workers.append(_ACTIVE_FROZEN_WORKER)
    for worker in workers:
        for attr in ("_live_proc", "_proc"):
            proc = getattr(worker, attr, None)
            if proc is not None and not any(known is proc for known in procs):
                procs.append(proc)
    _kill_processes_bounded(procs, timeout_s=timeout_s)


def _run_bounded_quietly(fn, *, timeout_s: float) -> bool:
    """Run fn() on a daemon thread, waiting at most timeout_s, ignoring errors.

    Returns True when fn finished within the bound, False on timeout.
    """
    def _run() -> None:
        try:
            fn()
        except Exception:
            pass

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(timeout=timeout_s)
    return not thread.is_alive()


_CHECK_POOL_MAXTASKS_PER_CHILD = 100


def _new_check_pool(helpers: int, registry=None):
    """A fresh process pool for one check pass, sized to helpers.

    Spawn on every platform: no fork from this multi-threaded process (which
    can deadlock on locks held by other threads), and each pool's workers
    exec fresh with the current environment. Per-pass pools let cancel
    terminate workers promptly and keep no stale worker state between passes.
    The page registry travels in the pool initializer args, which the pool
    reuses for replacement workers after maxtasksperchild recycling, so
    per-page labels keep working for recycled workers too. When registry
    is not passed, the pending global set by the running pass is used.
    """
    if registry is None:
        registry = _PENDING_WORKER_REGISTRY
    ctx = mp.get_context("spawn")
    return ctx.Pool(
        processes=helpers,
        initializer=_init_check_worker,
        initargs=(registry,),
        maxtasksperchild=_CHECK_POOL_MAXTASKS_PER_CHILD,
    )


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

    # Snapshot the terminate generation for this whole check. A terminate
    # bumps the generation; any path below then sees the move and stops,
    # whenever it started. A terminate from before this snapshot is
    # already included in it, so idle terminates cannot poison this pass.
    terminate_generation = _CHECK_POOL_TERMINATE_GENERATION

    def _terminate_requested() -> bool:
        return _CHECK_POOL_TERMINATE_GENERATION != terminate_generation

    def _stop_requested() -> bool:
        return bool(cancel and cancel()) or _terminate_requested()

    n = len(_ensure_page_sizes(cand_path))
    if pages is not None:
        page_list = pages
    elif n <= CHECK_ALL_PAGES_UP_TO:
        # Every page is checked anyway, so scanning for text pages would be wasted work.
        page_list = sample_page_numbers(n)
    else:
        try:
            text_pages = text_page_numbers(ref_path)
        except Exception:
            text_pages = None
        page_list = sample_page_numbers(n, text_pages=text_pages)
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
            if _stop_requested():
                raise OptimiseCancelled()
            if progress:
                progress(
                    (i + 1) / n_check,
                    f"Checking page {p} ({i + 1} of {n_check})",
                )
            results.append(_check_page(p, workers))

    def _run_process_pool() -> bool:
        """Check pages in a process pool, polling per-page results.

        Each page has a deadline (render timeout plus text timeout). A worker
        that crashes or hangs never delivers its page result, so the deadline
        is what bounds the wait: past it the pool is terminated, that page is
        marked failed (fail closed, it falls back to the original), and the
        remaining pages are rerun on the thread path. Cancel and the
        terminate generation are checked every poll interval, so a cancel
        or an external terminate stops promptly even while a worker is
        hung. False means the pool itself is unusable and the caller falls
        back to the thread path for all pages.
        """
        global _CHECK_POOL, _CHECK_POOL_HELPERS, _CHECK_PASS_ACTIVE
        global _PENDING_WORKER_REGISTRY
        nonlocal completed
        if _terminate_requested():
            raise OptimiseCancelled()
        _CHECK_PASS_ACTIVE = True
        if _stop_requested():
            _CHECK_PASS_ACTIVE = False
            raise OptimiseCancelled()
        if not page_list:
            _CHECK_PASS_ACTIVE = False
            return True
        try:
            # RawArray, never a locked Array: each worker writes only its
            # own slot, and a worker dying mid-write must not leave a lock
            # held that would strand the parent when it reads the marks.
            worker_registry = mp.get_context("spawn").RawArray(
                "q", [0] * len(page_list)
            )
        except Exception:
            worker_registry = None
        # Workers receive the registry through the pool initializer args,
        # passed explicitly and kept there for the pool's lifetime:
        # replacement workers after maxtasksperchild recycling are spawned
        # from the pool's stored initializer args, so they must find the
        # registry there, not in a pending global cleared after creation.
        # The pending global mirrors it only during creation (older test
        # seams wrapping the factory with one argument read it).
        _PENDING_WORKER_REGISTRY = worker_registry
        try:
            try:
                pool = _new_check_pool(helpers, worker_registry)
            except TypeError:
                pool = _new_check_pool(helpers)
        except Exception:
            _PENDING_WORKER_REGISTRY = None
            _CHECK_PASS_ACTIVE = False
            return False
        _PENDING_WORKER_REGISTRY = None
        try:
            pool._initializer = _init_check_worker
            pool._initargs = (worker_registry,)
        except Exception:
            pass
        _CHECK_POOL = pool
        _CHECK_POOL_HELPERS = helpers
        tracked_workers: list = []
        _refresh_tracked_pool_workers(pool, tracked_workers)
        if _terminate_requested():
            # A terminate landed while the pool was starting: stop now
            # instead of submitting work to a pool nobody will read.
            _terminate_check_pool(pool)
            _CHECK_PASS_ACTIVE = False
            raise OptimiseCancelled()
        slot_by_page = {page: slot for slot, page in enumerate(page_list)}
        before = len(results)
        saved_completed = completed
        pending: dict = {}
        done_pages: set[int] = set()
        to_submit = list(page_list)
        try:
            # Windowed submission: at most `helpers` pages in flight, so each
            # page deadline runs from when a worker picks the page up, not from
            # when it queued behind other pages.
            while to_submit and len(pending) < helpers:
                p = to_submit.pop(0)
                task = (ref_path, cand_path, p, limits, compare_sample_text)
                pending[pool.apply_async(
                    _check_page_entry,
                    (task, _CHECK_PAGE_WORKER, slot_by_page[p]),
                )] = (
                    p,
                    time.monotonic() + _CHECK_PAGE_DEADLINE_S,
                )
            while pending:
                if _stop_requested():
                    _terminate_check_pool(pool)
                    raise OptimiseCancelled()
                _refresh_tracked_pool_workers(pool, tracked_workers)
                progressed = False
                for async_result in list(pending):
                    if not async_result.ready():
                        continue
                    page_number, _deadline = pending.pop(async_result)
                    data = async_result.get()
                    results.append(
                        _page_result_from_pool_payload(page_number, data, limits)
                    )
                    _refresh_tracked_pool_workers(pool, tracked_workers)
                    done_pages.add(page_number)
                    _bump_progress()
                    progressed = True
                    while to_submit and len(pending) < helpers:
                        p = to_submit.pop(0)
                        task = (ref_path, cand_path, p, limits, compare_sample_text)
                        pending[pool.apply_async(
                    _check_page_entry,
                    (task, _CHECK_PAGE_WORKER, slot_by_page[p]),
                )] = (
                            p,
                            time.monotonic() + _CHECK_PAGE_DEADLINE_S,
                        )
                if not pending:
                    break
                now = time.monotonic()
                timed_out = [
                    page_number
                    for page_number, deadline in pending.values()
                    if now > deadline
                ]
                if timed_out:
                    _refresh_tracked_pool_workers(pool, tracked_workers)
                    reasons_by_page = _timed_out_reasons(
                        timed_out, tracked_workers, worker_registry, slot_by_page
                    )
                    _terminate_check_pool(pool)
                    for page_number in timed_out:
                        results.append(
                            PageVisualResult(
                                page=page_number,
                                ok=False,
                                text_same=False,
                                px_not_explained=0,
                                max_px_diff=0,
                                max_disp_mm=None,
                                reason=reasons_by_page[page_number],
                                skipped_render=False,
                            )
                        )
                        done_pages.add(page_number)
                        _bump_progress()
                    remaining = [p for p in page_list if p not in done_pages]
                    if remaining:
                        _run_parallel(None, remaining)
                    results.sort(key=lambda r: r.page)
                    return True
                if not progressed:
                    time.sleep(_CHECK_POLL_S)

            def _close_and_join() -> None:
                pool.close()
                pool.join()

            if not _run_bounded_quietly(
                _close_and_join, timeout_s=_CHECK_POOL_CLOSE_JOIN_TIMEOUT_S
            ):
                # Bounded close and join timed out: fall back to the
                # bounded terminate instead of leaving workers behind.
                _terminate_check_pool(pool)
        except OptimiseCancelled:
            _terminate_check_pool(pool)
            raise
        except Exception as exc:
            if _stop_requested():
                _terminate_check_pool(pool)
                raise OptimiseCancelled()
            if _is_cancel_error(exc):
                _terminate_check_pool(pool)
                raise OptimiseCancelled() from exc
            del results[before:]
            completed = saved_completed
            _terminate_check_pool(pool)
            return False
        finally:
            if _CHECK_POOL is pool:
                _CHECK_POOL = None
                _CHECK_POOL_HELPERS = 0
            _CHECK_PASS_ACTIVE = False
        results.sort(key=lambda r: r.page)
        return True

    def _run_parallel(
        workers: list[_FrozenJobWorker] | None,
        pages: list[int] | None = None,
    ) -> None:
        from concurrent.futures import FIRST_COMPLETED, wait

        global _ACTIVE_VISUAL_POOL
        if pages is None:
            pages = page_list
        pending: dict = {}
        pool = ThreadPoolExecutor(max_workers=helpers)
        _ACTIVE_VISUAL_POOL = pool
        finished = False
        try:
            for p in pages:
                if _stop_requested():
                    raise OptimiseCancelled()
                fut = pool.submit(_check_page, p, workers)
                pending[fut] = p
            # Poll with wait(timeout=...) instead of as_completed: a
            # terminate from another thread cancels the queued futures
            # and shuts this pool down, which never wakes as_completed,
            # so it would block forever with running pages outstanding.
            # Polling sees cancel and terminate within one interval.
            remaining = set(pending)
            while remaining:
                if _stop_requested():
                    raise OptimiseCancelled()
                done, remaining = wait(
                    remaining,
                    timeout=_CHECK_POLL_S,
                    return_when=FIRST_COMPLETED,
                )
                if _stop_requested():
                    raise OptimiseCancelled()
                for fut in done:
                    try:
                        result = fut.result()
                    except Exception as exc:
                        if _is_cancel_error(exc):
                            raise OptimiseCancelled() from exc
                        raise
                    results.append(result)
                    _bump_progress()
            finished = True
        finally:
            if _ACTIVE_VISUAL_POOL is pool:
                _ACTIVE_VISUAL_POOL = None
            # On cancel or error, do not wait for in-flight pages: cancel the
            # queued futures and let running ones be abandoned (frozen workers
            # are force-closed by their pool context right after this).
            pool.shutdown(wait=finished, cancel_futures=not finished)
        results.sort(key=lambda r: r.page)

    if use_parallel and frozen:
        with frozen_visual_workers_pool(helpers, cancel=cancel) as workers:
            _run_parallel(workers)
    elif use_parallel:
        if not _run_process_pool():
            _run_parallel(None)
    elif frozen:
        with frozen_visual_worker_session(cancel=cancel):
            _run_serial(None)
    else:
        _run_serial(None)
    failed = [r.page for r in results if not r.ok]
    return failed, results


def limits_for_preset(preset: str) -> VisualLimits:
    # Pixel budgets are far tighter than the old 12,000 / 20,000. A damaged page from
    # the Separation colour bug differed by 3,389 pixels, well under the old Best
    # budget, so the old limits could not catch it. The tighter budgets still leave
    # room for the image recompression Balanced and Smallest Size do on typical
    # drawing pages (mostly linework), and when a page goes over, that page alone
    # falls back to the original, which is the safe direction. The text ink check
    # in check_page_visual catches text painted in the background colour even when
    # the total pixel count stays under these budgets.
    if preset == "good":
        return VisualLimits(
            max_px_not_explained_1px=500,
            max_dark_displacement_mm=None,
            verify_dpi=100,
        )
    if preset == "better":
        return VisualLimits(
            max_px_not_explained_1px=4_000,
            max_dark_displacement_mm=2.5,
            verify_dpi=100,
        )
    return VisualLimits(
        max_px_not_explained_1px=8_000,
        max_dark_displacement_mm=2.5,
        verify_dpi=100,
    )