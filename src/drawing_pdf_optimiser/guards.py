"""Input size guards."""
from __future__ import annotations

import os

# Drawing sets above this are rejected before optimisation.
MAX_INPUT_BYTES = 500 * 1024 * 1024  # 500 MiB


def check_input_size(path: str) -> None:
    size = os.path.getsize(path)
    if size > MAX_INPUT_BYTES:
        mib = size / (1024 * 1024)
        limit = MAX_INPUT_BYTES / (1024 * 1024)
        raise ValueError(
            f"This file is about {mib:.0f} MiB. The limit is {limit:.0f} MiB."
        )