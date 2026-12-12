"""A small local log of finished runs, so a run can be traced after the fact.

Each successful run adds one summary line. A failed run adds the step that
stopped, the preset and version, and the full traceback. The log stays on this
computer. Nothing is sent anywhere.
"""
from __future__ import annotations

import errno
import math
import os
import platform
import re
import stat
import sys
import time
import traceback
import unicodedata
from pathlib import Path

from .settings import APP_FOLDER_NAME

LOG_FILE_NAME = "drawing-pdf-optimiser.log"
MAX_LOG_BYTES = 256 * 1024
_LOG_FILE_MODE = 0o600


def log_dir() -> Path:
    """Folder that holds the log (per user, on this computer, not synced)."""
    override = os.environ.get("DPO_LOG_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(
            Path.home() / "AppData" / "Local"
        )
        return Path(base) / APP_FOLDER_NAME / "Logs"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "drawing-pdf-optimiser"


def log_path() -> Path:
    return log_dir() / LOG_FILE_NAME


def _profile_token() -> str:
    return "%USERPROFILE%" if sys.platform == "win32" else "~"


def _profile_prefixes() -> list[str]:
    raw: list[str] = []
    if sys.platform == "win32":
        env = os.environ.get("USERPROFILE")
        if env:
            raw.append(env)
    else:
        env = os.environ.get("HOME")
        if env:
            raw.append(env)
    try:
        raw.append(str(Path.home()))
    except (OSError, RuntimeError):
        pass
    return _prefixes_from(raw)


def _prefixes_from(raw: list[str]) -> list[str]:
    prefixes: list[str] = []
    seen: set[str] = set()
    for item in raw:
        candidates = [item]
        try:
            candidates.append(str(Path(item).expanduser().resolve()))
        except (OSError, RuntimeError):
            pass
        for candidate in candidates:
            prefix = candidate.rstrip("\\/")
            if not prefix:
                continue
            key = prefix.lower() if sys.platform == "win32" else prefix
            if key not in seen:
                seen.add(key)
                prefixes.append(prefix)
    prefixes.sort(key=len, reverse=True)
    return prefixes


def _redaction_prefixes() -> list[str]:
    raw = _profile_prefixes()
    override = os.environ.get("DPO_LOG_DIR", "").strip()
    if override:
        raw = raw + _prefixes_from([override])
    raw.sort(key=len, reverse=True)
    return raw


_UNC_HOST = r"(?:\[[^\]\s\"'<>]{1,64}+\]|[^\s\\/\"'<>|:*?\[]+)"
_UNC_BACKSLASH_PATH = re.compile(
    r"(?<!\\)(?<![\w:])\\{2,}(?:\?\\(?i:UNC)\\)?" + _UNC_HOST + r"[^\r\n]*"
)
_UNC_SLASH_PATH = re.compile(r"(?<![\w:/])//" + _UNC_HOST + r"/[^\r\n]*")
_FILE_UNC_PATH = re.compile(
    r"(?<![\w])file:(?://|////)" + _UNC_HOST + r"(?=$|[/\s\"'`,)\};])[^\r\n]*",
    re.IGNORECASE,
)
_NETWORK_VALUE_PREFIX = re.compile(
    r"(?:\\{2,}(?:\?\\(?i:UNC)\\)?|//|file:(?://|////))" + _UNC_HOST,
    re.IGNORECASE,
)
_QUOTED_NETWORK = re.compile(
    r"(?P<quote>'|\")(?=" + _NETWORK_VALUE_PREFIX.pattern + r")[^\r\n]*(?P=quote)",
    re.IGNORECASE,
)
_NETWORK_TOKEN = r"\\<network-folder>"


def redact_path(path: str) -> str:
    """Replace a network path value with the token; local paths stay unchanged."""
    if _NETWORK_VALUE_PREFIX.match(path):
        return _NETWORK_TOKEN
    return path


def _quoted_network_token(match: re.Match[str]) -> str:
    quote = match.group("quote")
    return f"{quote}{_NETWORK_TOKEN}{quote}"


def redact_network_paths(text: str) -> str:
    """Redact network paths in free text.

    A quoted string whose content starts with a network prefix is redacted
    whole, up to the last matching quote on the line. An unquoted network
    path is redacted to the end of the line.
    Messages built by the app should redact path values with redact_path
    before formatting instead of relying on this.
    """
    text = _QUOTED_NETWORK.sub(_quoted_network_token, text)
    text = _FILE_UNC_PATH.sub(lambda _m: _NETWORK_TOKEN, text)
    text = _UNC_BACKSLASH_PATH.sub(lambda _m: _NETWORK_TOKEN, text)
    text = _UNC_SLASH_PATH.sub(lambda _m: _NETWORK_TOKEN, text)
    return text


