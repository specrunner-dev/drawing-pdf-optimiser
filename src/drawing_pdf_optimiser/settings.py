"""Small local settings file: output folder and the total-saved tally.

Everything stays in one JSON file on this computer. Nothing is sent anywhere.
The save folder may be a local folder, a mapped drive, or a UNC network path.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .presets import PresetName, normalise_preset

APP_FOLDER_NAME = "Drawing PDF Optimiser"
DEFAULT_PRESET: PresetName = "better"
SETTINGS_FILE_NAME = "settings.json"
# Keeps a damaged or hand-edited file from producing silly numbers on screen.
_MAX_TALLY_BYTES = 1 << 60


def settings_dir() -> Path:
    """Folder that holds the settings file (per user, on this computer)."""
    override = os.environ.get("DPO_SETTINGS_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_FOLDER_NAME
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "drawing-pdf-optimiser"


def settings_path() -> Path:
    return settings_dir() / SETTINGS_FILE_NAME


@dataclass
class Settings:
    # Local, mapped, or UNC path; stored only on this computer.
    output_dir: str | None = None
    total_saved_bytes: int = 0
    preset: PresetName = DEFAULT_PRESET
    auto_optimize_on_drop: bool = False

    def add_saved(self, bytes_in: int, bytes_out: int) -> int:
        """Add one file's saving to the tally. Never goes down; returns the amount added."""
        gained = max(0, int(bytes_in) - int(bytes_out))
        self.total_saved_bytes = min(_MAX_TALLY_BYTES, self.total_saved_bytes + gained)
        return gained

    def reset_tally(self) -> None:
        self.total_saved_bytes = 0


def _clean(data: object) -> Settings:
    out = Settings()
    if not isinstance(data, dict):
        return out
    folder = data.get("output_dir")
    if isinstance(folder, str) and folder.strip():
        out.output_dir = folder
    saved = data.get("total_saved_bytes")
    if isinstance(saved, int) and not isinstance(saved, bool) and 0 <= saved <= _MAX_TALLY_BYTES:
        out.total_saved_bytes = saved
    preset = data.get("preset")
    if isinstance(preset, str):
        try:
            out.preset = normalise_preset(preset)
        except ValueError:
            pass
    auto = data.get("auto_optimize_on_drop")
    if isinstance(auto, bool):
        out.auto_optimize_on_drop = auto
    return out


def load_settings(path: Path | None = None) -> Settings:
    """Read the settings file. A missing or damaged file gives the defaults."""
    target = path or settings_path()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            return _clean(json.load(fh))
    except (OSError, ValueError, RecursionError):
        return Settings()


def save_settings(settings: Settings, path: Path | None = None) -> bool:
    """Write the settings file atomically. Returns False if it could not be written."""
    target = path or settings_path()
    payload = {
        "output_dir": settings.output_dir,
        "total_saved_bytes": int(settings.total_saved_bytes),
        "preset": settings.preset,
        "auto_optimize_on_drop": bool(settings.auto_optimize_on_drop),
    }
    tmp_name = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix="settings-", suffix=".tmp", dir=str(target.parent)
        )
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp_name, target)
        return True
    except OSError:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        return False


def format_total_saved(total_bytes: int) -> str:
    """Friendly size for the tally, using decimal MB, then GB after 1,000 MB."""
    total_bytes = max(0, int(total_bytes))
    if total_bytes >= 1_000_000_000:
        return f"{total_bytes / 1_000_000_000:.2f} GB"
    mb = total_bytes / 1_000_000
    if mb >= 999.5:
        return f"{min(mb, 999.9):.1f} MB"
    if mb >= 100:
        return f"{mb:.0f} MB"
    return f"{mb:.1f} MB"
