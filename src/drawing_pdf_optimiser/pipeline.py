"""Single entry point: optimise(in_path, out_path, preset)."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pikepdf

from ._version import __version__
from .cadcomp import run_cadcomp
from .pdf_access import (
    PdfAccess,
    apply_output_encryption,
    classify_pdf_access_with_error,
    encryption_for_output,
)
from .errors import (
    OptimiseCancelled,
    PROTECTED_ORIGINAL_MESSAGE,
    SKIPPED_LOCKED_PDF_MESSAGE,
    user_message,
    while_step_message,
)
from .fallback import restore_original_pages
from .guards import check_input_size
from .outputs import is_same_file, validate_output_dir
from .images import run_image_step
from .stream_merge import run_stream_merge
from .io_util import (
    ProtectedOriginalError,
    atomic_copy_file,
    atomic_replace_file,
    cleanup_stale_temp_files,
    file_identity,
)
from .presets import PRESETS, PresetName, normalise_preset
from .run_log import log_failure, log_success, redact_exception_paths, redact_network_paths, redact_path
from .verify_checks import verify_output
from .visual_verify import (
    _ensure_page_sizes,
    find_failing_pages,
    frozen_worker_process_starts,
    limits_for_preset,
    user_fallback_reason,
)


@dataclass
class OptimiseResult:
    success: bool
    kept_original: bool
    in_path: str
    out_path: str | None
    preset: PresetName
    bytes_in: int
    bytes_out: int | None
    percent_saved: float | None
    seconds: float
    message: str
    verify_ok: bool
    failure_step: str | None = None
    fallback_pages: list[int] = field(default_factory=list)
    details: dict = field(default_factory=dict)


def _default_out_path(in_path: str) -> str:
    p = Path(in_path)
    return str(p.with_name(f"{p.stem}-optimised{p.suffix}"))


_STAGE_IMAGES = 0.15
_STAGE_CADCOMP = 0.55
_STAGE_VISUAL = 0.25
_STAGE_SAVE = 0.05


def _emit_progress(
    progress: Callable[[float, str], None] | None,
    fraction: float,
    step: str,
) -> None:
    if progress is not None:
        progress(min(1.0, max(0.0, fraction)), step)


def _check_cancel(cancel: Callable[[], bool] | None) -> None:
    if cancel is not None and cancel():
        raise OptimiseCancelled()


MAX_FALLBACK_REASON_LINES = 20


def _detail_page(detail) -> int | None:
    value = detail.get("page") if isinstance(detail, dict) else getattr(detail, "page", None)
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            value = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            return None
    return value if value > 0 else None


def _detail_ok(detail) -> bool:
    value = detail.get("ok") if isinstance(detail, dict) else getattr(detail, "ok", None)
    return bool(value)


def fallback_reason_pairs(details, fallback_pages=None) -> list[tuple[int, str]]:
    """(page, plain reason) pairs for left-as-original pages, in page order.

    ``details`` is the visual check detail list (PageVisualResult objects or
    the plain dicts stored in result.details). When ``fallback_pages`` is
    None the failed pages are taken from the details themselves.
    """
    entries = list(details or [])
    if fallback_pages is None:
        pages = [
            page
            for page in (_detail_page(entry) for entry in entries if not _detail_ok(entry))
            if page is not None
        ]
    else:
        pages = []
        for page in fallback_pages:
            if isinstance(page, bool):
                continue
            try:
                number = int(page)
            except (TypeError, ValueError, OverflowError):
                continue
            if number > 0:
                pages.append(number)
    by_page: dict[int, object] = {}
    for entry in entries:
        page = _detail_page(entry)
        if page is not None and page not in by_page:
            by_page[page] = entry
    pairs: list[tuple[int, str]] = []
    seen: set[int] = set()
    for page in sorted(set(pages)):
        if page in seen:
            continue
        seen.add(page)
        detail = by_page.get(page)
        reason = user_fallback_reason(detail) if detail is not None else "page looks different"
        pairs.append((page, reason))
    return pairs


def format_fallback_reason_lines(details, fallback_pages=None, *, cap: int = MAX_FALLBACK_REASON_LINES) -> list[str]:
    """Indented per-page reason lines for the GUI log and CLI output, capped."""
    pairs = fallback_reason_pairs(details, fallback_pages)
    shown = pairs[:cap] if cap and cap > 0 else pairs
    lines = [f"    Page {page}: {reason}" for page, reason in shown]
    hidden = len(pairs) - len(shown)
    if hidden > 0:
        lines.append(f"    And {hidden} more pages left as original.")
    return lines


def fallback_reason_summary(details, fallback_pages=None, *, cap: int = MAX_FALLBACK_REASON_LINES) -> str:
    """Inline summary such as '2 (text changed), 5 (image changed)', capped."""
    pairs = fallback_reason_pairs(details, fallback_pages)
    if not pairs:
        return ""
    shown = pairs[:cap] if cap and cap > 0 else pairs
    text = ", ".join(f"{page} ({reason})" for page, reason in shown)
    hidden = len(pairs) - len(shown)
    if hidden > 0:
        text += f", and {hidden} more"
    return text


def result_fallback_reason_lines(result, *, cap: int = MAX_FALLBACK_REASON_LINES) -> list[str]:
    """Reason lines for an OptimiseResult, taken from its stored details."""
    details = (getattr(result, "details", None) or {}).get("visual_check") or []
    return format_fallback_reason_lines(
        details, getattr(result, "fallback_pages", None), cap=cap
    )


def result_fallback_reason_summary(result, *, cap: int = MAX_FALLBACK_REASON_LINES) -> str:
    details = (getattr(result, "details", None) or {}).get("visual_check") or []
    return fallback_reason_summary(
        details, getattr(result, "fallback_pages", None), cap=cap
    )


def linework_skip_user_line(cad_stats: dict) -> str:
    n = int(cad_stats.get("skipped_page_count", 0) or 0)
    if n == 1:
        return (
            "The linework on 1 page could not be processed, "
            "so it was left as it is."
        )
    if n > 1:
        return (
            f"The linework on {n} pages could not be processed, "
            "so it was left as it is."
        )
    return ""


def _cannot_open_message(
    in_path: str, bytes_in: int, preset_key: str, exc: Exception | None
) -> str:
    path = None
    if exc is not None:
        path = log_failure(
            "opening the file",
            exc,
            file_name=Path(in_path).name,
            file_bytes=bytes_in,
            preset=preset_key,
            version=__version__,
        )
    text = (
        "Could not open this file. It may be damaged, or another program may "
        "have it open. The original was not changed."
    )
    if path is not None:
        text += f" Details were saved to {redact_path(str(path))}."
    return text


def optimise(
    in_path: str,
    out_path: str | None = None,
    preset: PresetName | str = "good",
    *,
    verify: bool = True,
    progress: Callable[[float, str], None] | None = None,
    cancel: Callable[[], bool] | None = None,
    continue_on_locked: Callable[[str], bool] | None = None,
    overwrite: bool = False,
) -> OptimiseResult:
    """Optimise one PDF.

    ``overwrite`` lets an existing *output* file be replaced. The original is never
    replaced, whatever this is set to.
    """
    t0 = time.monotonic()
    preset_key = normalise_preset(preset)
    cfg = PRESETS[preset_key]
    in_path = os.path.abspath(in_path)
    if not os.path.isfile(in_path):
        raise FileNotFoundError(in_path)
    source_id = file_identity(in_path)

    check_input_size(in_path)
    bytes_in = os.path.getsize(in_path)
    in_name = Path(in_path).name
    access, open_error = classify_pdf_access_with_error(in_path)
    if access == PdfAccess.CANNOT_OPEN:
        return OptimiseResult(
            success=False,
            kept_original=True,
            in_path=in_path,
            out_path=None,
            preset=preset_key,
            bytes_in=bytes_in,
            bytes_out=None,
            percent_saved=None,
            seconds=time.monotonic() - t0,
            message=_cannot_open_message(in_path, bytes_in, preset_key, open_error),
            verify_ok=False,
            failure_step="opening the file",
            details={},
        )
    if access == PdfAccess.NEEDS_PASSWORD:
        return OptimiseResult(
            success=False,
            kept_original=True,
            in_path=in_path,
            out_path=None,
            preset=preset_key,
            bytes_in=bytes_in,
            bytes_out=None,
            percent_saved=None,
            seconds=time.monotonic() - t0,
            message=(
                "This PDF needs a password to open. The original was not changed."
            ),
            verify_ok=False,
            failure_step="opening the file",
            details={},
        )
    continue_locked = False
    if access == PdfAccess.PERMISSION_LOCKED:
        allowed = (
            continue_on_locked(in_name) if continue_on_locked is not None else False
        )
        if not allowed:
            return OptimiseResult(
                success=False,
                kept_original=True,
                in_path=in_path,
                out_path=None,
                preset=preset_key,
                bytes_in=bytes_in,
                bytes_out=None,
                percent_saved=None,
                seconds=time.monotonic() - t0,
                message=SKIPPED_LOCKED_PDF_MESSAGE,
                verify_ok=False,
                failure_step="opening the file",
                details={},
            )
        continue_locked = True
    out_path = os.path.abspath(out_path or _default_out_path(in_path))
    if is_same_file(out_path, in_path):
        return OptimiseResult(
            success=False,
            kept_original=True,
            in_path=in_path,
            out_path=None,
            preset=preset_key,
            bytes_in=bytes_in,
            bytes_out=None,
            percent_saved=None,
            seconds=time.monotonic() - t0,
            message=PROTECTED_ORIGINAL_MESSAGE,
            verify_ok=False,
            failure_step="opening the file",
            details={},
        )
    if os.path.lexists(out_path) and not overwrite:
        fname = Path(out_path).name
        return OptimiseResult(
            success=False,
            kept_original=True,
            in_path=in_path,
            out_path=None,
            preset=preset_key,
            bytes_in=bytes_in,
            bytes_out=None,
            percent_saved=None,
            seconds=time.monotonic() - t0,
            message=(
                f"A file called {fname} already exists. Existing files are never "
                "overwritten. Rename or move that file if you want to optimise again."
            ),
            verify_ok=False,
            failure_step="opening the file",
            details={},
        )

    folder_error = validate_output_dir(Path(out_path).parent)
    if folder_error is not None:
        return OptimiseResult(
            success=False,
            kept_original=True,
            in_path=in_path,
            out_path=None,
            preset=preset_key,
            bytes_in=bytes_in,
            bytes_out=None,
            percent_saved=None,
            seconds=time.monotonic() - t0,
            message=folder_error,
            verify_ok=False,
            failure_step="saving the finished file",
            details={},
        )

    work = tempfile.mkdtemp(prefix="dpo_")
    fallback_pages: list[int] = []
    visual_details: list = []
    worker_starts_before = frozen_worker_process_starts()
    visual_helper_starts = 0
    verify_helper_starts = 0
    output_written = False
    output_encryption: pikepdf.Encryption | None = None
    step = "starting the run"
    try:
        if continue_locked:
            step = "reading the encryption settings"
            with pikepdf.open(in_path) as _locked_src:
                output_encryption = encryption_for_output(_locked_src)
        _check_cancel(cancel)
        _emit_progress(progress, 0.0, "Starting")
        stage = in_path
        image_stats: dict = {}
        if cfg.image_target_ppi is not None:
            _check_cancel(cancel)
            _emit_progress(progress, 0.02, "Compressing images")
            step = "compressing images"
            img_out = os.path.join(work, "after_images.pdf")
            image_stats = run_image_step(
                stage,
                img_out,
                cfg.image_target_ppi,
                drop_flat_masks=cfg.drop_flat_masks,
            )
            stage = img_out
            _emit_progress(progress, _STAGE_IMAGES, "Compressing images")

        _check_cancel(cancel)
        step = "compressing linework"
        _emit_progress(
            progress,
            _STAGE_IMAGES + 0.02,
            "Compressing linework",
        )
        cand_path = os.path.join(work, "after_cadcomp.pdf")
        cad_base = _STAGE_IMAGES + 0.02
        cad_span = _STAGE_CADCOMP - 0.02

        def _cad_progress(local: float, step: str) -> None:
            _emit_progress(progress, cad_base + cad_span * local, step)

        cad_stats = run_cadcomp(
            stage,
            cand_path,
            elide=cfg.cadcomp["elide"],
            share=cfg.cadcomp["share"],
            K=cfg.cadcomp["K"],
            keep_qq=cfg.cadcomp["keep_qq"],
            dashdots=cfg.cadcomp["dashdots"],
            grid=cfg.cadcomp["grid"],
            dash_tol=cfg.cadcomp["dash_tol"],
            dots=cfg.cadcomp["dots"],
            progress=_cad_progress if progress else None,
            cancel=cancel,
            preset=preset_key,
        )
        _emit_progress(progress, _STAGE_IMAGES + _STAGE_CADCOMP, "Compressing linework")

        report = None
        verify_ok = True
        if verify:
            _check_cancel(cancel)
            limits = limits_for_preset(preset_key)
            visual_base = _STAGE_IMAGES + _STAGE_CADCOMP

            def _visual_progress(local: float, step: str) -> None:
                _emit_progress(
                    progress,
                    visual_base + _STAGE_VISUAL * local,
                    step,
                )

            step = "checking the pages against the original"
            visual_starts_before = frozen_worker_process_starts()
            failed, visual_details = find_failing_pages(
                in_path,
                cand_path,
                limits,
                progress=_visual_progress if progress else None,
                cancel=cancel,
                compare_sample_text=False,
            )
            visual_helper_starts = (
                frozen_worker_process_starts() - visual_starts_before
            )
            if failed:
                fallback_pages = sorted(set(failed))
                fixed = os.path.join(work, "after_fallback.pdf")
                restore_original_pages(in_path, cand_path, fixed, fallback_pages)
                cand_path = fixed

            _check_cancel(cancel)
            _emit_progress(progress, 0.95, "Checking the file")
            step = "checking the finished file"
            verify_starts_before = frozen_worker_process_starts()
            report = verify_output(in_path, cand_path, cancel=cancel)
            _check_cancel(cancel)
            verify_helper_starts = (
                frozen_worker_process_starts() - verify_starts_before
            )
            verify_ok = report.ok

        _check_cancel(cancel)
        _emit_progress(progress, 0.96, "Merging duplicate parts")
        step = "merging duplicate parts of the file"
        merged_path = os.path.join(work, "after_stream_merge.pdf")
        stream_stats = run_stream_merge(cand_path, merged_path, cancel=cancel)
        cand_path = merged_path

        final_cand = os.path.join(work, "final_output.pdf")
        step = "preparing the finished file"
        if output_encryption is not None:
            try:
                apply_output_encryption(cand_path, final_cand, output_encryption)
            except Exception as exc:
                path = log_failure(
                    step,
                    exc,
                    file_name=in_name,
                    file_bytes=bytes_in,
                    preset=preset_key,
                    version=__version__,
                )
                detail = (
                    "The encrypted file could not be saved with the same "
                    "protection. The original was not changed."
                )
                if path is not None:
                    detail += f" Details were saved to {redact_path(str(path))}."
                return OptimiseResult(
                    success=False,
                    kept_original=True,
                    in_path=in_path,
                    out_path=None,
                    preset=preset_key,
                    bytes_in=bytes_in,
                    bytes_out=None,
                    percent_saved=None,
                    seconds=time.monotonic() - t0,
                    message=while_step_message(step, detail),
                    verify_ok=False,
                    failure_step=step,
                    fallback_pages=fallback_pages,
                    details={"version": __version__},
                )
            ship_path = final_cand
        else:
            ship_path = cand_path
        bytes_out = os.path.getsize(ship_path)

        if bytes_out >= bytes_in:
            return OptimiseResult(
                success=False,
                kept_original=True,
                in_path=in_path,
                out_path=None,
                preset=preset_key,
                bytes_in=bytes_in,
                bytes_out=bytes_out,
                percent_saved=None,
                seconds=time.monotonic() - t0,
                message=(
                    "The optimised file is not smaller than the original. "
                    "The original was not changed."
                ),
                verify_ok=verify_ok,
                failure_step=None,
                fallback_pages=fallback_pages,
                details={
                    "cadcomp": cad_stats,
                    "images": image_stats,
                    "stream_merge": stream_stats,
                    "verify": report.__dict__ if report else {},
                    "visual_check": [r.__dict__ for r in visual_details],
                    "version": __version__,
                },
            )

        if verify and not verify_ok:
            raw = (
                " ".join(report.messages)
                if report and report.messages
                else (
                    "The new file did not pass checks. The original was not changed."
                )
            )
            msg = while_step_message("checking the finished file", redact_network_paths(raw))
            return OptimiseResult(
                success=False,
                kept_original=True,
                in_path=in_path,
                out_path=None,
                preset=preset_key,
                bytes_in=bytes_in,
                bytes_out=bytes_out,
                percent_saved=None,
                seconds=time.monotonic() - t0,
                message=msg,
                verify_ok=False,
                failure_step="checking the finished file",
                fallback_pages=fallback_pages,
                details={
                    "cadcomp": cad_stats,
                    "images": image_stats,
                    "stream_merge": stream_stats,
                    "verify": report.__dict__ if report else {},
                    "visual_check": [r.__dict__ for r in visual_details],
                    "version": __version__,
                },
            )

        if os.path.lexists(out_path) and not overwrite:
            fname = Path(out_path).name
            return OptimiseResult(
                success=False,
                kept_original=True,
                in_path=in_path,
                out_path=None,
                preset=preset_key,
                bytes_in=bytes_in,
                bytes_out=bytes_out,
                percent_saved=None,
                seconds=time.monotonic() - t0,
                message=(
                    f"A file called {fname} already exists. Existing files are never "
                    "overwritten. Rename or move that file if you want to optimise again."
                ),
                verify_ok=verify_ok,
                failure_step="saving the finished file",
                fallback_pages=fallback_pages,
                details={
                    "cadcomp": cad_stats,
                    "images": image_stats,
                    "visual_check": [r.__dict__ for r in visual_details],
                    "version": __version__,
                },
            )
        _emit_progress(progress, 0.98, "Saving")
        step = "saving the finished file"
        cleanup_stale_temp_files(os.path.dirname(os.path.abspath(out_path)) or ".")
        try:
            if overwrite:
                atomic_replace_file(
                    ship_path, out_path, protect=in_path, protect_id=source_id
                )
            else:
                atomic_copy_file(ship_path, out_path)
            output_written = True
        except ProtectedOriginalError:
            return OptimiseResult(
                success=False,
                kept_original=True,
                in_path=in_path,
                out_path=None,
                preset=preset_key,
                bytes_in=bytes_in,
                bytes_out=bytes_out,
                percent_saved=None,
                seconds=time.monotonic() - t0,
                message=PROTECTED_ORIGINAL_MESSAGE,
                verify_ok=verify_ok,
                failure_step=step,
                fallback_pages=fallback_pages,
                details={"version": __version__},
            )
        except PermissionError:
            fname = Path(out_path).name
            return OptimiseResult(
                success=False,
                kept_original=True,
                in_path=in_path,
                out_path=None,
                preset=preset_key,
                bytes_in=bytes_in,
                bytes_out=bytes_out,
                percent_saved=None,
                seconds=time.monotonic() - t0,
                message=(
                    f"Could not save {fname}. It may be open in another program, "
                    "or you may not have permission to write there. Close it "
                    "there, check the folder, and try again."
                ),
                verify_ok=verify_ok,
                failure_step=step,
                fallback_pages=fallback_pages,
                details={"version": __version__},
            )
        except FileExistsError as exc:
            fname = Path(out_path).name
            if str(exc).startswith("Output already exists"):
                exists_message = (
                    f"A file called {fname} already exists. Existing files are never "
                    "overwritten. Rename or move that file if you want to optimise again."
                )
            else:
                reason = redact_exception_paths(exc.strerror or str(exc), exc)
                exists_message = (
                    f"Could not save {fname}. The save folder could not be used "
                    f"({reason}). Choose another folder and try again."
                )
            return OptimiseResult(
                success=False,
                kept_original=True,
                in_path=in_path,
                out_path=None,
                preset=preset_key,
                bytes_in=bytes_in,
                bytes_out=bytes_out,
                percent_saved=None,
                seconds=time.monotonic() - t0,
                message=exists_message,
                verify_ok=verify_ok,
                failure_step=step,
                fallback_pages=fallback_pages,
                details={
                    "cadcomp": cad_stats,
                    "images": image_stats,
                    "visual_check": [r.__dict__ for r in visual_details],
                    "version": __version__,
                },
            )
        _emit_progress(progress, 1.0, "Saving")
        saved = 100.0 * (bytes_in - bytes_out) / bytes_in
        msg = "Done."
        skip_phrase = linework_skip_user_line(cad_stats)
        if fallback_pages:
            summary = fallback_reason_summary(visual_details, fallback_pages)
            if summary:
                msg = f"Done. Left as original on pages: {summary}."
            else:
                pages = ", ".join(str(p) for p in fallback_pages)
                msg = f"Done. Left as original on pages: {pages}."
        if skip_phrase:
            msg = f"{msg} {skip_phrase}".strip()
        worker_starts = frozen_worker_process_starts() - worker_starts_before
        elapsed_s = time.monotonic() - t0
        pages_checked = len(visual_details) if verify else 0
        pages_ink_partly = (
            sum(1 for r in visual_details if getattr(r, "text_ink_partly_checked", False))
            if verify
            else 0
        )
        # Failed ink checks (exceptions, invalid payloads) are reported apart
        # from partly checked pages and never counted in the partly total.
        pages_ink_failed = (
            sum(1 for r in visual_details if getattr(r, "text_ink_check_failed", False))
            if verify
            else 0
        )
        try:
            # Cached from the visual checks when checks ran. When checks were off
            # this opens the input once, only to count pages for the log line.
            pages_total = len(_ensure_page_sizes(in_path))
        except Exception:
            pages_total = pages_checked
        log_success(
            preset=preset_key,
            checks_on=bool(verify),
            pages_checked=pages_checked,
            pages_total=pages_total,
            pages_ink_partly_checked=pages_ink_partly,
            pages_ink_check_failed=pages_ink_failed,
            bytes_in=bytes_in,
            bytes_out=bytes_out,
            elapsed_s=elapsed_s,
            file_name=in_name,
            version=__version__,
            fallback_reasons=(
                fallback_reason_pairs(visual_details, fallback_pages) if verify else []
            ),
        )
        return OptimiseResult(
            success=True,
            kept_original=False,
            in_path=in_path,
            out_path=out_path,
            preset=preset_key,
            bytes_in=bytes_in,
            bytes_out=bytes_out,
            percent_saved=round(saved, 2),
            seconds=elapsed_s,
            message=msg,
            verify_ok=True,
            fallback_pages=fallback_pages,
            details={
                "cadcomp": cad_stats,
                "images": image_stats,
                "stream_merge": stream_stats,
                "visual_check": [r.__dict__ for r in visual_details],
                "pages_checked": pages_checked,
                "pages_total": pages_total,
                "ink_partly_checked_pages": pages_ink_partly,
                "ink_check_failed_pages": pages_ink_failed,
                "frozen_worker_starts": worker_starts,
                "visual_helper_starts": visual_helper_starts,
                "verify_helper_starts": verify_helper_starts,
                "version": __version__,
            },
        )
    except OptimiseCancelled:
        if output_written and os.path.isfile(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        return OptimiseResult(
            success=False,
            kept_original=True,
            in_path=in_path,
            out_path=None,
            preset=preset_key,
            bytes_in=bytes_in,
            bytes_out=None,
            percent_saved=None,
            seconds=time.monotonic() - t0,
            message=(
                "Cancelled. The original was not changed, and no output file was written."
            ),
            verify_ok=False,
            failure_step=None,
            fallback_pages=[],
            details={"version": __version__, "cancelled": True},
        )
    except pikepdf.PasswordError as exc:
        return OptimiseResult(
            success=False,
            kept_original=True,
            in_path=in_path,
            out_path=None,
            preset=preset_key,
            bytes_in=bytes_in,
            bytes_out=None,
            percent_saved=None,
            seconds=time.monotonic() - t0,
            message=user_message(exc),
            verify_ok=False,
            failure_step="opening the file",
            fallback_pages=[],
            details={"version": __version__},
        )
    except Exception as exc:
        log_failure(
            step,
            exc,
            file_name=in_name,
            file_bytes=bytes_in,
            preset=preset_key,
            version=__version__,
        )
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)