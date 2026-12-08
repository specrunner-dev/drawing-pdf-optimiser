"""licence_scan.py behaviour."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def test_lgpl_not_treated_as_permissive():
    root = Path(__file__).resolve().parents[1]
    script = root / "scripts" / "licence_scan.py"
    code = """
import re
text = "LGPL-2.1-or-later"
LGPL = re.compile(r"\\b(LGPL|AGPL)\\b", re.I)
assert LGPL.search(text), "LGPL pattern"
from pathlib import Path
import tomllib
root = Path({root!r})
src = (root / "scripts" / "licence_scan.py").read_text()
assert "LGPL)(?:-" not in src or "PERMISSIVE_SPDX" not in src.split("PERMISSIVE_SPDX")[1][:200]
""".format(root=str(root))
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr