"""Atomic file writes on Windows and Unix."""
from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Iterable

TEMP_PREFIX = ".dpo-"
TEMP_SUFFIX = ".tmp"


class ProtectedOriginalError(PermissionError):
    """The destination is the original file and must not be replaced."""


def file_identity(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def is_protected_destination(
    protect: str,
    dst: str,
    *,
    protect_id: tuple[int, int] | None = None,
) -> bool:
    """True if ``dst`` is the same file as ``protect`` (the original PDF)."""
    if os.path.normcase(os.path.abspath(protect)) == os.path.normcase(
        os.path.abspath(dst)
    ):
        return True
    try:
        from pathlib import Path

        if os.path.normcase(str(Path(protect).resolve())) == os.path.normcase(
            str(Path(dst).resolve())
        ):
            return True
    except (OSError, RuntimeError):
        pass
    if os.path.exists(protect) and os.path.exists(dst):
        try:
            if os.path.samefile(protect, dst):
                return True
        except OSError:
            pass
    # Catch the case where the original was moved onto ``dst`` after the first
    # check: the protect path may be gone, but the inode is still the original.
    if protect_id is not None and protect_id[1] != 0:
        dest_id = file_identity(dst)
        if dest_id is not None and dest_id[1] != 0 and dest_id == protect_id:
            return True
    return False


def cleanup_stale_temp_files(directory: str | os.PathLike) -> int:
    """Remove leftover ``.dpo-*.tmp`` files from a save that was interrupted.

    Only names that match this app's temp prefix and suffix are removed, and
    only in that folder (not in subfolders).
    """
    removed = 0
    try:
        names: Iterable[str] = os.listdir(directory)
    except OSError:
        return 0
    for name in names:
        if not (name.startswith(TEMP_PREFIX) and name.endswith(TEMP_SUFFIX)):
            continue
        path = os.path.join(os.fspath(directory), name)
        try:
            if os.path.isfile(path) or os.path.islink(path):
                os.unlink(path)
                removed += 1
        except OSError:
            pass
    return removed


def atomic_copy_file(src: str, dst: str) -> None:
    """Copy ``src`` to ``dst`` without ever replacing an existing file."""
    directory = os.path.dirname(os.path.abspath(dst)) or "."
    os.makedirs(directory, exist_ok=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    try:
        fd = os.open(dst, flags)
    except FileExistsError as exc:
        raise FileExistsError(
            f"Output already exists and will not be overwritten: {dst}"
        ) from exc
    try:
        with os.fdopen(fd, "wb") as out:
            with open(src, "rb") as inp:
                shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
    except Exception:
        try:
            os.unlink(dst)
        except OSError:
            pass
        raise


def atomic_replace_file(
    src: str,
    dst: str,
    *,
    protect: str | None = None,
    protect_id: tuple[int, int] | None = None,
) -> None:
    """Copy ``src`` over ``dst`` in one step, so ``dst`` is either the old or the new file.

    ``protect`` is a file that must never be replaced (the original PDF). The
    check is repeated immediately before the final replace, so a change to
    ``dst`` after the first check cannot overwrite the original.

    ``protect_id`` is the ``(st_dev, st_ino)`` of the original, captured when
    it was first opened. If omitted, it is read from ``protect`` at the start
    of this call.
    """
    if protect is not None and protect_id is None:
        protect_id = file_identity(protect)
    if protect is not None and is_protected_destination(
        protect, dst, protect_id=protect_id
    ):
        raise ProtectedOriginalError("Refusing to replace the original file.")
    directory = os.path.dirname(os.path.abspath(dst)) or "."
    os.makedirs(directory, exist_ok=True)
    cleanup_stale_temp_files(directory)
    fd, tmp = tempfile.mkstemp(prefix=TEMP_PREFIX, suffix=TEMP_SUFFIX, dir=directory)
    try:
        with os.fdopen(fd, "wb") as out:
            with open(src, "rb") as inp:
                shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        if protect is not None and is_protected_destination(
            protect, dst, protect_id=protect_id
        ):
            raise ProtectedOriginalError("Refusing to replace the original file.")
        os.replace(tmp, dst)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
