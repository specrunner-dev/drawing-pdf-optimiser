"""Window behaviour for the usability features (needs a display; skipped without one)."""
from __future__ import annotations

import gc
import json
import os
import os.path as ospath
import sys
import threading
import time
import tkinter as tk
from pathlib import Path

import pytest

import drawing_pdf_optimiser.gui as gui
from drawing_pdf_optimiser.outputs import ClashChoice, default_output_dir
from drawing_pdf_optimiser.pipeline import OptimiseResult
from drawing_pdf_optimiser.settings import Settings, load_settings


def _teardown_tk_root(root: tk.Misc, *holders: object) -> None:
    """Destroy a test window and drop Tcl Variables on this thread.

    If a StringVar (or similar) outlives the window, Python may finalise it
    later on a worker thread, for example the helper-ready reader. That
    raises RuntimeError: main thread is not in main loop, and can make a
    later test treat a short read as 'PDFium worker did not become ready'
    instead of the ready-timeout message.
    """
    seen: set[int] = set()

    def _walk(obj: object) -> None:
        if obj is None or id(obj) in seen:
            return
        seen.add(id(obj))
        if isinstance(obj, tk.Variable):
            try:
                obj._tk = None
            except Exception:
                pass
            return
        if isinstance(obj, tk.Misc):
            try:
                for child in obj.winfo_children():
                    _walk(child)
            except tk.TclError:
                pass
            for value in list(vars(obj).values()):
                if isinstance(value, (tk.Variable, tk.Misc)):
                    _walk(value)

    try:
        _walk(root)
        for holder in holders:
            _walk(holder)
    except tk.TclError:
        pass
    try:
        root.destroy()
    except tk.TclError:
        pass
    gc.collect()


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("DPO_SETTINGS_DIR", str(tmp_path / "settings"))
    try:
        root = gui._make_root()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    frame = gui.OptimiserFrame(root, Settings())
    frame.pack()
    yield frame
    _teardown_tk_root(root, frame)


def _log_text(frame) -> str:
    return frame.log.get("1.0", tk.END)


def _click_prompt_button(frame, label: str) -> None:
    for widget in frame._prompt_buttons_row.winfo_children():
        if widget.cget("text") == label:
            widget.invoke()
            return
    raise AssertionError(f"prompt button {label!r} not found")


def _prompt_key(frame, sequence: str) -> None:
    button = frame._prompt_buttons[frame._prompt_default]
    button.focus_force()
    frame.update_idletasks()
    button.event_generate(sequence)


def _wait_until(frame, pred, timeout=10) -> bool:
    root = frame.winfo_toplevel()
    deadline = time.monotonic() + timeout

    def check() -> None:
        if pred() or time.monotonic() > deadline:
            root.quit()
        else:
            root.after(50, check)

    root.after(50, check)
    root.mainloop()
    return bool(pred())


