"""Where results are saved, and what happens when a file name is already taken.

The save folder may be a local folder, a mapped drive, or a UNC network path.
"""
from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Callable
from enum import Enum
from pathlib import Path

from .run_log import redact_network_paths
from .settings import APP_FOLDER_NAME


def documents_dir() -> Path:
    """The user's real Documents folder, including one moved by OneDrive."""
    if sys.platform == "win32":
        found = _windows_documents_dir()
        if found is not None:
            return found
    home = Path.home()
    return home / "Documents" if (home / "Documents").is_dir() else home


def _windows_documents_dir() -> Path | None:
    """Ask Windows for the Documents folder (follows OneDrive folder backup)."""
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        # FOLDERID_Documents {FDD39AD0-238F-46AF-ADB4-6C85480369C7}
        folder_id = _GUID(
            0xFDD39AD0,
            0x238F,
            0x46AF,
            (ctypes.c_ubyte * 8)(0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69, 0xC7),
        )
        get_path = ctypes.windll.shell32.SHGetKnownFolderPath  # type: ignore[attr-defined]
        get_path.argtypes = [
            ctypes.POINTER(_GUID),
            wintypes.DWORD,
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_wchar_p),
        ]
        get_path.restype = ctypes.HRESULT
        buf = ctypes.c_wchar_p()
        try:
            get_path(ctypes.byref(folder_id), 0, None, ctypes.byref(buf))
            value = buf.value
        finally:
            ctypes.windll.ole32.CoTaskMemFree(buf)  # type: ignore[attr-defined]
        return Path(value) if value else None
    except Exception:
        return None


def default_output_dir() -> Path:
    return documents_dir() / APP_FOLDER_NAME / "Optimised"


def output_file_name(in_path: str) -> str:
    return f"{Path(in_path).stem}-optimised.pdf"


def is_same_file(a: str | os.PathLike, b: str | os.PathLike) -> bool:
    """True if both paths are the same file (case, links and relative paths handled)."""
    try:
        if os.path.exists(a) and os.path.exists(b):
            return os.path.samefile(a, b)
    except OSError:
        pass
    if os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b)):
        return True
    try:
        return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(
            str(Path(b).resolve())
        )
    except (OSError, RuntimeError):
        return False


def _reason_text(exc: OSError) -> str:
    return exc.strerror or str(exc)


def validate_output_dir(out_dir: str | os.PathLike) -> str | None:
    """Check a save folder can be used, creating it if needed.

    Returns a plain error message stating the real reason (with any network
    path redacted), or None when the folder exists (or was created) and can
    be written to. A folder reached through a link is fine when the link
    leads to a folder; a file, or a link to a file, in the folder's place
    is not.
    """
    message = _validate_output_dir(out_dir)
    if message is None:
        return None
    return redact_network_paths(message)


def _validate_output_dir(out_dir: str | os.PathLike) -> str | None:
    folder = Path(out_dir)
    if os.path.lexists(folder) and not folder.is_dir():
        if folder.is_symlink() and not folder.exists():
            return (
                f"The save folder {folder} could not be used because the name "
                "is a link pointing to a file or folder that does not exist. "
                "Remove the link or choose another folder and try again."
            )
        return (
            f"The save folder {folder} could not be used because a file is "
            "already there instead of a folder. Choose another folder and try again."
        )
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return (
            f"Could not create the save folder {folder} ({_reason_text(exc)}). "
            "Choose another folder and try again."
        )
    if not folder.is_dir():
        return (
            f"The save folder {folder} could not be used because a file is "
            "already there instead of a folder. Choose another folder and try again."
        )
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".dpo-write-check-", suffix=".tmp", dir=str(folder), delete=True
        ):
            pass
    except OSError as exc:
        return (
            f"The save folder {folder} could not be written to "
            f"({_reason_text(exc)}). Choose another folder and try again, or "
            "check you have permission to write there."
        )
    return None


def keep_both_path(wanted: Path) -> Path:
    """First free 'name (2).pdf', 'name (3).pdf' and so on next to ``wanted``."""
    n = 2
    while True:
        candidate = wanted.with_name(f"{wanted.stem} ({n}){wanted.suffix}")
        if not os.path.lexists(candidate):
            return candidate
        n += 1


class ClashChoice(Enum):
    OVERWRITE = "overwrite"
    KEEP_BOTH = "keep_both"
    CANCEL = "cancel"


def resolve_output(
    in_path: str,
    out_dir: str | os.PathLike,
    ask: Callable[[Path], ClashChoice],
) -> tuple[Path, bool] | None:
    """Pick the output file for ``in_path`` inside ``out_dir``.

    Returns (path, overwrite) or None if the user cancelled. ``ask`` is only called
    when the name is taken. The original is never offered for overwriting: if the
    wanted name is the original itself, a numbered name is used instead.
    """
    wanted = Path(out_dir) / output_file_name(in_path)
    if not os.path.lexists(wanted):
        return wanted, False
    if is_same_file(wanted, in_path):
        return keep_both_path(wanted), False
    choice = ask(wanted)
    if choice is ClashChoice.CANCEL:
        return None
    if choice is ClashChoice.KEEP_BOTH:
        return keep_both_path(wanted), False
    if choice is ClashChoice.OVERWRITE:
        return wanted, True
    return None