def redact_exception_paths(text: str, exc: BaseException) -> str:
    """Redact network paths in exception text, preferring filename attributes."""
    for attr in ("filename", "filename2"):
        value = getattr(exc, attr, None)
        if isinstance(value, str) and value:
            text = text.replace(value, redact_path(value))
    return redact_network_paths(text)


def redact_user_paths(text: str) -> str:
    """Replace profile and log folders, and UNC network paths, with tokens."""
    token = _profile_token()
    flags = re.IGNORECASE if sys.platform == "win32" else 0
    for prefix in _redaction_prefixes():
        variants = {prefix, prefix.replace("\\", "/"), prefix.replace("/", "\\")}
        for variant in sorted(variants, key=len, reverse=True):
            if not variant:
                continue
            pattern = re.compile(
                re.escape(variant) + r"(?=$|[\\/\"'\s:,;\]\)}])", flags
            )
            text = pattern.sub(token, text)
    return redact_network_paths(text)


def _is_symlink(path: Path) -> bool:
    try:
        return stat.S_ISLNK(path.lstat().st_mode)
    except OSError:
        return False


def _open_log_fd(path: Path, flags: int) -> int:
    """Open the log without following a symlink. ``flags`` should include access bits."""
    if _is_symlink(path):
        raise OSError(errno.ELOOP, "Refusing to follow a symlink at the log path", str(path))
    open_flags = flags
    if hasattr(os, "O_NOFOLLOW"):
        open_flags |= os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        open_flags |= os.O_CLOEXEC
    if hasattr(os, "O_BINARY"):
        open_flags |= os.O_BINARY
    fd = os.open(path, open_flags, _LOG_FILE_MODE)
    try:
        if stat.S_ISLNK(os.lstat(path).st_mode):
            raise OSError(
                errno.ELOOP, "Refusing to follow a symlink at the log path", str(path)
            )
    except Exception:
        os.close(fd)
        raise
    return fd


def _trim(path: Path) -> None:
    """Keep the newest half when the file grows past the cap."""
    fd = _open_log_fd(path, os.O_RDWR)
    try:
        size = os.fstat(fd).st_size
        if size <= MAX_LOG_BYTES:
            return
        keep = MAX_LOG_BYTES // 2
        os.lseek(fd, max(0, size - keep), os.SEEK_SET)
        data = b""
        remaining = size - max(0, size - keep)
        while remaining > 0:
            chunk = os.read(fd, min(1024 * 1024, remaining))
            if not chunk:
                break
            data += chunk
            remaining -= len(chunk)
        cut = data.find(b"\n=== ")
        data = data[cut + 1 :] if cut >= 0 else data
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, data)
        os.ftruncate(fd, len(data))
    finally:
        os.close(fd)


_FILE_NAME_MAX_CHARS = 200
_FILE_NAME_BAD_CHARS = ("\x85", "\u2028", "\u2029")


def _safe_file_name(file_name: str | None) -> str:
    """File name only, safe for one log line: no folder, no control or line-break
    characters (they become '?'), capped at 200 characters."""
    raw = Path(file_name).name if file_name else "?"
    cleaned = "".join(
        "?" if ord(ch) < 32 or ch in _FILE_NAME_BAD_CHARS else ch for ch in raw
    )
    return cleaned[:_FILE_NAME_MAX_CHARS] or "?"


def log_failure(
    step: str,
    exc: BaseException,
    *,
    file_name: str | None = None,
    file_bytes: int | None = None,
    preset: str | None = None,
    version: str | None = None,
) -> Path | None:
    """Append one failure to the log. Never raises. Returns the log path, or None.

    The exception is marked so the same failure is not written twice, and carries the
    log path so the message shown to the user can point at it."""
    if getattr(exc, "_dpo_log_path", None) is not None:
        return exc._dpo_log_path  # type: ignore[attr-defined]
    try:
        exc.dpo_step = step  # type: ignore[attr-defined]
    except Exception:
        pass
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S %z")
        joined = "\n".join(
                [
                    f"=== {stamp}",
                    f"step: {step}",
                    f"file: {_safe_file_name(file_name)} ({file_bytes if file_bytes is not None else '?'} bytes)",
                    f"preset: {preset or '?'}",
                    f"app version: {version or '?'}",
                    f"frozen: {bool(getattr(sys, 'frozen', False))}",
                    f"python: {platform.python_version()} on {platform.platform()}",
                    "error:",
                    "".join(
                        traceback.format_exception(type(exc), exc, exc.__traceback__)
                    ),
                    "",
                ]
        )
        body = redact_user_paths(redact_exception_paths(joined, exc))
        _append_log_text(body, path)
    except Exception:
        return None
    try:
        exc._dpo_log_path = path  # type: ignore[attr-defined]
    except Exception:
        pass
    return path