def _prompt_key_and_wait(frame, sequence: str, pred, timeout=10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        _prompt_key(frame, sequence)
        if _wait_until(frame, pred, timeout=1.0):
            return
    raise AssertionError(f"prompt did not answer to {sequence}")


def _pump_until_prompt(frame, timeout=10) -> None:
    frame.winfo_toplevel().deiconify()
    _pump(frame, lambda: frame._prompt_active, timeout=timeout)
    assert frame._prompt_active


def _pump(frame, until, timeout=180):
    """Run the Tk main loop (the worker thread needs it) until ``until()`` is true."""
    root = frame.winfo_toplevel()
    deadline = time.monotonic() + timeout

    def check() -> None:
        if until() or time.monotonic() > deadline:
            root.quit()
        else:
            root.after(50, check)

    root.after(50, check)
    root.mainloop()
    assert until(), "timed out"


def test_default_output_folder_is_shown(app):
    assert app._out_dir_full == str(default_output_dir())


def test_changed_output_folder_is_remembered(app, tmp_path, monkeypatch):
    chosen = tmp_path / "mine"
    monkeypatch.setattr(gui.filedialog, "askdirectory", lambda **kw: str(chosen))
    app._choose_output_dir()
    assert app._out_dir_full == str(chosen)
    assert load_settings().output_dir == str(chosen)
    # A new window picks it up again.
    again = gui.OptimiserFrame(app.winfo_toplevel())
    assert again._out_dir_full == str(chosen)


def test_cancelling_the_folder_dialog_changes_nothing(app, monkeypatch):
    monkeypatch.setattr(gui.filedialog, "askdirectory", lambda **kw: "")
    app._choose_output_dir()
    assert app.settings.output_dir is None


def test_reset_to_default_folder(app, tmp_path, monkeypatch):
    monkeypatch.setenv("DPO_SETTINGS_DIR", str(tmp_path / "settings"))
    chosen = tmp_path / "mine"
    monkeypatch.setattr(gui.filedialog, "askdirectory", lambda **kw: str(chosen))
    app._choose_output_dir()
    assert app._out_dir_full == str(chosen)
    app._reset_output_dir()
    assert app.settings.output_dir is None
    assert app._out_dir_full == str(default_output_dir())
    assert load_settings().output_dir is None


def test_skip_checks_is_off_by_default_and_warns_when_switched_on(app, monkeypatch):
    assert app.skip_checks_var.get() is False
    app.skip_checks_var.set(True)
    app._on_skip_checks_toggled()
    assert app._prompt_active
    message = app._prompt_var.get()
    assert "look over the optimised PDF" in message
    assert "Checks stay off until you switch them back on." in message
    assert "Switch checks off?" in message
    assert "for this run" not in message
    assert "\u2014" not in message
    _click_prompt_button(app, "Switch checks off")
    assert app.skip_checks_var.get() is True
    assert not app._prompt_active


def test_declining_the_warning_switches_it_back_off(app, monkeypatch):
    app.skip_checks_var.set(True)
    app._on_skip_checks_toggled()
    _click_prompt_button(app, "Cancel")
    assert app.skip_checks_var.get() is False


def test_skip_checks_prompt_escape_behaves_like_cancel(app):
    app.skip_checks_var.set(True)
    app._on_skip_checks_toggled()
    _pump_until_prompt(app)
    _prompt_key_and_wait(app, "<Escape>", lambda: not app._prompt_active)
    assert app.skip_checks_var.get() is False


def test_skip_checks_stays_on_for_the_session_only(app, tmp_path, monkeypatch):
    app.skip_checks_var.set(True)
    app._on_skip_checks_toggled()
    _click_prompt_button(app, "Switch checks off")
    app._finish_busy()
    assert app.skip_checks_var.get() is True
    path = tmp_path / "settings" / "settings.json"
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "skip" not in str(data).lower()


def test_switching_off_needs_no_warning(app, monkeypatch):
    app.skip_checks_var.set(False)
    app._on_skip_checks_toggled()
    assert not app._prompt_active


def test_drop_one_pdf(app, tmp_path):
    pdf = tmp_path / "Plans.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    app.handle_dropped([str(pdf)])
    assert app._queue == [str(pdf)]
    assert "Plans.pdf" in _log_text(app)
    assert app.drop_note_var.get() == ""


def test_open_pdf_accepts_only_one_file_and_replaces(app, tmp_path, monkeypatch):
    first = tmp_path / "first.pdf"
    second = tmp_path / "second.pdf"
    first.write_bytes(b"%PDF-1.4")
    second.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **kw: str(first))
    app._open_files()
    assert app._queue == [str(first)]
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **kw: str(second))
    app._open_files()
    assert app._queue == [str(second)]
    assert "Replaced waiting file with second.pdf" in _log_text(app)


def test_open_pdf_cancelled_leaves_queue_alone(app, tmp_path, monkeypatch):
    pdf = tmp_path / "Plans.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    app._set_chosen_pdf(str(pdf))
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **kw: "")
    app._open_files()
    assert app._queue == [str(pdf)]


def test_add_pdf_paths_rejects_more_than_one(app, tmp_path):
    a = tmp_path / "a.pdf"
    b = tmp_path / "b.pdf"
    a.write_bytes(b"x")
    b.write_bytes(b"x")
    app.add_pdf_paths([str(a), str(b)])
    assert app._queue == []
    assert "one PDF at a time" in _log_text(app)
    app.add_pdf_paths([str(a)])
    assert app._queue == [str(a)]


