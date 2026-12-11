"""Plain-language errors for GUI and CLI."""
from __future__ import annotations

import errno


def _redacted_exception_text(exc: BaseException) -> str:
    from .run_log import redact_exception_paths

    return redact_exception_paths(str(exc), exc)


def _redacted_path(value: object) -> str:
    from .run_log import redact_path

    return redact_path(str(value))


class OptimiseCancelled(Exception):
    """Optimise run was cancelled before completing."""


class CadcompPageTimeout(Exception):
    """A single page exceeded the cadcomp time limit."""


class CadcompPoolSpawnStall(Exception):
    """Parallel cadcomp workers made no start/finish progress within the stall window."""


KEPT_ORIGINAL_STATUS_LABEL = "Kept original"

PROTECTED_ORIGINAL_MESSAGE = (
    "The optimised copy cannot have the same name and place as the "
    "original. The original was not changed."
)

SKIPPED_LOCKED_PDF_MESSAGE = (
    "Skipped. This PDF is locked for editing. The original was not changed."
)


def user_message(exc: BaseException) -> str:
    from .content_limits import PageContentTooLarge
    from .io_util import ProtectedOriginalError

    if isinstance(exc, ProtectedOriginalError):
        return PROTECTED_ORIGINAL_MESSAGE

    if isinstance(exc, CadcompPageTimeout):
        return (
            "Compressing linework took too long on one page. The original was not changed."
        )
    if isinstance(exc, CadcompPoolSpawnStall):
        detail = _redacted_exception_text(exc).strip()
        if detail:
            return (
                f"Parallel linework compression stalled ({detail}). "
                "The original was not changed."
            )
        return (
            "Parallel linework compression stalled. The original was not changed."
        )
    if isinstance(exc, PageContentTooLarge):
        return _redacted_exception_text(exc)
    from .content_limits import PageContentUnreadable

    if isinstance(exc, PageContentUnreadable):
        return _redacted_exception_text(exc)
    if isinstance(exc, OptimiseCancelled):
        return (
            "Cancelled. The original was not changed, and no output file was written."
        )
    if isinstance(exc, FileNotFoundError):
        return "Could not find that file. It may have been moved or renamed."
    if isinstance(exc, PermissionError):
        return (
            "Could not read or write the file. Check that it is not open "
            "elsewhere, and that you have permission."
        )
    if isinstance(exc, OSError) and exc.errno in (errno.EACCES, errno.EPERM):
        return (
            "Could not read or write the file. Check that it is not open "
            "elsewhere, and that you have permission."
        )
    if isinstance(exc, ValueError) and "limit is" in str(exc):
        return _redacted_exception_text(exc)
    text = str(exc).lower()
    if getattr(exc, "dpo_step", None):
        return _generic_message(exc)
    if "password" in text or "encrypt" in text:
        return "This PDF is password-protected, so it could not be opened."
    return _generic_message(exc)


_STEP_PHRASES: dict[str, str] = {
    "opening the file": "opening the file",
    "reading the encryption settings": "reading the encryption settings",
    "compressing images": "compressing images",
    "compressing linework": "compressing linework",
    "checking the pages against the original": "checking the pages against the original",
    "checking the finished file": "checking the finished file",
    "preparing the finished file": "preparing the finished file",
    "saving the finished file": "saving the finished file",
    "starting the run": "starting the run",
}

# Failures before optimise starts; a step prefix would read oddly.
_PRE_RUN_REASON_PREFIXES: tuple[str, ...] = (
    "Could not open this file.",
    "This PDF needs a password",
    "This PDF is password-protected",
    "Skipped. This PDF is locked for editing.",
    "The optimised copy cannot",
    "A file called",
    "Could not replace",
    "Could not save",
    "The save folder",
    "Could not create the save folder",
    "Cancelled.",
)


def while_step_message(step: str | None, detail: str) -> str:
    """Plain reason when the original was kept, naming the step when relevant."""
    text = (detail or "").strip()
    if not text:
        text = "The run could not finish. The original was not changed."
        step = step or "starting the run"
    if not step or step == "starting the run":
        return text
    if text.startswith(_PRE_RUN_REASON_PREFIXES):
        return text
    phrase = _STEP_PHRASES.get(step, step)
    lower = text.lower()
    if phrase in lower or step in lower:
        return text
    if text.startswith("While "):
        return text
    body = text[0].lower() + text[1:] if text else text
    return f"While {phrase}, {body}"


def kept_original_reason(*, message: str, failure_step: str | None) -> str:
    return while_step_message(failure_step, message)


def format_kept_original_line(
    file_name: str, *, message: str, failure_step: str | None
) -> str:
    reason = kept_original_reason(message=message, failure_step=failure_step)
    reason = reason.strip()
    if not reason:
        reason = "The run could not finish. The original was not changed."
    return f"{file_name}: kept original. {reason}"


def format_kept_original_result(file_name: str, result: object) -> str:
    """Format a kept-original line from an :class:`OptimiseResult` (or similar)."""
    message = str(getattr(result, "message", "") or "")
    failure_step = getattr(result, "failure_step", None)
    return format_kept_original_line(
        file_name, message=message, failure_step=failure_step
    )


def _generic_message(exc: BaseException) -> str:
    step = getattr(exc, "dpo_step", None)
    text = "Could not optimise this file."
    if step:
        text += f" It stopped while {_STEP_PHRASES.get(step, step)}."
    text += " The original was not changed."
    log = getattr(exc, "_dpo_log_path", None)
    if log is not None:
        text += f" Details were saved to {_redacted_path(log)}."
    return text
