"""Encrypt-prompt exit behaviour (no dialog interaction)."""
from __future__ import annotations

import queue
import secrets
import threading
import time

import pikepdf
import pytest

import drawing_pdf_optimiser.gui as gui
from drawing_pdf_optimiser.gui import _on_app_exit
from drawing_pdf_optimiser.pipeline import optimise


def test_resolve_pending_encrypt_prompt_skip_puts_skip_literal() -> None:
    q: queue.Queue[gui._EncryptPromptChoice] = queue.Queue(maxsize=1)
    gui._PENDING_ENCRYPT_PROMPT = q
    try:
        gui._resolve_pending_encrypt_prompt(skip=True)
        assert q.get_nowait() == "skip"
        gui._resolve_pending_encrypt_prompt(skip=False)
        assert q.get_nowait() == "continue"
    finally:
        gui._PENDING_ENCRYPT_PROMPT = None


def _permission_locked_pdf(src: str, dest: str) -> None:
    perms = pikepdf.Permissions(modify_other=True, modify_form=True)
    enc = pikepdf.Encryption(
        user="",
        owner=secrets.token_urlsafe(24),
        R=6,
        allow=perms,
        aes=True,
    )
    with pikepdf.open(src) as pdf:
        pdf.save(dest, encryption=enc)


def _wait_like_gui(frame: object, _name: str) -> bool:
    """Same queue/cancel semantics as OptimiserFrame._ask_continue_locked."""
    answer: queue.Queue[gui._EncryptPromptChoice] = queue.Queue(maxsize=1)
    gui._PENDING_ENCRYPT_PROMPT = answer
    cancel = frame._cancel  # type: ignore[attr-defined]
    try:
        while True:
            if cancel.is_set():
                return False
            try:
                choice = answer.get(timeout=0.25)
            except queue.Empty:
                continue
            if cancel.is_set():
                return False
            return choice == "continue"
    finally:
        if gui._PENDING_ENCRYPT_PROMPT is answer:
            gui._PENDING_ENCRYPT_PROMPT = None


def test_exit_while_encrypt_prompt_pending_skips_and_no_output(
    synthetic_vector_pdf, tmp_path
) -> None:
    path = tmp_path / "locked.pdf"
    _permission_locked_pdf(str(synthetic_vector_pdf), str(path))
    out = tmp_path / "locked-optimised.pdf"

    class _Frame:
        _cancel = threading.Event()

    frame = _Frame()
    gui._MAIN_UI = frame  # type: ignore[assignment]
    results: list = []
    err: list[BaseException] = []

    def worker() -> None:
        try:
            results.append(
                optimise(
                    str(path),
                    str(out),
                    preset="good",
                    continue_on_locked=lambda n: _wait_like_gui(frame, n),
                )
            )
        except BaseException as exc:  # pragma: no cover - failure marker
            err.append(exc)

    t = threading.Thread(target=worker, daemon=True)
    t.start()

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if gui._PENDING_ENCRYPT_PROMPT is not None:
            break
        time.sleep(0.02)
    else:
        pytest.fail("encrypt prompt never became pending")

    _on_app_exit()
    t.join(timeout=15.0)
    if err:
        raise err[0]
    assert t.is_alive() is False
    assert len(results) == 1
    assert results[0].success is False
    assert not out.exists()

    gui._MAIN_UI = None
    gui._PENDING_ENCRYPT_PROMPT = None