def test_multi_file_drop_uses_first_pdf_and_note(app, tmp_path):
    a = tmp_path / "a.pdf"
    b = tmp_path / "b.pdf"
    a.write_bytes(b"%PDF-1.4")
    b.write_bytes(b"%PDF-1.4")
    app.handle_dropped([str(a), str(b)])
    assert app._queue == [str(a)]
    assert app.drop_note_var.get() == "One file at a time. Using the first PDF."


def test_drop_rejects_non_pdf(app, tmp_path):
    txt = tmp_path / "c.txt"
    txt.write_bytes(b"x")
    app.handle_dropped([str(txt)])
    assert "not a PDF" in _log_text(app)
    app.handle_dropped([str(tmp_path / "missing.pdf")])
    assert app._queue == []


def test_drop_is_ignored_while_busy(app, tmp_path):
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"x")
    app._busy = True
    app.handle_dropped([str(pdf)])
    assert app._queue == []
    assert "wait" in _log_text(app).lower()


def test_drop_is_wired_up(app):
    pytest.importorskip("tkinterdnd2")
    assert app.enable_drop() is True


def test_tally_and_reset(app, monkeypatch, tmp_path):
    r = OptimiseResult(
        success=True, kept_original=False, in_path="a.pdf", out_path="o.pdf",
        preset="good", bytes_in=10_000_000, bytes_out=4_000_000, percent_saved=60.0,
        seconds=1.0, message="Done.", verify_ok=True,
    )
    app._finish_file_result(r, "File 1 of 1")
    assert app.tally_var.get() == "Measured savings from completed runs: 6.0 MB"
    assert load_settings().total_saved_bytes == 6_000_000
    app._reset_tally()
    assert app._prompt_active
    _click_prompt_button(app, "Cancel")
    assert app.settings.total_saved_bytes == 6_000_000
    app._reset_tally()
    _click_prompt_button(app, "Reset")
    assert app.tally_var.get() == "Measured savings from completed runs: 0.0 MB"
    assert load_settings().total_saved_bytes == 0


def test_failed_run_does_not_change_the_tally(app):
    r = OptimiseResult(
        success=False, kept_original=True, in_path="a.pdf", out_path=None,
        preset="good", bytes_in=10, bytes_out=None, percent_saved=None,
        seconds=1.0, message="x", verify_ok=False,
    )
    app._finish_file_result(r, "File 1 of 1")
    assert app.settings.total_saved_bytes == 0


def test_eta_label_says_estimating_then_a_time(app):
    app._reset_progress()
    app._set_progress(0.0, "x")
    app._set_progress(0.01, "x")
    assert app.progress_eta.cget("text") == "Estimating"
    app._set_progress(1.0, "Done")
    assert app.progress_eta.cget("text") == ""


def _run_one(app, src: Path, out_dir: Path, monkeypatch, *, skip=False, clash=None):
    app.settings.output_dir = str(out_dir)
    app.out_dir_var.set(str(out_dir))
    app.skip_checks_var.set(skip)
    if clash is not None:
        monkeypatch.setattr(app, "_ask_name_clash", lambda p: clash)
    app._queue.append(str(src))
    app._run_queue()
    _pump(app, lambda: not app._busy)


def test_run_saves_to_the_chosen_folder_and_keeps_the_original(
    app, compressible_pdf, tmp_path, monkeypatch
):
    src = tmp_path / "Plans.pdf"
    src.write_bytes(compressible_pdf.read_bytes())
    before = src.read_bytes()
    out_dir = tmp_path / "out" / "new"
    _run_one(app, src, out_dir, monkeypatch, skip=True)
    out = out_dir / "Plans-optimised.pdf"
    assert out.is_file()
    assert src.read_bytes() == before
    text = _log_text(app)
    assert "Checks were skipped" in text
    assert app.settings.total_saved_bytes > 0


def test_checks_reminder_not_shown_when_checks_ran(
    app, compressible_pdf, tmp_path, monkeypatch
):
    src = tmp_path / "Plans.pdf"
    src.write_bytes(compressible_pdf.read_bytes())
    _run_one(app, src, tmp_path / "out", monkeypatch, skip=False)
    assert (tmp_path / "out" / "Plans-optimised.pdf").is_file()
    assert "Checks were skipped" not in _log_text(app)


