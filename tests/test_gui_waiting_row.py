"""Results table: Ready rows, in-place optimise, and Clear list."""
from __future__ import annotations

import tkinter as tk
from pathlib import Path

import pytest

import drawing_pdf_optimiser.gui as gui
from test_gui_features import _teardown_tk_root
from drawing_pdf_optimiser.gui import (
    _HistoryRow,
    find_waiting_row_iid,
    optimise_row_reuse_iid,
)
from drawing_pdf_optimiser.pipeline import OptimiseResult
from drawing_pdf_optimiser.settings import Settings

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


def test_find_waiting_row_iid_empty():
    assert find_waiting_row_iid({}) is None


def test_find_waiting_row_iid_ignores_done():
    meta = {
        "a": _HistoryRow(iid="a", in_path="/x.pdf", status="Done"),
        "b": _HistoryRow(iid="b", in_path="/y.pdf", status="Ready"),
    }
    assert find_waiting_row_iid(meta) == "b"


def test_optimise_row_reuse_iid_matches_path_only():
    meta = {
        "w": _HistoryRow(iid="w", in_path="/wait.pdf", status="Ready"),
    }
    assert optimise_row_reuse_iid(meta, "/wait.pdf") == "w"
    assert optimise_row_reuse_iid(meta, "/other.pdf") is None


def test_add_pdf_shows_ready_row_with_original_size(app, tmp_path):
    pdf = tmp_path / "Plans.pdf"
    payload = b"%PDF-1.4" + b"x" * 50_000
    pdf.write_bytes(payload)
    app._set_chosen_pdf(str(pdf))
    assert len(app.tree.get_children()) == 1
    iid = app.tree.get_children()[0]
    values = app.tree.item(iid, "values")
    assert values[0] == "Ready"
    assert "Plans.pdf" in values[1]
    assert values[2] == gui._fmt_size_mb(len(payload))
    assert values[3] == ""
    assert values[4] == ""
    assert app.tree.selection() == (iid,)
    assert str(app.btn_optimise.cget("state")) == "normal"


def test_replace_waiting_row_updates_same_iid(app, tmp_path):
    first = tmp_path / "first.pdf"
    second = tmp_path / "second.pdf"
    first.write_bytes(b"%PDF-1.4")
    second.write_bytes(b"%PDF-1.4")
    app._set_chosen_pdf(str(first))
    iid_first = app.tree.get_children()[0]
    app._set_chosen_pdf(str(second))
    assert len(app.tree.get_children()) == 1
    assert app.tree.get_children()[0] == iid_first
    assert "second.pdf" in app.tree.item(iid_first, "values")[1]
    assert app._queue == [str(second)]


def test_completed_row_preserved_when_adding_new_waiting(app, tmp_path):
    done = tmp_path / "done.pdf"
    waiting = tmp_path / "new.pdf"
    done.write_bytes(b"%PDF-1.4")
    waiting.write_bytes(b"%PDF-1.4")
    app._new_run_row(str(done))
    done_iid = app.tree.get_children()[0]
    app._finish_file_result(
        OptimiseResult(
            success=True,
            kept_original=False,
            in_path=str(done),
            out_path=str(tmp_path / "done-optimised.pdf"),
            preset="good",
            bytes_in=2_000_000,
            bytes_out=1_000_000,
            percent_saved=50.0,
            seconds=1.0,
            message="Done.",
            verify_ok=True,
        ),
        "File 1 of 1",
        False,
        done_iid,
    )
    app._set_chosen_pdf(str(waiting))
    children = app.tree.get_children()
    assert len(children) == 2
    assert app.tree.item(children[0], "values")[0] == "Ready"
    assert app.tree.item(children[1], "values")[0] == "Done"


def test_begin_optimise_row_reuses_waiting_iid(app, tmp_path):
    pdf = tmp_path / "run.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    app._set_chosen_pdf(str(pdf))
    ready_iid = app.tree.get_children()[0]
    opt_iid = app._begin_optimise_row(str(pdf))
    assert opt_iid == ready_iid
    assert len(app.tree.get_children()) == 1
    assert app.tree.item(opt_iid, "values")[0].startswith("Optimising")


@pytest.fixture
def app_with_pdf(app, tmp_path):
    pdf = tmp_path / "Plans.pdf"
    pdf.write_bytes(b"%PDF-1.4" + b"y" * 10_000)
    app._set_chosen_pdf(str(pdf))
    return app, pdf


def test_clear_list_removes_rows_and_waiting_queue(app_with_pdf):
    app, _pdf = app_with_pdf
    assert app._queue
    assert app.tree.get_children()
    app._clear_result_list()
    assert app.tree.get_children() == ()
    assert app._queue == []
    assert str(app.btn_optimise.cget("state")) == "disabled"
    assert str(app.btn_clear_list.cget("state")) == "disabled"


def test_clear_list_does_not_reset_tally(app, tmp_path, monkeypatch):
    try:
        root = gui._make_root()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    frame = gui.OptimiserFrame(root, Settings(total_saved_bytes=5_000_000))
    frame.pack()
    try:
        frame._refresh_tally()
        assert "5.0 MB" in frame.tally_var.get()
        pdf = tmp_path / "a.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        frame._set_chosen_pdf(str(pdf))
        frame._clear_result_list()
        assert frame.settings.total_saved_bytes == 5_000_000
        assert "5.0 MB" in frame.tally_var.get()
    finally:
        _teardown_tk_root(root, frame)


def test_clear_list_disabled_while_busy(app_with_pdf):
    app, _pdf = app_with_pdf
    app._busy = True
    app._refresh_clear_list_button()
    assert str(app.btn_clear_list.cget("state")) == "disabled"


def test_clear_list_no_op_while_busy(app_with_pdf):
    app, _pdf = app_with_pdf
    app._busy = True
    app._clear_result_list()
    assert app.tree.get_children()
    assert app._queue