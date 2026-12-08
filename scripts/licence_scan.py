#!/usr/bin/env python3
"""Fail if shipped dependency licences look GPL/AGPL/LGPL (with narrow exceptions)."""
from __future__ import annotations

import re
import sys
import tomllib
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

LGPL_AGPL = re.compile(r"\b(LGPL|AGPL|Affero General Public)\b", re.I)
GPL = re.compile(r"\bGPL\b", re.I)
GCC_EXCEPTION = re.compile(
    r"GCC\s+Runtime\s+Library\s+Exception|GCC\s+RUNTIME\s+LIBRARY\s+EXCEPTION",
    re.I,
)
BOOTLOADER_EXCEPTION = re.compile(r"Bootloader\s+exception", re.I)
SKIP = {"pyinstaller"}
# Vendor LICENSE files list optional deps; shipped bits are listed in THIRD-PARTY-NOTICES.
VENDOR_GPL_MENTIONS_OK = {"pillow", "pypdfium2", "pikepdf", "numpy", "deflate"}


def _norm(name: str) -> str:
    return name.lower().replace("-", "_").replace(".", "_")


def _runtime_deps() -> set[str]:
    root = Path(__file__).resolve().parents[1]
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    out: set[str] = set()
    for spec in data["project"]["dependencies"]:
        out.add(_norm(spec.split("==")[0].split("[")[0]))
    return out


def _dist_info_dir(dist) -> Path | None:
    for entry in dist.files or []:
        loc = entry.locate()
        for parent in loc.parents:
            if parent.name.endswith(".dist-info"):
                return parent
    return None


def _primary_licence_text(dist) -> str:
    parts: list[str] = []
    expr = (dist.metadata.get("License-Expression") or "").strip()
    if expr:
        parts.append(expr)
    body = (dist.metadata.get("License") or "").strip()
    if body:
        parts.append(body[:20000])
    info = _dist_info_dir(dist)
    if info:
        for name in ("LICENSE.txt", "LICENSE", "LICENSE.md", "COPYING"):
            path = info / name
            if path.is_file():
                parts.append(path.read_text(encoding="utf-8", errors="replace")[:20000])
                break
        lic_dir = info / "licenses"
        if lic_dir.is_dir():
            for path in sorted(lic_dir.rglob("LICENSE*")):
                if path.is_file():
                    parts.append(path.read_text(encoding="utf-8", errors="replace")[:8000])
    return "\n".join(parts)


def _licence_ok(name: str, text: str) -> bool:
    if not text.strip():
        return True
    if LGPL_AGPL.search(text):
        return False
    if not GPL.search(text):
        return True
    if name.lower() in VENDOR_GPL_MENTIONS_OK:
        return not LGPL_AGPL.search(text)
    if GCC_EXCEPTION.search(text):
        return True
    if name.lower() in SKIP and BOOTLOADER_EXCEPTION.search(text):
        return True
    return False


def main() -> int:
    wanted = _runtime_deps()
    bad: list[str] = []
    for pkg in sorted(wanted):
        try:
            dist = distribution(pkg.replace("_", "-"))
        except PackageNotFoundError:
            try:
                dist = distribution(pkg)
            except PackageNotFoundError:
                bad.append(f"{pkg}: not installed")
                continue
        name = dist.metadata.get("Name") or pkg
        if name.lower() in SKIP:
            continue
        text = _primary_licence_text(dist)
        if not _licence_ok(name, text):
            bad.append(f"{name}: licence review failed ({text[:100]}...)")
    if bad:
        print("Non-permissive licences detected in runtime dependencies:")
        for line in bad:
            print(" ", line)
        return 1
    print(
        f"Licence scan OK ({len(wanted)} runtime packages). "
        "Ship THIRD-PARTY-NOTICES.md with builds."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())