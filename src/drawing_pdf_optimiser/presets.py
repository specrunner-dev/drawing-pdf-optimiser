"""Good / Better / Best preset definitions."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

PresetName = Literal["good", "better", "best"]


@dataclass(frozen=True)
class Preset:
    name: PresetName
    label: str
    description: str
    image_target_ppi: float | None
    drop_flat_masks: bool
    cadcomp: dict


PRESETS: dict[PresetName, Preset] = {
    "good": Preset(
        name="good",
        label="Good",
        description=(
            "Tidies vector linework and compresses the file. "
            "Images are left as they are."
        ),
        image_target_ppi=None,
        drop_flat_masks=False,
        cadcomp={
            "K": 16,
            "dots": True,
            "dashdots": False,
            "grid": None,
            "dash_tol": 0.005,
            "elide": True,
            "share": True,
            "keep_qq": True,
        },
    ),
    "better": Preset(
        name="better",
        label="Better",
        description=(
            "Everything in Good, plus a 0.01 mm grid snap, simpler dashed lines, "
            "and images above 375 ppi reduced to 300 ppi, including images that "
            "use masks."
        ),
        image_target_ppi=300.0,
        drop_flat_masks=True,
        cadcomp={
            "K": 16,
            "dots": True,
            "dashdots": True,
            "grid": "0.01",
            "dash_tol": 0.005,
            "elide": True,
            "share": True,
            "keep_qq": True,
        },
    ),
    "best": Preset(
        name="best",
        label="Best",
        description=(
            "Everything in Good, plus a 0.02 mm grid snap, images above 250 ppi "
            "reduced to 200 ppi (JPEG quality 85), and unused flat masks removed "
            "when it is safe to do so."
        ),
        image_target_ppi=200.0,
        drop_flat_masks=True,
        cadcomp={
            "K": 16,
            "dots": True,
            "dashdots": True,
            "grid": "0.02",
            "dash_tol": 0.01,
            "elide": True,
            "share": True,
            "keep_qq": True,
        },
    ),
}


def normalise_preset(preset: PresetName | str) -> PresetName:
    key = preset.lower().strip()
    if key not in PRESETS:
        raise ValueError(f"Unknown preset {preset!r}. Use good, better, or best.")
    return key  # type: ignore[return-value]