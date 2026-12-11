"""Output folder, name clashes, and never touching the original."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from drawing_pdf_optimiser import optimise
from drawing_pdf_optimiser.errors import PROTECTED_ORIGINAL_MESSAGE, user_message
from drawing_pdf_optimiser.io_util import (
    ProtectedOriginalError,
    atomic_replace_file,
    cleanup_stale_temp_files,
    file_identity,
)
from drawing_pdf_optimiser.settings import Settings, load_settings, save_settings
from drawing_pdf_optimiser.outputs import (
    ClashChoice,
    default_output_dir,
    documents_dir,
    keep_both_path,
    output_file_name,
    resolve_output,
)


def _never_asked(_existing: Path) -> ClashChoice:
    raise AssertionError("should not ask when the name is free")


def test_default_output_dir_is_under_documents():
    d = default_output_dir()
    assert d.parts[-2:] == ("Drawing PDF Optimiser", "Optimised")
    assert d.parent.parent == documents_dir()


def test_documents_dir_uses_home_documents(monkeypatch, tmp_path):
    from drawing_pdf_optimiser import outputs

    (tmp_path / "Documents").mkdir()
    monkeypatch.setattr(outputs, "_windows_documents_dir", lambda: None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert documents_dir() == tmp_path / "Documents"


def test_documents_dir_falls_back_to_home(monkeypatch, tmp_path):
    from drawing_pdf_optimiser import outputs

    monkeypatch.setattr(outputs, "_windows_documents_dir", lambda: None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert documents_dir() == tmp_path


def test_windows_lookup_failure_falls_back(monkeypatch, tmp_path):
    from drawing_pdf_optimiser import outputs

    monkeypatch.setattr(outputs.sys, "platform", "win32")
    monkeypatch.setattr(outputs, "_windows_documents_dir", lambda: None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert documents_dir() == tmp_path


def test_windows_lookup_result_is_used(monkeypatch, tmp_path):
    from drawing_pdf_optimiser import outputs

    onedrive = tmp_path / "OneDrive" / "Documents"
    monkeypatch.setattr(outputs.sys, "platform", "win32")
    monkeypatch.setattr(outputs, "_windows_documents_dir", lambda: onedrive)
    assert documents_dir() == onedrive
    assert default_output_dir() == onedrive / "Drawing PDF Optimiser" / "Optimised"


def test_output_file_name():
    assert output_file_name("/a/b/Plans.pdf") == "Plans-optimised.pdf"


def test_free_name_is_used_without_asking(tmp_path):
    src = tmp_path / "Plans.pdf"
    src.write_bytes(b"x")
    out = tmp_path / "out"
    assert resolve_output(str(src), out, _never_asked) == (
        out / "Plans-optimised.pdf",
        False,
    )


def test_keep_both_numbers_the_name(tmp_path):
    src = tmp_path / "Plans.pdf"
    src.write_bytes(b"x")
    out = tmp_path
    (out / "Plans-optimised.pdf").write_bytes(b"old")
    got = resolve_output(str(src), out, lambda _p: ClashChoice.KEEP_BOTH)
    assert got == (out / "Plans-optimised (2).pdf", False)
    (out / "Plans-optimised (2).pdf").write_bytes(b"old2")
    got = resolve_output(str(src), out, lambda _p: ClashChoice.KEEP_BOTH)
    assert got == (out / "Plans-optimised (3).pdf", False)


def test_overwrite_choice(tmp_path):
    src = tmp_path / "Plans.pdf"
    src.write_bytes(b"x")
    out = tmp_path / "out"
    out.mkdir()
    (out / "Plans-optimised.pdf").write_bytes(b"old")
    asked: list[Path] = []

    def ask(p: Path) -> ClashChoice:
        asked.append(p)
        return ClashChoice.OVERWRITE

    assert resolve_output(str(src), out, ask) == (out / "Plans-optimised.pdf", True)
    assert asked == [out / "Plans-optimised.pdf"]


def test_cancel_choice(tmp_path):
    src = tmp_path / "Plans.pdf"
    src.write_bytes(b"x")
    (tmp_path / "Plans-optimised.pdf").write_bytes(b"old")
    assert resolve_output(str(src), tmp_path, lambda _p: ClashChoice.CANCEL) is None


def test_keep_both_path_skips_taken_numbers(tmp_path):
    wanted = tmp_path / "a.pdf"
    wanted.write_bytes(b"1")
    (tmp_path / "a (2).pdf").write_bytes(b"2")
    assert keep_both_path(wanted) == tmp_path / "a (3).pdf"


def test_original_is_never_offered_for_overwrite(tmp_path, monkeypatch):
    # Make the wanted output name be the original itself.
    import drawing_pdf_optimiser.outputs as outputs

    src = tmp_path / "Plans-optimised.pdf"
    src.write_bytes(b"original")
    monkeypatch.setattr(outputs, "output_file_name", lambda _p: src.name)
    got = resolve_output(
        str(src), tmp_path, lambda _p: pytest.fail("must not ask about the original")
    )
    assert got == (tmp_path / "Plans-optimised (2).pdf", False)
    assert src.read_bytes() == b"original"


def test_same_file_through_a_link_is_detected(tmp_path):
    from drawing_pdf_optimiser.outputs import is_same_file

    a = tmp_path / "a.pdf"
    a.write_bytes(b"x")
    link = tmp_path / "link.pdf"
    try:
        os.link(a, link)
    except OSError:
        pytest.skip("hard links not available")
    assert is_same_file(a, link)
    assert not is_same_file(a, tmp_path / "other.pdf")


def test_atomic_replace_swaps_the_content(tmp_path):
    src = tmp_path / "new.bin"
    src.write_bytes(b"new")
    dst = tmp_path / "out" / "x.pdf"
    dst.parent.mkdir()
    dst.write_bytes(b"old")
    atomic_replace_file(str(src), str(dst))
    assert dst.read_bytes() == b"new"
    assert [p.name for p in dst.parent.iterdir()] == ["x.pdf"]


def test_atomic_replace_refuses_the_protected_original(tmp_path):
    src = tmp_path / "new.bin"
    src.write_bytes(b"new")
    original = tmp_path / "original.pdf"
    original.write_bytes(b"original")
    with pytest.raises(ProtectedOriginalError):
        atomic_replace_file(str(src), str(original), protect=str(original))
    assert original.read_bytes() == b"original"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["new.bin", "original.pdf"]


def test_atomic_replace_rechecks_protect_immediately_before_replace(tmp_path, monkeypatch):
    import drawing_pdf_optimiser.io_util as io_util

    src = tmp_path / "new.bin"
    src.write_bytes(b"new")
    original = tmp_path / "original.pdf"
    original.write_bytes(b"original")
    dst = tmp_path / "out.pdf"
    dst.write_bytes(b"old")
    real = io_util.is_protected_destination
    calls = {"n": 0}

    def after_first_check_move_original_onto_dst(protect, dest, *, protect_id=None):
        calls["n"] += 1
        if calls["n"] == 1:
            assert real(protect, dest, protect_id=protect_id) is False
            os.replace(original, dst)
            return False
        return real(protect, dest, protect_id=protect_id)

    monkeypatch.setattr(
        io_util, "is_protected_destination", after_first_check_move_original_onto_dst
    )
    with pytest.raises(ProtectedOriginalError):
        io_util.atomic_replace_file(str(src), str(dst), protect=str(original))
    assert dst.read_bytes() == b"original"
    assert list(tmp_path.glob(".dpo-*.tmp")) == []
    assert calls["n"] >= 2


def test_replace_uses_the_identity_captured_when_the_input_was_opened(tmp_path):
    src = tmp_path / "new.bin"
    src.write_bytes(b"new")
    original = tmp_path / "original.pdf"
    original.write_bytes(b"original")
    captured = file_identity(str(original))
    assert captured is not None and captured[1] != 0
    dst = tmp_path / "out.pdf"
    dst.write_bytes(b"old")
    os.replace(original, dst)
    original.write_bytes(b"decoy")
    with pytest.raises(ProtectedOriginalError):
        atomic_replace_file(
            str(src), str(dst), protect=str(original), protect_id=captured
        )
    assert dst.read_bytes() == b"original"
    assert list(tmp_path.glob(".dpo-*.tmp")) == []


def test_optimise_passes_the_input_identity_captured_when_it_first_opens_the_file(
    tmp_path, compressible_pdf, monkeypatch
):
    import drawing_pdf_optimiser.pipeline as pipeline_mod
    from drawing_pdf_optimiser.io_util import atomic_replace_file as real_replace

    src = tmp_path / "plans.pdf"
    src.write_bytes(compressible_pdf.read_bytes())
    out = tmp_path / "plans-optimised.pdf"
    out.write_bytes(b"old output")
    opened = []
    seen = {}
    real_identity = pipeline_mod.file_identity

    def tracking_identity(path):
        ident = real_identity(path)
        opened.append(ident)
        return ident

    def tracking_replace(src_path, dst, *, protect=None, protect_id=None):
        seen["protect_id"] = protect_id
        return real_replace(src_path, dst, protect=protect, protect_id=protect_id)

    monkeypatch.setattr(pipeline_mod, "file_identity", tracking_identity)
    monkeypatch.setattr(pipeline_mod, "atomic_replace_file", tracking_replace)
    r = optimise(str(src), str(out), preset="good", overwrite=True, verify=False)
    assert r.success, r.message
    assert opened, "optimise() should snapshot the input when it first opens it"
    assert seen["protect_id"] == opened[0]
    assert seen["protect_id"] is not None

def test_cleanup_stale_temp_files_removes_only_app_temps(tmp_path):
    stale = tmp_path / ".dpo-leftover.tmp"
    stale.write_bytes(b"abandoned")
    keep = tmp_path / "notes.tmp"
    keep.write_bytes(b"keep")
    other = tmp_path / ".dpo-not-ours.txt"
    other.write_bytes(b"keep")
    sub = tmp_path / "sub"
    sub.mkdir()
    nested = sub / ".dpo-nested.tmp"
    nested.write_bytes(b"keep")
    assert cleanup_stale_temp_files(tmp_path) == 1
    assert not stale.exists()
    assert keep.read_bytes() == b"keep"
    assert other.read_bytes() == b"keep"
    assert nested.read_bytes() == b"keep"


def test_atomic_replace_cleans_stale_temps_before_saving(tmp_path):
    src = tmp_path / "new.bin"
    src.write_bytes(b"new")
    dst = tmp_path / "out.pdf"
    dst.write_bytes(b"old")
    stale = tmp_path / ".dpo-old.tmp"
    stale.write_bytes(b"abandoned")
    atomic_replace_file(str(src), str(dst))
    assert dst.read_bytes() == b"new"
    assert list(tmp_path.glob(".dpo-*.tmp")) == []


def test_network_and_unc_folders_are_allowed(tmp_path):
    from drawing_pdf_optimiser.outputs import resolve_output

    def should_not_ask(_path):
        raise AssertionError("should not ask when the name is free")

    out_dir = "//fileserver/drawings/Optimised"
    path, overwrite = resolve_output("plans.pdf", out_dir, should_not_ask)
    assert overwrite is False
    assert path.as_posix().replace("\\", "/").endswith(
        "/fileserver/drawings/Optimised/plans-optimised.pdf"
    )
    unc = r"\\fileserver\drawings\Optimised"
    settings_path = tmp_path / "settings.json"
    save_settings(Settings(output_dir=unc), settings_path)
    assert load_settings(settings_path).output_dir == unc


def test_optimise_protect_refusal_uses_the_clear_message(
    synthetic_vector_pdf, tmp_path, monkeypatch
):
    from drawing_pdf_optimiser import pipeline as pipeline_mod

    def refuse(src, dst, *, protect=None, protect_id=None):
        raise ProtectedOriginalError("Refusing to replace the original file.")

    monkeypatch.setattr(pipeline_mod, "atomic_replace_file", refuse)
    src = tmp_path / "plans.pdf"
    src.write_bytes(synthetic_vector_pdf.read_bytes())
    out = tmp_path / "plans-optimised.pdf"
    out.write_bytes(b"old output")
    r = optimise(str(src), str(out), preset="good", overwrite=True, verify=False)
    assert not r.success
    assert r.message == PROTECTED_ORIGINAL_MESSAGE
    assert "another program" not in r.message
    assert src.read_bytes() == synthetic_vector_pdf.read_bytes()
    assert out.read_bytes() == b"old output"
    assert user_message(ProtectedOriginalError("Refusing to replace the original file.")) == (
        PROTECTED_ORIGINAL_MESSAGE
    )


def test_optimise_refuses_output_equal_to_source(synthetic_vector_pdf, tmp_path):
    src = tmp_path / "plans.pdf"
    src.write_bytes(synthetic_vector_pdf.read_bytes())
    before = src.read_bytes()
    for overwrite in (False, True):
        r = optimise(str(src), str(src), preset="good", overwrite=overwrite)
        assert not r.success
        assert "same name and place" in r.message
        assert src.read_bytes() == before


def test_optimise_refuses_source_through_a_different_spelling(
    synthetic_vector_pdf, tmp_path
):
    src = tmp_path / "plans.pdf"
    src.write_bytes(synthetic_vector_pdf.read_bytes())
    before = src.read_bytes()
    odd = str(tmp_path / "sub" / ".." / "plans.pdf")
    (tmp_path / "sub").mkdir()
    r = optimise(str(src), odd, preset="good", overwrite=True)
    assert not r.success
    assert src.read_bytes() == before


def test_existing_output_is_kept_without_overwrite(synthetic_vector_pdf, tmp_path):
    out = tmp_path / "taken.pdf"
    out.write_bytes(b"precious")
    r = optimise(str(synthetic_vector_pdf), str(out), preset="good")
    assert not r.success
    assert out.read_bytes() == b"precious"


def test_overwrite_replaces_only_the_output(synthetic_vector_pdf, tmp_path, compressible_pdf):
    src = tmp_path / "plans.pdf"
    src.write_bytes(compressible_pdf.read_bytes())
    original = src.read_bytes()
    out = tmp_path / "out" / "plans-optimised.pdf"
    out.parent.mkdir()
    out.write_bytes(b"old output")
    r = optimise(str(src), str(out), preset="good", overwrite=True)
    assert r.success, r.message
    assert out.read_bytes() != b"old output"
    assert out.read_bytes()[:5] == b"%PDF-"
    assert src.read_bytes() == original
    assert [p.name for p in out.parent.iterdir()] == ["plans-optimised.pdf"]


def test_failed_overwrite_leaves_the_old_output(tmp_path):
    import pikepdf

    # A tiny PDF that cannot get smaller, so the run keeps the original and the old output.
    src = tmp_path / "tiny.pdf"
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(100, 100))
    pdf.save(src)
    pdf.close()
    out = tmp_path / "tiny-optimised.pdf"
    out.write_bytes(b"old output")
    r = optimise(str(src), str(out), preset="good", overwrite=True)
    if r.success:
        pytest.skip("this tiny file did get smaller")
    assert out.read_bytes() == b"old output"


def _symlink_to(target, link):
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a symlink here")


def test_validate_output_dir_creates_a_missing_folder(tmp_path):
    from drawing_pdf_optimiser.outputs import validate_output_dir

    wanted = tmp_path / "deep" / "out"
    assert validate_output_dir(wanted) is None
    assert wanted.is_dir()
    assert list(wanted.iterdir()) == []


def test_validate_output_dir_rejects_a_file_in_its_place(tmp_path):
    from drawing_pdf_optimiser.outputs import validate_output_dir

    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    message = validate_output_dir(blocker)
    assert message is not None
    assert "instead of a folder" in message
    assert "Choose another folder" in message
    nested = validate_output_dir(blocker / "sub")
    assert nested is not None
    assert "Choose another folder" in nested


def test_validate_output_dir_follows_a_link_to_a_folder(tmp_path):
    from drawing_pdf_optimiser.outputs import validate_output_dir

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    _symlink_to(real, link)
    assert validate_output_dir(link) is None


def test_validate_output_dir_rejects_a_link_to_a_file(tmp_path):
    from drawing_pdf_optimiser.outputs import validate_output_dir

    real_file = tmp_path / "real.pdf"
    real_file.write_bytes(b"x")
    link = tmp_path / "link"
    _symlink_to(real_file, link)
    message = validate_output_dir(link)
    assert message is not None
    assert "instead of a folder" in message


def test_validate_output_dir_rejects_a_dangling_link_with_its_own_reason(tmp_path):
    from drawing_pdf_optimiser.outputs import validate_output_dir

    link = tmp_path / "link"
    _symlink_to(tmp_path / "missing-folder", link)
    message = validate_output_dir(link)
    assert message is not None
    assert "does not exist" in message
    assert "a file is already there" not in message


@pytest.mark.skipif(sys.platform == "win32", reason="backslash folder names are POSIX-only")
def test_validate_output_dir_message_keeps_reason_with_network_folder(tmp_path, monkeypatch):
    from drawing_pdf_optimiser.outputs import validate_output_dir

    bs = chr(92)
    monkeypatch.chdir(tmp_path)
    blocker = Path(bs * 2 + "srv" + bs + "share" + bs + "out")
    blocker.write_bytes(b"x")
    message = validate_output_dir(blocker)
    assert message is not None
    assert "srv" not in message
    assert "a file is already there instead of a folder" in message
    assert "Choose another folder" in message
    nested = validate_output_dir(blocker / "sub")
    assert nested is not None
    assert "srv" not in nested
    assert "Could not create the save folder" in nested
    assert "Choose another folder" in nested


@pytest.mark.skipif(sys.platform == "win32", reason="backslash folder names are POSIX-only")
def test_validate_output_dir_write_failure_keeps_system_reason(monkeypatch, tmp_path):
    from drawing_pdf_optimiser.outputs import validate_output_dir

    bs = chr(92)
    monkeypatch.chdir(tmp_path)
    folder = Path(bs * 2 + "srv" + bs + "share" + bs + "Mt. Eden House (Rev.B)")
    folder.mkdir(parents=True)

    def denied(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(
        "drawing_pdf_optimiser.outputs.tempfile.NamedTemporaryFile", denied
    )
    message = validate_output_dir(folder)
    assert message is not None
    assert "srv" not in message
    assert "Eden" not in message
    assert "(Permission denied). Choose another folder" in message


def test_keep_both_skips_a_dangling_link(tmp_path):
    src = tmp_path / "Plans.pdf"
    src.write_bytes(b"x")
    wanted = tmp_path / "Plans-optimised.pdf"
    wanted.write_bytes(b"old")
    dangling = tmp_path / "Plans-optimised (2).pdf"
    _symlink_to(tmp_path / "missing-target.pdf", dangling)
    assert keep_both_path(wanted) == tmp_path / "Plans-optimised (3).pdf"


def test_resolve_output_treats_a_dangling_link_as_taken(tmp_path):
    src = tmp_path / "Plans.pdf"
    src.write_bytes(b"x")
    wanted = tmp_path / "Plans-optimised.pdf"
    _symlink_to(tmp_path / "missing-target.pdf", wanted)
    got = resolve_output(str(src), tmp_path, lambda _p: ClashChoice.KEEP_BOTH)
    assert got == (tmp_path / "Plans-optimised (2).pdf", False)


def test_atomic_copy_refuses_a_dangling_link_without_touching_its_target(tmp_path):
    from drawing_pdf_optimiser.io_util import atomic_copy_file

    src = tmp_path / "new.pdf"
    src.write_bytes(b"new")
    target = tmp_path / "missing-target.pdf"
    link = tmp_path / "out.pdf"
    _symlink_to(target, link)
    with pytest.raises(FileExistsError):
        atomic_copy_file(str(src), str(link))
    assert not target.exists()
    assert link.is_symlink()


def test_optimise_rejects_an_output_folder_that_is_a_file(tmp_path, compressible_pdf):
    src = tmp_path / "Plans.pdf"
    src.write_bytes(compressible_pdf.read_bytes())
    before = src.read_bytes()
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    r = optimise(str(src), str(blocker / "Plans-optimised.pdf"), preset="good")
    assert not r.success
    assert "instead of a folder" in r.message
    assert src.read_bytes() == before


def test_optimise_refuses_to_overwrite_the_input_through_a_link(
    tmp_path, compressible_pdf
):
    src = tmp_path / "Plans.pdf"
    src.write_bytes(compressible_pdf.read_bytes())
    before = src.read_bytes()
    link = tmp_path / "Plans-optimised.pdf"
    _symlink_to(src, link)
    r = optimise(str(src), str(link), preset="good", overwrite=True, verify=False)
    assert not r.success
    assert r.message == PROTECTED_ORIGINAL_MESSAGE
    assert src.read_bytes() == before


def test_save_permission_error_states_the_real_reason(
    tmp_path, compressible_pdf, monkeypatch
):
    from drawing_pdf_optimiser import pipeline as pipeline_mod

    def deny(*_a, **_k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(pipeline_mod, "atomic_copy_file", deny)
    src = tmp_path / "Plans.pdf"
    src.write_bytes(compressible_pdf.read_bytes())
    r = optimise(
        str(src), str(tmp_path / "Plans-optimised.pdf"), preset="good", verify=False
    )
    assert not r.success
    assert "Could not save Plans-optimised.pdf" in r.message
    assert "permission" in r.message.lower()
    assert "already exists" not in r.message.lower()


def test_save_folder_creation_error_states_the_real_reason(
    tmp_path, compressible_pdf, monkeypatch
):
    from drawing_pdf_optimiser import pipeline as pipeline_mod

    def folder_blocked(*_a, **_k):
        raise FileExistsError(17, "File exists", "/nope/dir")

    monkeypatch.setattr(pipeline_mod, "atomic_copy_file", folder_blocked)
    src = tmp_path / "Plans.pdf"
    src.write_bytes(compressible_pdf.read_bytes())
    r = optimise(
        str(src), str(tmp_path / "Plans-optimised.pdf"), preset="good", verify=False
    )
    assert not r.success
    assert "save folder could not be used" in r.message
    assert "Choose another folder" in r.message