def _append_log_text(body: str, path: Path) -> None:
    """Append already-redacted text to the log and trim it to the size cap."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = _open_log_fd(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    try:
        with os.fdopen(fd, "a", encoding="utf-8", errors="replace") as fh:
            fd = -1
            fh.write(body)
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        _trim(path)
    except Exception:
        pass


_COUNT_MAX = 999_999_999


def _count_token(value) -> str:
    """A bounded count for the summary line, or '?' when it cannot be read as one.

    A bad count must not drop the whole success line, so this never raises.
    Counts outside 0 to _COUNT_MAX (negative, huge, NaN, inf, unreadable) are
    written as '?' so one bad value cannot produce an unbounded log line.
    """
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        return "?"
    if count < 0 or count > _COUNT_MAX:
        return "?"
    return str(count)


def _elapsed_token(elapsed_s) -> str:
    """Elapsed seconds for the summary line, or '?' when not a bounded finite value."""
    if elapsed_s is None:
        return "?"
    try:
        elapsed = float(elapsed_s)
    except (TypeError, ValueError, OverflowError):
        return "?"
    if not math.isfinite(elapsed) or abs(elapsed) > _COUNT_MAX:
        return "?"
    return f"{elapsed:.1f}"


_FALLBACK_REASONS_LOG_MAX = 20
_FALLBACK_REASON_MAX_CHARS = 200


def _fallback_reasons_line(fallback_reasons) -> str:
    """One capped log line with per-page reasons, or '' when there are none.

    Entries are (page, reason) pairs. Bad entries are skipped, reasons are
    flattened to one line and capped, and at most _FALLBACK_REASONS_LOG_MAX
    pages are listed, with any remainder counted.
    """
    if not fallback_reasons:
        return ""
    pairs: list[tuple[int, str]] = []
    seen: set[int] = set()
    try:
        entries = list(fallback_reasons)
    except Exception:
        return ""
    for entry in entries:
        try:
            page, reason = entry  # type: ignore[misc]
        except (TypeError, ValueError):
            continue
        if isinstance(page, bool):
            continue
        try:
            number = int(page)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            continue
        if number <= 0 or number > _COUNT_MAX or number in seen:
            continue
        seen.add(number)
        # Drop Unicode format (Cf, such as bidi controls) and control
        # (Cc, such as C1 controls) characters so a reason cannot
        # visually reorder or break up the log line.
        flat = "".join(
            ""
            if unicodedata.category(ch) in ("Cf", "Cc")
            else ("?" if ord(ch) < 32 or ord(ch) == 127 else ch)
            for ch in str(reason or "")
        )
        flat = " ".join(flat.split())[:_FALLBACK_REASON_MAX_CHARS]
        pairs.append((number, flat or "page looks different"))
    if not pairs:
        return ""
    pairs.sort(key=lambda item: item[0])
    shown = pairs[:_FALLBACK_REASONS_LOG_MAX]
    text = "; ".join(f"page {page}: {reason}" for page, reason in shown)
    hidden = len(pairs) - len(shown)
    if hidden > 0:
        text += f"; and {hidden} more"
    return f"fallback_reasons: {text}\n"


def log_success(
    *,
    preset: str | None = None,
    checks_on: bool = False,
    pages_checked: int = 0,
    pages_total: int = 0,
    pages_ink_partly_checked: int = 0,
    pages_ink_check_failed: int = 0,
    bytes_in: int | None = None,
    bytes_out: int | None = None,
    elapsed_s: float | None = None,
    file_name: str | None = None,
    version: str | None = None,
    fallback_reasons=None,
) -> Path | None:
    """Append one summary line for a successful run. Never raises.

    Only the file name is recorded, never its folder, so the line carries no
    user paths. The same size cap and redaction as failure entries apply.
    When ``fallback_reasons`` holds (page, reason) pairs, a second capped
    line lists them; reasons are plain fixed phrases from the caller.
    """
    try:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S %z")
        name = _safe_file_name(file_name)
        elapsed = _elapsed_token(elapsed_s)
        line = (
            f"=== {stamp} success"
            f" version={version or '?'}"
            f" preset={preset or '?'}"
            f" checks={'on' if checks_on else 'off'}"
            f" pages_checked={_count_token(pages_checked)}/{_count_token(pages_total)}"
            f" ink_partly_checked_pages={_count_token(pages_ink_partly_checked)}"
            f" ink_check_failed_pages={_count_token(pages_ink_check_failed)}"
            f" size_in={bytes_in if bytes_in is not None else '?'}"
            f" size_out={bytes_out if bytes_out is not None else '?'}"
            f" elapsed_s={elapsed}"
            f" file={name}\n"
        )
        line += _fallback_reasons_line(fallback_reasons)
        _append_log_text(redact_user_paths(line), log_path())
        return log_path()
    except Exception:
        return None
