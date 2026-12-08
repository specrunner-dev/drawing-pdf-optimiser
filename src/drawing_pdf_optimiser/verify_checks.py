"""Pre-ship verification: page count, text, structure via pikepdf."""
from __future__ import annotations

import os
import sys
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Callable

import pikepdf

from . import visual_verify as _vv
from .errors import OptimiseCancelled
from .visual_verify import (
    _active_frozen_worker,
    frozen_visual_worker_session,
    frozen_visual_workers_pool,
    page_text_safe,
    pdf_all_texts_safe,
)


@dataclass
class VerifyReport:
    ok: bool
    page_count_ok: bool
    text_ok: bool
    structure_ok: bool
    text_diff_pages: list[int] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)


def _diff_texts(ref_texts: list[str], cand_texts: list[str]) -> list[int]:
    n = min(len(ref_texts), len(cand_texts))
    out: list[int] = []
    for i in range(n):
        if ref_texts[i] != cand_texts[i]:
            out.append(i + 1)
    if len(ref_texts) != len(cand_texts):
        for i in range(n, max(len(ref_texts), len(cand_texts))):
            out.append(i + 1)
    return out


def _pages_with_text_diff_impl(ref_path: str, cand_path: str) -> list[int]:
    # PDFium is not thread-safe in-process; extract reference and candidate serially.
    ref_texts = pdf_all_texts_safe(ref_path)
    cand_texts = pdf_all_texts_safe(cand_path)
    if ref_texts is not None and cand_texts is not None:
        return _diff_texts(ref_texts, cand_texts)
    out: list[int] = []
    with pikepdf.open(ref_path) as ref:
        n = len(ref.pages)
    for i in range(n):
        tr = page_text_safe(ref_path, i)
        tc = page_text_safe(cand_path, i)
        if tr is None or tc is None or tr != tc:
            out.append(i + 1)
    return out


def _parallel_text_enabled() -> bool:
    return os.environ.get("DPO_PARALLEL_TEXT", "1").strip().lower() not in ("0", "off", "false", "no")


def _parallel_text_diff(
    ref_path: str,
    cand_path: str,
    cancel: Callable[[], bool] | None = None,
) -> list[int] | None:
    """Extract reference and candidate text at the same time, one frozen helper each.

    Each helper is its own process, so PDFium is never shared between threads. Returns None
    when this path cannot give an answer (helpers did not start, or a side returned None);
    the caller then runs the original one-helper path."""
    if cancel is not None and cancel():
        raise OptimiseCancelled()
    res: dict[str, list[str] | None] = {}
    try:
        with frozen_visual_workers_pool(2, cancel=cancel) as workers:
            if len(workers) != 2:
                return None

            def run(key: str, path: str, worker) -> None:
                _vv._TLS_FROZEN_WORKER.worker = worker
                try:
                    res[key] = pdf_all_texts_safe(path)
                except Exception:
                    res[key] = None
                finally:
                    _vv._TLS_FROZEN_WORKER.worker = None

            threads = [
                threading.Thread(target=run, args=("ref", ref_path, workers[0]), daemon=True),
                threading.Thread(target=run, args=("cand", cand_path, workers[1]), daemon=True),
            ]
            for t in threads:
                t.start()
            for t in threads:
                while t.is_alive():
                    if cancel is not None and cancel():
                        raise OptimiseCancelled()
                    t.join(0.1)
    except OptimiseCancelled:
        raise
    except Exception:
        return None
    ref_texts, cand_texts = res.get("ref"), res.get("cand")
    if ref_texts is None or cand_texts is None:
        return None
    return _diff_texts(ref_texts, cand_texts)


def pages_with_text_diff(
    ref_path: str,
    cand_path: str,
    cancel: Callable[[], bool] | None = None,
) -> list[int]:
    need_frozen_session = (
        getattr(sys, "frozen", False) and _active_frozen_worker() is None
    )
    if need_frozen_session and _parallel_text_enabled():
        out = _parallel_text_diff(ref_path, cand_path, cancel=cancel)
        if out is not None:
            return out
    session = (
        frozen_visual_worker_session(cancel=cancel) if need_frozen_session else nullcontext()
    )
    with session:
        return _pages_with_text_diff_impl(ref_path, cand_path)


def check_pdf_structure(path: str) -> tuple[bool, str]:
    try:
        with pikepdf.open(path) as pdf:
            _ = len(pdf.pages)
    except Exception:
        return False, "structure"
    return True, ""


def verify_output(
    ref_path: str,
    cand_path: str,
    *,
    run_structure: bool = True,
    cancel: Callable[[], bool] | None = None,
) -> VerifyReport:
    if cancel is not None and cancel():
        raise OptimiseCancelled()
    messages: list[str] = []
    text_diff_pages: list[int] = []
    with pikepdf.open(ref_path) as ref, pikepdf.open(cand_path) as cand:
        ref_n = len(ref.pages)
        cand_n = len(cand.pages)
        page_ok = ref_n == cand_n
        if not page_ok:
            messages.append(
                f"The new file has {cand_n} pages, but the original has {ref_n}. "
                "The original was not changed."
            )
        text_ok = True
        if page_ok:
            text_diff_pages = pages_with_text_diff(ref_path, cand_path, cancel=cancel)
            text_ok = not text_diff_pages
            if not text_ok:
                listed = ", ".join(str(p) for p in text_diff_pages[:12])
                messages.append(
                    f"The text does not match the original on pages: {listed}. "
                    "The original was not changed."
                )

    structure_ok = True
    if run_structure:
        structure_ok, _ = check_pdf_structure(cand_path)
        if not structure_ok:
            messages.append(
                "The new file's internal layout did not check out. "
                "The original was not changed."
            )

    ok = page_ok and text_ok and structure_ok
    return VerifyReport(
        ok=ok,
        page_count_ok=page_ok,
        text_ok=text_ok,
        structure_ok=structure_ok,
        text_diff_pages=text_diff_pages,
        messages=messages,
    )
