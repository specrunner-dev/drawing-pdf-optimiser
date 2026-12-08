"""Local settings file and the total-saved tally."""
from __future__ import annotations

import json

from drawing_pdf_optimiser import settings as st
from drawing_pdf_optimiser.settings import (
    Settings,
    format_total_saved,
    load_settings,
    save_settings,
)


def test_missing_file_gives_defaults(tmp_path):
    s = load_settings(tmp_path / "nope.json")
    assert s.output_dir is None
    assert s.total_saved_bytes == 0
    assert s.preset == st.DEFAULT_PRESET == "better"
    assert s.auto_optimize_on_drop is False


def test_round_trip(tmp_path):
    path = tmp_path / "sub" / "settings.json"
    s = Settings(
        output_dir=str(tmp_path / "out"),
        total_saved_bytes=12345,
        preset="best",
        auto_optimize_on_drop=True,
    )
    assert save_settings(s, path)
    again = load_settings(path)
    assert again.output_dir == s.output_dir
    assert again.total_saved_bytes == 12345
    assert again.preset == "best"
    assert again.auto_optimize_on_drop is True
    assert [p.name for p in path.parent.iterdir()] == ["settings.json"]


def test_damaged_file_gives_defaults(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{not json", encoding="utf-8")
    assert load_settings(path) == Settings()
    path.write_text("[1, 2]", encoding="utf-8")
    assert load_settings(path) == Settings()


def test_deeply_nested_json_returns_defaults(tmp_path):
    path = tmp_path / "settings.json"
    depth = 10_000
    path.write_text("[" * depth + "null" + "]" * depth, encoding="utf-8")
    assert load_settings(path) == Settings()


def test_bad_values_are_ignored(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({"output_dir": 5, "total_saved_bytes": -10}), encoding="utf-8"
    )
    assert load_settings(path) == Settings()
    path.write_text(
        json.dumps({"output_dir": "  ", "total_saved_bytes": True}), encoding="utf-8"
    )
    assert load_settings(path) == Settings()
    path.write_text(
        json.dumps({"output_dir": "C:\\Out", "total_saved_bytes": 1.5}),
        encoding="utf-8",
    )
    s = load_settings(path)
    assert s.output_dir == "C:\\Out"
    assert s.total_saved_bytes == 0


def test_save_failure_returns_false(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert save_settings(Settings(), blocker / "settings.json") is False


def test_settings_dir_override(monkeypatch, tmp_path):
    monkeypatch.setenv("DPO_SETTINGS_DIR", str(tmp_path / "custom"))
    assert st.settings_path() == tmp_path / "custom" / "settings.json"


def test_settings_file_holds_only_local_fields(tmp_path):
    path = tmp_path / "settings.json"
    save_settings(Settings(output_dir="D:\\x", total_saved_bytes=7), path)
    assert set(json.loads(path.read_text())) == {
        "output_dir",
        "total_saved_bytes",
        "preset",
        "auto_optimize_on_drop",
    }


def test_tally_adds_and_resets():
    s = Settings()
    assert s.add_saved(1000, 400) == 600
    assert s.add_saved(2000, 1500) == 500
    assert s.total_saved_bytes == 1100
    s.reset_tally()
    assert s.total_saved_bytes == 0


def test_tally_never_goes_down_when_output_is_bigger():
    s = Settings(total_saved_bytes=50)
    assert s.add_saved(100, 150) == 0
    assert s.total_saved_bytes == 50


def test_tally_reset_is_remembered(tmp_path):
    path = tmp_path / "settings.json"
    s = Settings(total_saved_bytes=9_000_000)
    save_settings(s, path)
    s.reset_tally()
    save_settings(s, path)
    assert load_settings(path).total_saved_bytes == 0


def test_format_total_saved():
    assert format_total_saved(0) == "0.0 MB"
    assert format_total_saved(12_340_000) == "12.3 MB"
    assert format_total_saved(250_000_000) == "250 MB"
    assert format_total_saved(999_000_000) == "999 MB"
    assert format_total_saved(999_999_999) == "999.9 MB"
    assert format_total_saved(1_000_000_000) == "1.00 GB"
    assert format_total_saved(2_500_000_000) == "2.50 GB"
    assert format_total_saved(-5) == "0.0 MB"
