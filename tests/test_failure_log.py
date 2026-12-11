"""A failed run says which step stopped, and leaves a local log with the traceback."""
from __future__ import annotations

import os
import stat
import sys
import time
from pathlib import Path

import pikepdf
import pytest

from drawing_pdf_optimiser import pipeline, run_log
from drawing_pdf_optimiser.errors import OptimiseCancelled, user_message
from drawing_pdf_optimiser.pdf_access import (
    PdfAccess,
    classify_pdf_access,
    classify_pdf_access_with_error,
)
from drawing_pdf_optimiser.pipeline import optimise


def _log_text() -> str:
    path = run_log.log_path()
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def test_log_dir_is_local_app_data_on_windows(monkeypatch, tmp_path):
    monkeypatch.delenv("DPO_LOG_DIR", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert run_log.log_dir() == tmp_path / "Drawing PDF Optimiser" / "Logs"


def test_unexpected_error_names_the_step_and_is_logged(synthetic_vector_pdf, tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("linework exploded")

    monkeypatch.setattr(pipeline, "run_cadcomp", boom)
    out = tmp_path / "out.pdf"
    with pytest.raises(RuntimeError) as info:
        optimise(str(synthetic_vector_pdf), str(out), preset="good")
    msg = user_message(info.value)
    assert msg.startswith("Could not optimise this file.")
    assert "compressing linework" in msg
    assert "The original was not changed." in msg
    assert str(run_log.log_path()) in msg
    text = _log_text()
    assert "step: compressing linework" in text
    assert "RuntimeError: linework exploded" in text
    assert "Traceback" in text
    assert not out.exists()


def test_same_failure_is_logged_once(synthetic_vector_pdf, tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "run_cadcomp", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError) as info:
        optimise(str(synthetic_vector_pdf), str(tmp_path / "o.pdf"), preset="good")
    run_log.log_failure("starting the run", info.value)
    assert _log_text().count("ZeroDivisionError") == 1


@pytest.fixture
def locked_pdf_path(synthetic_vector_pdf, tmp_path) -> Path:
    path = tmp_path / "locked.pdf"
    with pikepdf.open(synthetic_vector_pdf) as pdf:
        pdf.save(
            path,
            encryption=pikepdf.Encryption(
                user="",
                owner="owner-pw",
                R=6,
                allow=pikepdf.Permissions(extract=False, modify_other=False),
            ),
        )
    return path


def test_temp_folder_is_cleaned_when_encryption_setup_fails(
    locked_pdf_path, tmp_path, monkeypatch
):
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(
        pipeline,
        "encryption_for_output",
        lambda src: (_ for _ in ()).throw(
            RuntimeError("failed to read the encryption settings")
        ),
    )
    with pytest.raises(RuntimeError) as info:
        optimise(
            str(locked_pdf_path),
            str(tmp_path / "o.pdf"),
            preset="good",
            continue_on_locked=lambda name: True,
        )
    msg = user_message(info.value)
    assert "reading the encryption settings" in msg
    assert "password-protected" not in msg
    assert str(run_log.log_path()) in msg
    assert [p for p in tmp_path.iterdir() if p.name.startswith("dpo_")] == []


def test_unopenable_file_gets_its_own_message_and_a_log(tmp_path):
    bad = tmp_path / "broken.pdf"
    bad.write_bytes(b"%PDF-1.4\nthis is not a pdf at all")
    access, err = classify_pdf_access_with_error(bad)
    assert access == PdfAccess.CANNOT_OPEN and err is not None
    assert classify_pdf_access(bad) == PdfAccess.CANNOT_OPEN
    r = optimise(str(bad), str(tmp_path / "o.pdf"), preset="good")
    assert not r.success and r.kept_original
    assert r.message.startswith("Could not open this file.")
    assert "The original was not changed." in r.message
    assert str(run_log.log_path()) in r.message
    assert "step: opening the file" in _log_text()


@pytest.mark.skipif(sys.platform == "win32", reason="backslash log dir is POSIX-only")
def test_cannot_open_message_redacts_network_log_path(monkeypatch, tmp_path):
    bs = chr(92)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DPO_LOG_DIR", bs * 2 + "srv" + bs + "share" + bs + "logs")
    text = pipeline._cannot_open_message("in.pdf", 123, "good", OSError("cannot open"))
    assert "Could not open this file" in text
    assert "srv" not in text
    assert "<network-folder>" in text


def test_cancel_is_not_logged_as_a_failure(synthetic_vector_pdf, tmp_path):
    r = optimise(
        str(synthetic_vector_pdf),
        str(tmp_path / "o.pdf"),
        preset="good",
        cancel=lambda: True,
    )
    assert r.details.get("cancelled")
    assert _log_text() == ""


def test_log_keeps_to_its_size_cap(monkeypatch):
    monkeypatch.setattr(run_log, "MAX_LOG_BYTES", 4000)
    for i in range(30):
        run_log.log_failure(f"step {i}", ValueError("x" * 200))
    size = run_log.log_path().stat().st_size
    assert size <= 4000 + 2500
    assert "step 29" in _log_text()


def test_log_failure_never_raises(monkeypatch, tmp_path):
    blocker = tmp_path / "file-not-folder"
    blocker.write_text("x")
    monkeypatch.setenv("DPO_LOG_DIR", str(blocker / "sub"))
    assert run_log.log_failure("anything", ValueError("x")) is None

def test_error_mentioning_encryption_keeps_the_step_and_log_path():
    exc = RuntimeError("While trying to update XMP metadata, an error occurred")
    path = run_log.log_failure("preparing the finished file", exc)
    assert path is not None
    msg = user_message(exc)
    assert msg.startswith("Could not optimise this file.")
    assert "preparing the finished file" in msg
    assert "password-protected" not in msg
    assert str(path) in msg


def test_password_wording_without_a_step_still_names_a_protected_file():
    msg = user_message(RuntimeError("this file is encrypted"))
    assert msg == "This PDF is password-protected, so it could not be opened."

def test_log_redacts_the_user_profile_from_the_traceback(monkeypatch, tmp_path):
    fake_home = tmp_path / "Users" / "ryan"
    source = fake_home / "Documents" / "run.py"
    source.parent.mkdir(parents=True)
    source.write_text("raise RuntimeError('failed at the output path')\n", encoding="utf-8")
    monkeypatch.setenv("DPO_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr(Path, "home", lambda *a, **k: fake_home)
    try:
        exec(compile(source.read_text(encoding="utf-8"), str(source), "exec"), {})
    except RuntimeError as exc:
        path = run_log.log_failure("saving the finished file", exc, file_name="plans.pdf")
    assert path is not None
    text = path.read_text(encoding="utf-8")
    token = "%USERPROFILE%" if sys.platform == "win32" else "~"
    assert str(fake_home) not in text
    assert token in text
    assert f'File "{token}' in text
    assert "failed at the output path" in text


def test_log_does_not_follow_a_symlink(monkeypatch, tmp_path):
    target = tmp_path / "secret.txt"
    target.write_text("keep me", encoding="utf-8")
    logdir = tmp_path / "logs"
    logdir.mkdir()
    link = logdir / run_log.LOG_FILE_NAME
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("cannot create a symlink here")
    monkeypatch.setenv("DPO_LOG_DIR", str(logdir))
    exc = RuntimeError("boom")
    assert run_log.log_failure("saving the finished file", exc) is None
    assert target.read_text(encoding="utf-8") == "keep me"
    assert link.is_symlink()
    assert getattr(exc, "dpo_step", None) == "saving the finished file"
    msg = user_message(exc)
    assert "saving the finished file" in msg
    assert "password-protected" not in msg


def test_log_trim_does_not_follow_a_symlink(monkeypatch, tmp_path):
    target = tmp_path / "secret.txt"
    payload = b"X" * 8000
    target.write_bytes(payload)
    logdir = tmp_path / "logs"
    logdir.mkdir()
    link = logdir / run_log.LOG_FILE_NAME
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("cannot create a symlink here")
    monkeypatch.setattr(run_log, "MAX_LOG_BYTES", 100)
    with pytest.raises(OSError):
        run_log._trim(link)
    assert target.read_bytes() == payload


def test_new_log_file_is_only_for_the_current_user(monkeypatch, tmp_path):
    if sys.platform == "win32":
        pytest.skip("POSIX file modes are not used on Windows")
    monkeypatch.setenv("DPO_LOG_DIR", str(tmp_path / "logs"))
    path = run_log.log_failure("starting the run", RuntimeError("x"))
    assert path is not None
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_redact_covers_unc_log_dir_and_parenthesis_boundary(monkeypatch, tmp_path):
    home = tmp_path / "home_secret"
    home.mkdir()
    log_secret = tmp_path / "log_secret_dir"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("DPO_LOG_DIR", str(log_secret))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    bs = chr(92)
    unc = bs * 2 + "fileserver" + bs + "drawings" + bs + "plan.pdf"
    fwd_unc = "//fileserver/share/plan.pdf"
    text = (
        f"home ({home})\nunc {unc}\nfwd {fwd_unc}\n"
        f"logdir {log_secret}/drawing-pdf-optimiser.log\n"
        "see https://example.com/a/b"
    )
    out = run_log.redact_user_paths(text)
    assert str(home) not in out
    assert "fileserver" not in out
    assert str(log_secret) not in out
    assert "example.com" in out


def test_log_failure_redacts_unc_paths_in_the_error(monkeypatch, tmp_path):
    monkeypatch.setenv("DPO_LOG_DIR", str(tmp_path / "logs"))
    bs = chr(92)
    unc = bs * 2 + "secretserver" + bs + "share" + bs + "plan.pdf"
    exc = RuntimeError(f"failed at {unc}")
    path = run_log.log_failure("saving the finished file", exc)
    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "secretserver" not in text
    assert "failed at" in text


def test_redact_unc_path_with_spaces_redacts_to_delimiter(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    bs = chr(92)
    unc = bs * 2 + "srv" + bs + "share" + bs + "My Project" + bs + "plan set.pdf"
    for text in (f"failed for {unc}", f"path '{unc}' locked", f'path "{unc}" locked'):
        out = run_log.redact_user_paths(text)
        assert "srv" not in out
        assert "My Project" not in out
        assert "plan set" not in out
    out = run_log.redact_user_paths(f"path '{unc}' locked")
    assert "locked" in out
    fwd_unc = "//srv/share/My Project/plan set.pdf"
    out = run_log.redact_user_paths(f"failed for {fwd_unc}")
    assert "srv" not in out
    assert "plan set" not in out


def test_redact_keeps_escaped_local_path_unchanged(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    bs = chr(92)
    local = "C:" + bs * 2 + "Temp" + bs * 2 + "x.pdf"
    text = f"saving {local} now"
    out = run_log.redact_user_paths(text)
    assert local in out


def test_redact_unc_path_with_spaces_and_brackets_leaves_no_tail(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    bs = chr(92)
    for tail in ("Client A", "Client [A]"):
        unc = bs * 2 + "server" + bs + "share" + bs + tail + bs + "plan.pdf"
        out = run_log.redact_user_paths(f"failed for {unc}")
        assert "server" not in out
        assert "share" not in out
        assert "Client" not in out
        assert "plan.pdf" not in out


def test_redact_file_url_and_ipv6_unc_paths(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    bs = chr(92)
    network_cases = [
        "file://server/share/My Project/plan set.pdf",
        "file:////server/share/plan.pdf",
        bs * 2 + "[fe80::1]" + bs + "share" + bs + "plan set.pdf",
        "file://[fe80::1]/share/plan.pdf",
        bs * 2 + "fe80--1.ipv6-literal.net" + bs + "share" + bs + "plan.pdf",
        "file://fe80--1.ipv6-literal.net/share/plan.pdf",
        "//[fe80::1]/share/plan.pdf",
    ]
    for text in network_cases:
        out = run_log.redact_user_paths(text)
        assert "<network-folder>" in out, text
        assert "plan" not in out, text
        assert "fe80" not in out, text
    for local in ("file:///C:/Temp/x.pdf", "file:///home/user/x.pdf"):
        assert run_log.redact_user_paths(local) == local


def test_redact_long_backslash_run_is_fast(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    bs = chr(92)
    unchanged_cases = (
        bs * 200_000,
        "/" * 200_000,
        "file://[" * 200_000,
        "//[" * 200_000,
        (bs * 2 + "[") * 200_000,
    )
    for text in unchanged_cases:
        start = time.perf_counter()
        out = run_log.redact_user_paths(text)
        assert time.perf_counter() - start < 1.0
        assert out == text
    dotted = bs * 2 + "srv" + bs + "share" + bs + ("dir." * 50_000) + "x.pdf because disk full"
    start = time.perf_counter()
    out = run_log.redact_user_paths(dotted)
    assert time.perf_counter() - start < 1.0
    assert "srv" not in out
    assert "because" not in out
    paren_heavy = bs * 2 + "srv" + bs + "share" + bs + (" (" * 100_000)
    start = time.perf_counter()
    out = run_log.redact_user_paths(paren_heavy)
    assert time.perf_counter() - start < 1.0
    assert "srv" not in out
    dots_heavy = bs * 2 + "srv" + bs + "share" + bs + ("a.b " * 50_000) + "plan"
    start = time.perf_counter()
    out = run_log.redact_user_paths(dots_heavy)
    assert time.perf_counter() - start < 1.0
    assert "srv" not in out
    mixture = (" ( " + bs + " file://a/") * 80_000
    assert len(mixture) >= 1_000_000
    start = time.perf_counter()
    out = run_log.redact_user_paths(mixture)
    assert time.perf_counter() - start < 1.0
    assert "file://a/" not in out
    share_paren = (bs * 2 + "srv" + bs + "share" + bs + " (") * 80_000
    assert len(share_paren) >= 1_000_000
    start = time.perf_counter()
    out = run_log.redact_user_paths(share_paren)
    assert time.perf_counter() - start < 1.0
    assert "srv" not in out
    quoted_repeat = ("'" + bs * 2 + "srv" + bs + "a' ") * 100_000
    assert len(quoted_repeat) >= 1_000_000
    start = time.perf_counter()
    out = run_log.redact_user_paths(quoted_repeat)
    assert time.perf_counter() - start < 1.0
    assert "srv" not in out


def test_redact_unquoted_unc_path_redacts_to_line_end(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    bs = chr(92)
    token = bs * 2 + "<network-folder>"
    unc = bs * 2 + "srv" + bs + "share" + bs + "My Dir" + bs + "x.pdf"
    cases = [
        f"failed: {unc} because disk full",
        f"failed: {unc} locked by another program",
        f"failed: {unc}: access denied",
        f"failed: {unc} (locked)",
        "failed: //srv/share/My Dir/x.pdf because disk full",
        "failed: file://srv/share/My Dir/x.pdf because disk full",
    ]
    for text in cases:
        out = run_log.redact_user_paths(text)
        assert out == f"failed: {token}", text
        assert "srv" not in out
        assert "My Dir" not in out
        assert "x.pdf" not in out


def test_redact_windows_long_path_unc(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    bs = chr(92)
    unc = bs * 2 + "?" + bs + "UNC" + bs + "srv" + bs + "share" + bs + "My Dir" + bs + "plan set.pdf"
    out = run_log.redact_user_paths(f"failed: {unc} because disk full")
    assert "srv" not in out
    assert "plan set" not in out
    assert "because" not in out
    out_plain = run_log.redact_user_paths(f"failed: {unc}")
    assert "srv" not in out_plain
    assert "plan set" not in out_plain


def test_redact_unc_filename_with_parenthesis(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    bs = chr(92)
    token = bs * 2 + "<network-folder>"
    unc = bs * 2 + "srv" + bs + "share" + bs + "file(1).pdf"
    out = run_log.redact_user_paths(f"failed: {unc}")
    assert "srv" not in out
    assert "file(1)" not in out
    assert ".pdf" not in out
    out_reason = run_log.redact_user_paths(f"failed: {unc} because disk full")
    assert out_reason == f"failed: {token}"
    out_parens = run_log.redact_user_paths(f"failed: ({bs * 2}srv{bs}share{bs}x.pdf)")
    assert out_parens == f"failed: ({token}"


def test_redact_unc_path_with_parenthesised_names(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    bs = chr(92)
    token = bs * 2 + "<network-folder>"
    first = bs * 2 + "srv" + bs + "share" + bs + "plan (1).pdf"
    out = run_log.redact_user_paths(f"saved {first} ok")
    assert out == f"saved {token}"
    second = bs * 2 + "srv" + bs + "share" + bs + "Job (Rev B)" + bs + "plan set.pdf"
    out = run_log.redact_user_paths(f"failed: {second} because disk full")
    assert out == f"failed: {token}"
    third = bs * 2 + "srv" + bs + "share" + bs + "out"
    out = run_log.redact_user_paths(
        f"The save folder {third} could not be written to "
        "(Access is denied). Choose another folder and try again."
    )
    assert out == f"The save folder {token}"
    dotted_folder = bs * 2 + "srv" + bs + "share" + bs + "v1.2 drawings" + bs + "plan"
    out = run_log.redact_user_paths(f"saved {dotted_folder}")
    assert out == f"saved {token}"
    dotted_file = dotted_folder + ".pdf"
    out = run_log.redact_user_paths(f"saved {dotted_file} because disk full")
    assert out == f"saved {token}"
    client_folder = bs * 2 + "srv" + bs + "share" + bs + "Client (A)" + bs + "plan.pdf"
    out = run_log.redact_user_paths(f"saved {client_folder}")
    assert out == f"saved {token}"
    out = run_log.redact_user_paths(f"saved {client_folder} because disk full")
    assert out == f"saved {token}"


def test_redact_path_values(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    bs = chr(92)
    token = bs * 2 + "<network-folder>"
    network_values = [
        bs * 2 + "srv" + bs + "share" + bs + "Client (A)",
        bs * 2 + "srv" + bs + "share" + bs + "Client A; B" + bs + "plan.pdf",
        bs * 2 + "srv" + bs + "share" + bs + "St. Mary's School" + bs + "plan.pdf",
        "//srv/share/plan.pdf",
        "file://srv/share/plan.pdf",
        "file:////srv/share/plan.pdf",
        bs * 2 + "?" + bs + "UNC" + bs + "srv" + bs + "share" + bs + "plan.pdf",
        bs * 2 + "[fe80::1]" + bs + "share" + bs + "plan.pdf",
    ]
    for value in network_values:
        assert run_log.redact_path(value) == token, value
    local_values = [
        "C:" + bs + "Users" + bs + "me" + bs + "plan.pdf",
        "/home/me/plan.pdf",
        "plan.pdf",
        "file:///C:/Temp/x.pdf",
        "file:///home/me/x.pdf",
    ]
    for value in local_values:
        assert run_log.redact_path(value) == value, value


def test_redact_quoted_winerror_and_local_strings(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    bs = chr(92)
    token = bs * 2 + "<network-folder>"
    quoted = "'" + bs * 4 + "srv" + bs * 2 + "share" + bs * 2 + "x.pdf" + "'"
    out = run_log.redact_user_paths(f"[WinError 5] Access is denied: {quoted}")
    assert "srv" not in out
    assert "Access is denied" in out
    assert token in out
    out = run_log.redact_user_paths('failed: "file://srv/share/x.pdf" locked')
    assert "srv" not in out
    assert "locked" in out
    local_quoted = '"' + "C:" + bs + "Users" + bs + "me" + bs + "x.pdf" + '"'
    out = run_log.redact_user_paths(f"saved {local_quoted} ok")
    assert local_quoted in out


def test_redact_leaking_folder_names_in_free_text(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    bs = chr(92)
    base = bs * 2 + "srv" + bs + "share" + bs
    cases = [
        (base + "St. Mary's School" + bs + "plan.pdf", ("Mary", "School")),
        (base + "Mt. Eden House (Rev.B) could not be written to (Permission denied)", ("Eden", "Permission denied")),
        (base + "Elev. 1 of 2.dwg.pdf because disk full", ("Elev", "dwg")),
        (base + "Plan (copy) ok", ("copy",)),
        (base + "Plan (final)", ("final",)),
        (base + "Client A; B" + bs + "plan.pdf", ("Client", "plan.pdf")),
        (
            bs * 2 + "nas" + bs + "jobs" + bs + "2024-031 Smith & Co (Stage 2)" + bs + "Rev C.1" + bs + "A-101 Plan (issued).pdf",
            ("Smith", "issued", "Rev C.1"),
        ),
    ]
    for text, fragments in cases:
        out = run_log.redact_user_paths(f"failed: {text}")
        assert "srv" not in out and "nas" not in out, text
        for fragment in fragments:
            assert fragment not in out, (text, fragment)


def test_redact_quoted_network_path_with_apostrophe(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    bs = chr(92)
    name = bs * 2 + "nas" + bs + "jobs" + bs + "St. Mary's School" + bs + "A-101 (issued).pdf"
    doubled = name.replace(bs, bs * 2)
    single_quoted = f"[WinError 5] Access is denied: '{doubled}'"
    out = run_log.redact_user_paths(single_quoted)
    assert "Mary" not in out
    assert "School" not in out
    assert "issued" not in out
    assert "Access is denied" in out
    exc = PermissionError(5, "Access is denied", name)
    assert exc.filename == name
    out = run_log.redact_exception_paths(single_quoted, exc)
    assert "Mary" not in out
    assert "issued" not in out
    assert "Access is denied" in out
    out = run_log.redact_exception_paths(f"failed: {name} because disk full", exc)
    assert "Mary" not in out
    assert "because disk full" in out
    double_quoted = 'saved "' + doubled + '" ok'
    out = run_log.redact_user_paths(double_quoted)
    assert "Mary" not in out
    assert "issued" not in out
    assert "ok" in out


def test_log_failure_still_reports_path_when_trimming_fails(monkeypatch, tmp_path):
    monkeypatch.setenv("DPO_LOG_DIR", str(tmp_path / "logs"))

    def boom(_path):
        raise OSError("trim unavailable")

    monkeypatch.setattr(run_log, "_trim", boom)
    exc = RuntimeError("trim boom")
    path = run_log.log_failure("saving the finished file", exc)
    assert path is not None
    assert "trim boom" in path.read_text(encoding="utf-8")