@pytest.mark.parametrize("choice", ["keep", "overwrite", "cancel"])
def test_name_clash_choices(app, compressible_pdf, tmp_path, monkeypatch, choice):
    src = tmp_path / "Plans.pdf"
    src.write_bytes(compressible_pdf.read_bytes())
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    existing = out_dir / "Plans-optimised.pdf"
    existing.write_bytes(b"old output")
    pick = {
        "keep": ClashChoice.KEEP_BOTH,
        "overwrite": ClashChoice.OVERWRITE,
        "cancel": ClashChoice.CANCEL,
    }[choice]
    _run_one(app, src, out_dir, monkeypatch, skip=True, clash=pick)
    names = sorted(p.name for p in out_dir.iterdir())
    if choice == "keep":
        assert existing.read_bytes() == b"old output"
        assert names == ["Plans-optimised (2).pdf", "Plans-optimised.pdf"]
    elif choice == "overwrite":
        assert names == ["Plans-optimised.pdf"]
        assert existing.read_bytes()[:5] == b"%PDF-"
    else:
        assert names == ["Plans-optimised.pdf"]
        assert existing.read_bytes() == b"old output"
        assert "skipped" in _log_text(app)
    assert src.read_bytes() == compressible_pdf.read_bytes()


def test_unusable_save_folder_gives_a_plain_message(
    app, compressible_pdf, tmp_path, monkeypatch
):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a folder")
    src = tmp_path / "Plans.pdf"
    src.write_bytes(compressible_pdf.read_bytes())
    _run_one(app, src, blocker / "sub", monkeypatch, skip=True)
    assert "Choose another folder" in _log_text(app)


