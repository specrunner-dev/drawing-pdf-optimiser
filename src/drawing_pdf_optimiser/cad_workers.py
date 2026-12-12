"""Cadcomp process-pool sizing from CPU and available memory."""
from __future__ import annotations

import math
import os
import sys

_MAX_PAGE_TIMEOUT_S = 1800.0


_CADCOMP_PROCESS_RESERVE_MB = 1000
_CADCOMP_HEADROOM_MB = 300
_UNKNOWN_MB_PER_WORKER = 600
_UNKNOWN_MEMORY_DEFAULT_WORKERS = 2


def cadcomp_mb_per_worker(largest_page_decoded_mib: int | None) -> int:
    """Per-worker RAM budget from largest decoded page size (MiB), or 600 if unknown."""
    if largest_page_decoded_mib is None:
        return _UNKNOWN_MB_PER_WORKER
    raw = 220 + 10 * largest_page_decoded_mib
    return min(1200, max(300, raw))


def _linux_memavailable_mb() -> int | None:
    try:
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    kb = int(line.split()[1])
                    return kb // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def available_memory_mb() -> int | None:
    """Approximate available physical memory in MiB, or None if unknown."""
    if sys.platform == "win32":
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return None
            return int(stat.ullAvailPhys // (1024 * 1024))
        except (AttributeError, OSError, ValueError):
            return None
    mem = _linux_memavailable_mb()
    if mem is not None:
        return mem
    try:
        pages = os.sysconf("SC_AVPHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if pages <= 0 or page_size <= 0:
            return None
        return int((pages * page_size) // (1024 * 1024))
    except (AttributeError, OSError, ValueError):
        return None


def cadcomp_page_timeout_s(
    preset: str = "good",
    raw_content_bytes: int = 0,
) -> float:
    """Per-page cadcomp wall-clock limit (worker time, not queue wait)."""
    raw = os.environ.get("DPO_CADCOMP_PAGE_TIMEOUT_S")
    if raw is not None:
        try:
            value = float(raw)
            if math.isfinite(value) and value > 0:
                return min(_MAX_PAGE_TIMEOUT_S, value)
        except (TypeError, ValueError):
            pass
    bases = {"good": 120.0, "better": 240.0, "best": 600.0}
    base = bases.get(preset.lower().strip(), 120.0)
    mib = max(0.0, raw_content_bytes) / (1024 * 1024)
    return min(_MAX_PAGE_TIMEOUT_S, base + 60.0 * mib)


def choose_cadcomp_workers(
    *,
    largest_page_decoded_mib: int | None = None,
    mb_per_worker: int | None = None,
    max_workers: int = 8,
) -> int:
    """Process count for cadcomp page pool; 0 means in-process (no pool)."""
    if mb_per_worker is None:
        mb_per_worker = cadcomp_mb_per_worker(largest_page_decoded_mib)
    cpus = os.cpu_count() or 1
    reserve = 2 if cpus > 2 else 1
    by_cpu = max(1, min(max_workers, cpus - reserve))
    avail = available_memory_mb()
    if avail is None:
        by_mem = _UNKNOWN_MEMORY_DEFAULT_WORKERS
    else:
        budget = max(
            0,
            avail - _CADCOMP_PROCESS_RESERVE_MB - _CADCOMP_HEADROOM_MB,
        )
        by_mem = max(1, budget // mb_per_worker)
    chosen = min(by_cpu, by_mem, max_workers)
    if chosen <= 1:
        return 0
    return chosen


def choose_deflate_threads(*, cap: int = 8) -> int:
    cpus = os.cpu_count() or 1
    return max(1, min(cap, cpus))


_VISUAL_HELPER_RESERVE_MB = 800
_VISUAL_HELPER_HEADROOM_MB = 200
_VISUAL_MB_PER_HELPER = 350


def choose_visual_helpers(*, max_helpers: int = 8) -> int:
    """Parallel PDFium helpers for visual check pages; 0 or 1 means sequential.

    Sized to the CPU count minus one, capped at max_helpers, and still bounded
    by the memory budget below: each helper is a worker process with its own
    renders in flight.
    """
    cpus = os.cpu_count() or 1
    by_cpu = max(1, min(max_helpers, cpus - 1))
    avail = available_memory_mb()
    if avail is None:
        by_mem = _UNKNOWN_MEMORY_DEFAULT_WORKERS
    else:
        budget = max(0, avail - _VISUAL_HELPER_RESERVE_MB - _VISUAL_HELPER_HEADROOM_MB)
        by_mem = max(1, budget // _VISUAL_MB_PER_HELPER)
    chosen = min(by_cpu, by_mem, max_helpers)
    if chosen <= 1:
        chosen = 0
    override = os.environ.get("DPO_VISUAL_HELPERS")
    if override is not None:
        try:
            n = int(override)
            if n >= 2 and chosen >= 2:
                return min(chosen, max_helpers, n)
        except ValueError:
            pass
    return chosen