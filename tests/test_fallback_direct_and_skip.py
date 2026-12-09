"""Page restore with direct PDF objects and skip wording for locked PDFs."""
from __future__ import annotations

import secrets
import shutil
from pathlib import Path

import numpy as np
import pikepdf
from drawing_pdf_optimiser.errors import SKIPPED_LOCKED_PDF_MESSAGE, format_kept_original_result
from drawing_pdf_optimiser.fallback import restore_original_pages
from drawing_pdf_optimiser.pipeline import optimise
from drawing_pdf_optimiser.visual_verify import render_grey_safe


def _owner_locked_encryption() -> pikepdf.Encryption:
    return pikepdf.Encryption(
        user="",
        owner=secrets.token_urlsafe(24),
        R=6,
        allow=pikepdf.Permissions(
            modify_other=False,
            modify_form=False,
            extract=False,
        ),
        aes=True,
    )


def _pdf_with_direct_page_objects(path: Path, *, encryption: pikepdf.Encryption | None) -> None:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(400, 400))
    body = b"0.5 w 1 0 0 RG 20 20 m 300 300 l S Q\n"
    stream_a = pdf.make_stream(b"q\n")
    stream_b = pdf.make_stream(body)
    page.obj.Contents = pikepdf.Array([stream_a, stream_b])
    tiny = pdf.make_stream(
        b"\xff" * 12,
        Width=2,
        Height=2,
        ColorSpace="/DeviceRGB",
        BitsPerComponent=8,
    )
    page.obj.Resources = pikepdf.Dictionary(
        {
            "/ProcSet": pikepdf.Array([pikepdf.Name.PDF]),
            "/XObject": pikepdf.Dictionary({"/Im0": tiny}),
        }
    )
    if encryption is None:
        pdf.save(path)
    else:
        pdf.save(path, encryption=encryption)
    pdf.close()


def test_restore_direct_objects_owner_locked_pdf(tmp_path: Path) -> None:
    enc = _owner_locked_encryption()
    ref = tmp_path / "ref.pdf"
    _pdf_with_direct_page_objects(ref, encryption=enc)
    edited = tmp_path / "edited.pdf"
    out = tmp_path / "restored.pdf"
    shutil.copy(ref, edited)
    with pikepdf.open(edited, allow_overwriting_input=True) as cand:
        cand.pages[0].obj.Contents = cand.make_stream(
            b"1 w 0 0 0 RG 0 0 m 1 1 l S\n"
        )
    restore_original_pages(str(ref), str(edited), str(out), [1])
    with pikepdf.open(ref), pikepdf.open(out):
        ref_grey = render_grey_safe(str(ref), 0, 120)
        out_grey = render_grey_safe(str(out), 0, 120)
        assert ref_grey is not None and out_grey is not None
        assert ref_grey.shape == out_grey.shape
        assert np.array_equal(ref_grey, out_grey)
        with pikepdf.open(ref, password="") as ref_open, pikepdf.open(out) as out_open:
            assert ref_open.pages[0].Contents is not None
            assert out_open.pages[0].Contents is not None


def test_skip_locked_pdf_message_not_encrypted(synthetic_vector_pdf: Path, tmp_path: Path) -> None:
    locked = tmp_path / "locked.pdf"
    with pikepdf.open(synthetic_vector_pdf) as pdf:
        pdf.save(locked, encryption=_owner_locked_encryption())
    out = tmp_path / "locked-opt.pdf"
    r = optimise(
        str(locked),
        str(out),
        preset="good",
        verify=False,
        continue_on_locked=lambda _name: False,
    )
    assert not r.success
    assert r.message == SKIPPED_LOCKED_PDF_MESSAGE
    assert "encrypted" not in r.message.lower()
    line = format_kept_original_result("locked.pdf", r)
    assert "Skipped." in line
    assert "locked for editing" in line
    assert not out.exists()


def test_open_password_message_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "secret.pdf"
    pdf = pikepdf.new()
    pdf.add_blank_page()
    pdf.save(path, encryption=pikepdf.Encryption(user="secret", owner="owner"))
    pdf.close()
    out = tmp_path / "secret-opt.pdf"
    r = optimise(str(path), str(out), preset="good")
    assert not r.success
    assert "needs a password to open" in r.message
    assert "Skipped" not in r.message