def test_name_clash_prompt_closes_when_cancelled(app):
    result: dict = {"choice": None, "error": None}
    existing = Path("taken-optimised.pdf")

    def worker() -> None:
        try:
            result["choice"] = app._ask_name_clash(existing)
        except Exception as exc:
            result["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    _pump_until_prompt(app)
    app._cancel.set()

    def prompt_gone() -> bool:
        return result["choice"] is not None and not app._prompt_active

    _pump(app, prompt_gone, timeout=10)
    thread.join(timeout=5)
    assert result["error"] is None
    assert result["choice"] is ClashChoice.CANCEL
    assert app._prompt_panel.winfo_manager() == ""
    leftover = [
        w
        for w in app.winfo_toplevel().winfo_children()
        if isinstance(w, tk.Toplevel) and w.winfo_exists()
    ]
    assert leftover == []


@pytest.mark.parametrize(
    "label,expected",
    [
        ("Overwrite", ClashChoice.OVERWRITE),
        ("Keep both", ClashChoice.KEEP_BOTH),
        ("Cancel", ClashChoice.CANCEL),
    ],
)
def test_name_clash_prompt_buttons(app, label, expected):
    result: dict = {"choice": None, "error": None}

    def worker() -> None:
        try:
            result["choice"] = app._ask_name_clash(Path("taken-optimised.pdf"))
        except Exception as exc:
            result["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    _pump_until_prompt(app)
    _click_prompt_button(app, label)
    thread.join(timeout=10)
    assert result["error"] is None
    assert result["choice"] == expected
    assert not app._prompt_active


def test_name_clash_prompt_escape_is_cancel(app):
    result: dict = {"choice": None, "error": None}

    def worker() -> None:
        try:
            result["choice"] = app._ask_name_clash(Path("taken-optimised.pdf"))
        except Exception as exc:
            result["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    _pump_until_prompt(app)
    _prompt_key_and_wait(
        app, "<Escape>", lambda: result["choice"] is not None, timeout=10
    )
    thread.join(timeout=10)
    assert result["error"] is None
    assert result["choice"] is ClashChoice.CANCEL


def test_encrypted_prompt_buttons_and_keys(app):
    class _Outcome:
        pass

    def run_ask(click_label: str | None = None, key_name: str | None = None):
        outcome = _Outcome()
        outcome.value = None
        outcome.error = None

        def worker() -> None:
            try:
                outcome.value = app._ask_continue_locked("secret.pdf")
            except Exception as exc:
                outcome.error = exc

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        _pump_until_prompt(app)
        if click_label is not None:
            _click_prompt_button(app, click_label)
        if key_name is not None:
            _prompt_key_and_wait(
                app, key_name, lambda: outcome.value is not None, timeout=10
            )
        thread.join(timeout=10)
        assert outcome.error is None
        assert not app._prompt_active
        return outcome.value

    assert run_ask("Continue") is True
    assert run_ask("Skip") is False
    assert run_ask(key_name="<Escape>") is False
    assert run_ask(key_name="<Return>") is False


def test_encrypted_prompt_cancel_dismisses_panel(app):
    result: dict = {"value": None}

    def worker() -> None:
        result["value"] = app._ask_continue_locked("secret.pdf")

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    _pump_until_prompt(app)
    app._cancel.set()
    _pump(app, lambda: result["value"] is False and not app._prompt_active, timeout=10)
    thread.join(timeout=5)
    assert result["value"] is False
    assert app._prompt_panel.winfo_manager() == ""


def test_only_one_inline_prompt_at_a_time(app):
    app.settings.total_saved_bytes = 1234
    app._reset_tally()
    assert app._prompt_active
    assert str(app.btn_add_pdf.cget("state")) == "disabled"
    started = app._begin_inline_prompt(
        "Second prompt",
        [("ok", "OK")],
        default="ok",
        escape="ok",
        on_answer=lambda _v: None,
    )
    assert started is False
    _click_prompt_button(app, "Cancel")
    assert app.settings.total_saved_bytes == 1234
    assert str(app.btn_add_pdf.cget("state")) == str(tk.NORMAL)


def test_prompt_panel_buttons_mapped_at_minimum_size(app):
    root = app.winfo_toplevel()
    root.minsize(640, 520)
    root.geometry("640x520")
    app._cancel.clear()
    result: dict = {"value": None}

    def worker() -> None:
        result["value"] = app._ask_continue_locked("secret.pdf")

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    _pump_until_prompt(app)
    root.update_idletasks()
    root.update()
    assert app._prompt_panel.winfo_ismapped()
    assert app._prompt_panel.winfo_height() > 0
    for btn in app._prompt_buttons.values():
        assert btn.winfo_ismapped(), btn.cget("text")
        assert btn.winfo_height() > 0
    _click_prompt_button(app, "Skip")
    thread.join(timeout=10)
    assert result["value"] is False


def test_prompt_enter_activates_focused_button(app):
    app._cancel.clear()
    result: dict = {"value": None}

    def worker() -> None:
        result["value"] = app._ask_continue_locked("secret.pdf")

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    _pump_until_prompt(app)
    root = app.winfo_toplevel()
    continue_btn = app._prompt_buttons["continue"]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        continue_btn.focus_force()
        root.update_idletasks()
        root.update()
        if str(root.focus_get()) == str(continue_btn):
            break
    assert str(root.focus_get()) == str(continue_btn)
    continue_btn.event_generate("<Return>")
    _pump(app, lambda: result["value"] is not None, timeout=10)
    thread.join(timeout=5)
    assert result["value"] is True


def test_run_controls_disabled_while_busy(app):
    app._busy = True
    app._refresh_busy_controls()
    assert str(app.btn_reset_tally.cget("state")) == "disabled"
    assert str(app.skip_checks_box.cget("state")) == "disabled"
    app._reset_tally()
    assert not app._prompt_active
    app._finish_busy()
    assert str(app.btn_reset_tally.cget("state")) == "normal"
    assert str(app.skip_checks_box.cget("state")) == "normal"


def test_prompt_hide_keeps_run_controls_disabled_while_busy(app):
    app._busy = True
    started = app._begin_inline_prompt(
        "Working prompt",
        [("ok", "OK")],
        default="ok",
        escape="ok",
        on_answer=lambda _v: None,
    )
    assert started
    _click_prompt_button(app, "OK")
    assert str(app.btn_reset_tally.cget("state")) == "disabled"
    assert str(app.skip_checks_box.cget("state")) == "disabled"
    app._finish_busy()


def test_worker_prompt_queues_behind_user_prompt(app):
    app._cancel.clear()
    app.winfo_toplevel().deiconify()
    app._reset_tally()
    assert app._prompt_active
    assert app._prompt_var.get().startswith("Reset total")
    result: dict = {"value": None}

    def worker() -> None:
        result["value"] = app._ask_continue_locked("secret.pdf")

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    _wait_until(app, lambda: False, timeout=1)
    assert result["value"] is None
    assert app._prompt_var.get().startswith("Reset total")
    _click_prompt_button(app, "Cancel")
    _pump(
        app,
        lambda: app._prompt_var.get().startswith("This file is encrypted"),
        timeout=10,
    )
    assert app._prompt_active
    _click_prompt_button(app, "Continue")
    thread.join(timeout=10)
    assert result["value"] is True


def test_worker_prompt_waiting_unblocks_on_cancel(app):
    app._cancel.clear()
    app.winfo_toplevel().deiconify()
    app._reset_tally()
    assert app._prompt_active
    result: dict = {"value": None}

    def worker() -> None:
        result["value"] = app._ask_continue_locked("secret.pdf")

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    _wait_until(app, lambda: False, timeout=1)
    assert result["value"] is None
    app._cancel.set()
    thread.join(timeout=10)
    assert result["value"] is False
    assert app._prompt_active
    assert app._prompt_var.get().startswith("Reset total")
    _click_prompt_button(app, "Cancel")
    app._cancel.clear()


def test_startup_cleans_stale_temp_files_in_the_save_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("DPO_SETTINGS_DIR", str(tmp_path / "settings"))
    out = tmp_path / "out"
    out.mkdir()
    stale = out / ".dpo-leftover.tmp"
    stale.write_bytes(b"abandoned")
    keep = out / "keep.pdf"
    keep.write_bytes(b"keep")
    try:
        root = gui._make_root()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    frame = gui.OptimiserFrame(root, Settings(output_dir=str(out)))
    try:
        assert not stale.exists()
        assert keep.read_bytes() == b"keep"
    finally:
        _teardown_tk_root(root, frame)


def test_default_preset_is_balanced_on_fresh_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("DPO_SETTINGS_DIR", str(tmp_path / "settings"))
    try:
        root = gui._make_root()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    frame = gui.OptimiserFrame(root)
    try:
        assert frame.preset_var.get() == "better"
        assert frame.settings.preset == "better"
    finally:
        _teardown_tk_root(root, frame)


def test_preset_display_label_mapping():
    assert gui.PRESET_DISPLAY_ID["Balanced"] == "better"
    assert gui.PRESET_DISPLAY_LABEL["good"] == "High Quality"


def test_select_preset_persists(app, tmp_path):
    app._select_preset("best")
    assert app.preset_var.get() == "best"
    assert load_settings().preset == "best"


def test_auto_optimize_default_off_and_persists(app):
    assert app.auto_opt_var.get() is False
    app.auto_opt_var.set(True)
    app._on_auto_opt_toggled()
    assert load_settings().auto_optimize_on_drop is True


def test_auto_optimize_triggers_on_drop_only(app, tmp_path, monkeypatch):
    pdf = tmp_path / "auto.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    started = []

    def fake_run():
        started.append(True)
        app._busy = False

    monkeypatch.setattr(app, "_run_queue", fake_run)
    app.auto_opt_var.set(True)
    app._on_auto_opt_toggled()
    app.handle_dropped([str(pdf)])
    assert started == [True]
    started.clear()
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **kw: str(pdf))
    app._open_files()
    assert started == []


def test_kept_original_reason_in_row(app, tmp_path):
    from drawing_pdf_optimiser.errors import KEPT_ORIGINAL_STATUS_LABEL

    app._new_run_row(str(tmp_path / "fail.pdf"))
    iid = app.tree.get_children()[0]
    r = OptimiseResult(
        success=False,
        kept_original=True,
        in_path=str(tmp_path / "fail.pdf"),
        out_path=None,
        preset="good",
        bytes_in=1_000_000,
        bytes_out=None,
        percent_saved=None,
        seconds=2.0,
        message="Could not optimise this file.",
        verify_ok=False,
        failure_step="compressing images",
    )
    app._finish_file_result(r, "File 1 of 1", False, iid)
    values = app.tree.item(iid, "values")
    assert values[0] == KEPT_ORIGINAL_STATUS_LABEL
    assert app._row_meta[iid].status_detail


def test_about_dialog_uses_package_version(app, monkeypatch):
    from drawing_pdf_optimiser import __version__

    seen = []
    monkeypatch.setattr(
        gui.messagebox,
        "showinfo",
        lambda title, msg, **kw: seen.append(msg) or True,
    )
    app._show_about()
    assert seen and f"Version {__version__}" in seen[0]


def _set_profile_dir(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    if sys.platform == "win32":
        monkeypatch.setenv("USERPROFILE", str(path))
    else:
        monkeypatch.setenv("HOME", str(path))


def test_prepare_log_for_export_redacts_home(monkeypatch, tmp_path):
    home = tmp_path / "very_secret_home_abc123"
    home.mkdir()
    _set_profile_dir(monkeypatch, home)
    raw = f"Saved to {home}/Documents/Plans.pdf\n"
    out = gui.prepare_log_for_export(raw)
    assert "very_secret_home_abc123" not in out
    if sys.platform == "win32":
        assert "%USERPROFILE%" in out and "Documents/Plans.pdf" in out
    else:
        assert "~/Documents/Plans.pdf" in out


def test_copy_log_redacts_clipboard(app, tmp_path, monkeypatch):
    home = tmp_path / "clip_home_xyz"
    home.mkdir()
    _set_profile_dir(monkeypatch, home)
    app.log.configure(state=tk.NORMAL)
    app.log.delete("1.0", tk.END)
    app.log.insert("1.0", f"Logged {home}/drawings/plan.pdf\n")
    app.log.configure(state=tk.DISABLED)
    clipped: list[str] = []
    win = app.winfo_toplevel()
    monkeypatch.setattr(win, "clipboard_clear", lambda: None)
    monkeypatch.setattr(win, "clipboard_append", lambda text: clipped.append(text))

    content = gui.prepare_log_for_export(app.log.get("1.0", tk.END))
    win.clipboard_append(content)
    assert clipped
    assert "clip_home_xyz" not in clipped[0]
    if sys.platform == "win32":
        assert "%USERPROFILE%" in clipped[0]
    else:
        assert "~/drawings/plan.pdf" in clipped[0]


def test_prepare_log_for_export_caps_to_last_megabyte():
    line = "x" * 200 + "\n"
    raw = line * 8000
    out = gui.prepare_log_for_export(raw)
    assert gui.LOG_TRUNCATED_PREFIX in out
    assert len(out.encode("utf-8")) <= gui.LOG_EXPORT_MAX_BYTES + len(
        gui.LOG_TRUNCATED_PREFIX.encode()
    ) + 50


def test_copy_log_button_copies_redacted_log(app, tmp_path, monkeypatch):
    home = tmp_path / "copy_home_secret"
    home.mkdir()
    log_secret = tmp_path / "log_secret_dir"
    _set_profile_dir(monkeypatch, home)
    monkeypatch.setenv("DPO_LOG_DIR", str(log_secret))
    unc = chr(92) * 2 + "fileserver" + chr(92) + "drawings" + chr(92) + "plan.pdf"
    app.log.configure(state=tk.NORMAL)
    app.log.delete("1.0", tk.END)
    app.log.insert(
        "1.0",
        f"Saved to {home}/drawings/plan.pdf\n"
        f"Network {unc}\n"
        f"Log folder {log_secret}/drawing-pdf-optimiser.log\n",
    )
    app.log.configure(state=tk.DISABLED)
    clipped: list[str] = []
    monkeypatch.setattr(
        tk.Toplevel, "clipboard_clear", lambda self: None
    )
    monkeypatch.setattr(
        tk.Toplevel,
        "clipboard_append",
        lambda self, text, **kw: clipped.append(text),
    )
    app._show_log_dialog()
    root = app.winfo_toplevel()
    dialogs = [
        w for w in root.winfo_children() if isinstance(w, tk.Toplevel)
    ]
    assert dialogs
    try:
        copy_btn = None
        stack = list(dialogs[0].winfo_children())
        while stack:
            widget = stack.pop()
            if isinstance(widget, gui.ttk.Button) and widget.cget("text") == "Copy log":
                copy_btn = widget
                break
            stack.extend(widget.winfo_children())
        assert copy_btn is not None
        copy_btn.invoke()
    finally:
        for dialog in dialogs:
            if dialog.winfo_exists():
                dialog.destroy()
    assert clipped
    copied = clipped[0]
    assert "copy_home_secret" not in copied
    assert "fileserver" not in copied
    assert "log_secret_dir" not in copied
    assert "plan.pdf" in copied


def test_log_widget_is_capped(app, monkeypatch):
    monkeypatch.setattr(gui, "LOG_WIDGET_MAX_CHARS", 300)
    for i in range(30):
        app._log_line(f"line {i} " + "x" * 20)
    content = app.log.get("1.0", tk.END)
    assert "line 29" in content
    assert "line 0 " not in content
    assert len(content) <= 300 + 40


def test_choosing_a_file_as_save_folder_is_rejected(app, tmp_path, monkeypatch):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(gui.filedialog, "askdirectory", lambda **kw: str(blocker))
    shown: list[str] = []
    monkeypatch.setattr(
        gui.messagebox, "showerror", lambda title, msg, **kw: shown.append(msg)
    )
    app._choose_output_dir()
    assert app.settings.output_dir is None
    assert shown and "instead of a folder" in shown[0]


def test_drop_stops_at_first_valid_pdf_without_statting_later(app, tmp_path, monkeypatch):
    first = tmp_path / "first.pdf"
    second = tmp_path / "second.pdf"
    first.write_bytes(b"%PDF-1.4")
    second.write_bytes(b"%PDF-1.4")
    stat_calls: list[str] = []
    real_isfile = ospath.isfile

    def isfile(path) -> bool:
        stat_calls.append(str(path))
        return real_isfile(path)

    monkeypatch.setattr(gui.os.path, "isfile", isfile)
    app.handle_dropped([str(first), str(second)])
    assert app._queue == [str(first)]
    assert str(second) not in stat_calls


def test_drop_skips_dead_path_without_stalling(app, tmp_path, monkeypatch):
    good = tmp_path / "ok.pdf"
    good.write_bytes(b"%PDF-1.4")
    real_isfile = ospath.isfile

    def isfile(path) -> bool:
        if str(path).startswith("\\\\dead"):
            raise OSError("The network path was not found.")
        return real_isfile(path)

    monkeypatch.setattr(gui.os.path, "isfile", isfile)
    app.handle_dropped(["\\\\dead\\share\\missing.pdf", str(good)])
    assert app._queue == [str(good)]


def test_open_output_folder_uses_startfile(app, tmp_path, monkeypatch):
    out = tmp_path / "saved"
    out.mkdir()
    app.settings.output_dir = str(out)
    opened: list[str] = []
    monkeypatch.setattr(gui.sys, "platform", "win32")
    monkeypatch.setattr(
        gui.os, "startfile", lambda p: opened.append(str(p)), raising=False
    )
    app._open_output_folder()
    assert opened == [str(out)]


def test_open_row_output_uses_startfile(app, tmp_path, monkeypatch):
    pdf = tmp_path / "Plans-optimised.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    app._new_run_row(str(tmp_path / "Plans.pdf"))
    iid = app.tree.get_children()[0]
    meta = app._row_meta[iid]
    meta.out_path = str(pdf)
    opened: list[str] = []
    monkeypatch.setattr(gui.sys, "platform", "win32")
    monkeypatch.setattr(
        gui.os, "startfile", lambda p: opened.append(str(p)), raising=False
    )
    monkeypatch.setattr(app.tree, "identify_row", lambda _y: iid)

    class _Evt:
        y = 0

    app._open_row_output(_Evt())
    assert opened == [str(pdf)]


def test_fallback_reasons_shown_in_result_log(app):
    def detail(page, reason):
        return {
            "page": page,
            "ok": False,
            "text_same": True,
            "px_not_explained": 0,
            "max_px_diff": 0,
            "max_disp_mm": None,
            "reason": reason,
            "skipped_render": False,
            "text_ink_lost": False,
            "text_ink_partly_checked": False,
            "text_ink_check_failed": False,
        }

    r = OptimiseResult(
        success=True,
        kept_original=False,
        in_path="Plans.pdf",
        out_path="Plans-optimised.pdf",
        preset="good",
        bytes_in=2_000_000,
        bytes_out=1_000_000,
        percent_saved=50.0,
        seconds=1.0,
        message="Done.",
        verify_ok=True,
        fallback_pages=[2, 3],
        details={
            "visual_check": [
                detail(2, "text differs"),
                detail(3, "text ink lost"),
            ]
        },
    )
    app._show_result(r, False, None)
    text = _log_text(app)
    assert "Left as original on pages: 2, 3" in text
    assert "Page 2: text changed" in text
    assert "Page 3: text ink lost" in text
    assert "\u2014" not in text
