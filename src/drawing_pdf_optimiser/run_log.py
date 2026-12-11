"""A small local log of runs that failed, so a failure can be traced.

The log stays on this computer. Nothing is sent anywhere.
"""
from __future__ import annotations

import errno
import os
import platform
import re
import stat
import sys
import time
import traceback
from bisect import bisect_left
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
    r"(?<!\\)(?<![\w:])\\{2,}(?:\?\\(?i:UNC)\\|)"
    + _UNC_HOST
    + r"(?:\\[^\r\n\"'`\};]*)?"
)
_UNC_SLASH_PATH = re.compile(
    r"(?<![\w:/])//" + _UNC_HOST + r"/[^\r\n\"'`\};]*"
)
_FILE_UNC_PATH = re.compile(
    r"(?<![\w])file:(?://|////)" + _UNC_HOST + r"(?=$|[/\s\"'`,)\};])"
    r"(?:/[^\r\n\"'`\};]*)?",
    re.IGNORECASE,
)
_NETWORK_TOKEN = r"\\<network-folder>"
_PATH_TAIL_SEPARATORS = (" because", ": ", ". ")
_PATH_EXTENSION_END = re.compile(r"\.[A-Za-z0-9]{1,10}(?=[\s,;)\]}]|$)")
_REASON_PHRASES = (
    "access is denied",
    "permission denied",
    "locked",
    "the system cannot",
    "winerror",
    "errno",
)


_REASON_MARKERS = (
    " because",
    " locked",
    " access is denied",
    " permission denied",
    " the system cannot",
    " winerror",
    " errno",
)


def _paren_cut_candidates(path: str) -> list[int]:
    """Indices of ' (' that start a reason remark, not a folder or file name part.

    A bracket only ends the path when a known OS reason phrase follows it, or
    when its closing bracket comes soon after with no path separator inside
    and no filename continuation (a backslash, slash, letter or extension)
    after it. Bounded lookahead keeps this linear on bracket-heavy text.
    """
    cuts: list[int] = []
    start = 0
    while True:
        index = path.find(" (", start)
        if index == -1:
            return cuts
        rest = path[index + 2 :]
        if rest[:24].lower().startswith(_REASON_PHRASES):
            cuts.append(index)
        else:
            close = rest.find(")", 0, 128)
            if close != -1:
                inside = rest[:close]
                after_index = index + 2 + close + 1
                after = path[after_index : after_index + 1]
                continues = (
                    after in ("\\", "/")
                    or after.isalnum()
                    or _PATH_EXTENSION_END.match(path, after_index) is not None
                )
                if "\\" not in inside and "/" not in inside and not continues:
                    cuts.append(index)
        start = index + 1


def _trim_path_tail(path: str) -> str:
    """End a matched network path where the following text stops looking like a path.

    Candidate endings come from separators, reason brackets and filename
    extensions. A candidate is rejected when a path separator still follows
    it before the next reason phrase or the end of the line, so folder names
    containing dots, brackets or spaces stay hidden. Slash and marker
    positions are collected in single passes, keeping this linear.
    """
    slashes = [i for i, ch in enumerate(path) if ch in "\\/"]
    lowered = path.lower()
    markers: list[int] = []
    for marker in _REASON_MARKERS:
        start = 0
        while True:
            index = lowered.find(marker, start)
            if index == -1:
                break
            markers.append(index)
            start = index + 1
    markers.sort()

    def continues(cut: int) -> bool:
        marker_at = bisect_left(markers, cut)
        end = markers[marker_at] if marker_at < len(markers) else len(path)
        slash_at = bisect_left(slashes, cut)
        return slash_at < len(slashes) and slashes[slash_at] < end

    candidates: list[int] = []
    for separator in _PATH_TAIL_SEPARATORS:
        start = 0
        while True:
            index = path.find(separator, start)
            if index == -1:
                break
            candidates.append(index)
            start = index + 1
    candidates.extend(_paren_cut_candidates(path))
    candidates.extend(match.end() for match in _PATH_EXTENSION_END.finditer(path))
    cut = min((c for c in candidates if not continues(c)), default=len(path))
    return path[:cut]


def _network_token(match: re.Match[str]) -> str:
    path = match.group(0)
    trimmed = _trim_path_tail(path)
    return _NETWORK_TOKEN + path[len(trimmed) :]


def redact_network_paths(text: str) -> str:
    """Replace UNC and file-URL network paths with a token; local paths stay."""
    text = _FILE_UNC_PATH.sub(_network_token, text)
    text = _UNC_BACKSLASH_PATH.sub(_network_token, text)
    text = _UNC_SLASH_PATH.sub(_network_token, text)
    return text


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
        body = redact_user_paths(
            "\n".join(
                [
                    f"=== {stamp}",
                    f"step: {step}",
                    f"file: {file_name or '?'} ({file_bytes if file_bytes is not None else '?'} bytes)",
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
        )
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
    except Exception:
        return None
    try:
        exc._dpo_log_path = path  # type: ignore[attr-defined]
    except Exception:
        pass
    return path
