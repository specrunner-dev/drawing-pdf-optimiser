"""Detect password and permission-locked PDFs before optimise."""
from __future__ import annotations

import secrets
from enum import Enum
from pathlib import Path

import pikepdf


class PdfAccess(Enum):
    OK = "ok"
    NEEDS_PASSWORD = "needs_password"
    PERMISSION_LOCKED = "permission_locked"
    CANNOT_OPEN = "cannot_open"


def classify_pdf_access_with_error(
    path: str | Path,
) -> tuple[PdfAccess, Exception | None]:
    """Like classify_pdf_access, and also returns the error when the file cannot be opened."""
    try:
        with pikepdf.open(path) as pdf:
            if pdf.is_encrypted:
                return PdfAccess.PERMISSION_LOCKED, None
            return PdfAccess.OK, None
    except pikepdf.PasswordError:
        return PdfAccess.NEEDS_PASSWORD, None
    except Exception as exc:
        return PdfAccess.CANNOT_OPEN, exc


def classify_pdf_access(path: str | Path) -> PdfAccess:
    """Classify how this build may open the file (no passwords supplied)."""
    return classify_pdf_access_with_error(path)[0]


def _source_encrypt_metadata(source: pikepdf.Pdf) -> bool:
    if not source.is_encrypted:
        return True
    try:
        enc = source.trailer.get("/Encrypt", None)
        if enc is None:
            return True
        em = enc.get("/EncryptMetadata", True)
        return em is not False
    except Exception:
        return True


def encryption_for_output(source: pikepdf.Pdf) -> pikepdf.Encryption:
    """Re-apply the source user permissions with AES-256 and a fresh owner password."""
    perms = source.allow if source.is_encrypted else pikepdf.Permissions()
    owner = secrets.token_urlsafe(24)
    return pikepdf.Encryption(
        user="",
        owner=owner,
        R=6,
        allow=perms,
        aes=True,
        metadata=_source_encrypt_metadata(source),
    )


def apply_output_encryption(
    src_path: str, dst_path: str, encryption: pikepdf.Encryption
) -> None:
    with pikepdf.open(src_path) as pdf:
        pdf.save(
            dst_path,
            encryption=encryption,
            object_stream_mode=pikepdf.ObjectStreamMode.generate,
            recompress_flate=False,
            # Every other save here sets this too. Left on, pikepdf imports lxml to update
            # the XMP version of a file that has XMP, and the Windows build does not ship lxml.
            fix_metadata_version=False,
        )