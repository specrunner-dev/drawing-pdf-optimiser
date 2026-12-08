#!/usr/bin/env python3
"""Copy licence files of every crate compiled into the dpo_rust extension (Windows x64 build)
into packaging/licenses-extra/rust/<crate>-<version>/, and print a notices table.

Run after changing rust/dpo_rust/Cargo.toml or Cargo.lock, then commit the result.
Build-time-only crates (proc macros, build scripts) are skipped: they are not shipped."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CRATE = ROOT / "rust" / "dpo_rust"
OUT = ROOT / "packaging" / "licenses-extra" / "rust"
TARGET = "x86_64-pc-windows-msvc"
BAD = ("GPL", "AGPL", "LGPL")


def main() -> int:
    meta = json.loads(subprocess.check_output(
        ["cargo", "metadata", "--format-version", "1", "--locked", "--filter-platform", TARGET],
        cwd=CRATE))
    pkgs = {p["id"]: p for p in meta["packages"]}
    nodes = {n["id"]: n for n in meta["resolve"]["nodes"]}
    root = meta["resolve"]["root"]
    shipped: set[str] = set()
    todo = [root]
    while todo:  # follow normal (non-build, non-dev) dependency edges only
        nid = todo.pop()
        for dep in nodes[nid]["deps"]:
            if any(k["kind"] is None for k in dep["dep_kinds"]):
                p = pkgs[dep["pkg"]]
                if any("proc-macro" in t["kind"] for t in p["targets"]):
                    continue
                if dep["pkg"] not in shipped:
                    shipped.add(dep["pkg"])
                    todo.append(dep["pkg"])
    if OUT.exists():
        shutil.rmtree(OUT)
    rows = []
    for pid in sorted(shipped, key=lambda i: pkgs[i]["name"]):
        p = pkgs[pid]
        lic = p.get("license") or "UNKNOWN"
        if any(b in lic.upper() for b in BAD) or lic == "UNKNOWN":
            print(f"refusing {p['name']} {p['version']}: licence {lic}", file=sys.stderr)
            return 1
        src = Path(p["manifest_path"]).parent
        files = sorted(f for f in src.iterdir() if f.is_file() and f.name.upper().startswith(("LICENSE", "LICENCE", "COPYING", "NOTICE")))
        if not files:
            print(f"no licence file in {p['name']} {p['version']}", file=sys.stderr)
            return 1
        dest = OUT / f"{p['name']}-{p['version']}"
        dest.mkdir(parents=True)
        for f in files:
            shutil.copy2(f, dest / f.name)
        rows.append(f"| {p['name']} {p['version']} | {lic} | |")
    print("| Component | Licence | Notes |\n|-----------|---------|-------|")
    print("| dpo_rust 0.1.0 (this project) | MIT | Optional; the app still works if it is not present |")
    print("\n".join(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
