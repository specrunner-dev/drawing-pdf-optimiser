#!/usr/bin/env python3
"""Copy dependency licence files into packaging/licenses/ for release builds."""
from __future__ import annotations

import hashlib
import re
import shutil
import site
import sys
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "packaging" / "licenses"
EXTRA = ROOT / "packaging" / "licenses-extra"

SHIPPED = (
    "pikepdf",
    "pillow",
    "numpy",
    "pypdfium2",
    "deflate",
    "packaging",
    "tkinterdnd2",
    "pyinstaller",
)

LICENSE_FILE_RE = re.compile(
    r"(^|/)(LICEN[CS]E|COPYING|NOTICE|AUTHORS|PATENTS)([^/]*$)",
    re.I,
)


def _dist_name(pkg: str) -> str:
    return pkg.replace("_", "-")


def _copy_tree(src: Path, dest: Path) -> list[Path]:
    written: list[Path] = []
    if not src.is_dir():
        return written
    for path in sorted(src.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(src)
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        written.append(target)
    return written


def _copy_file(src: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)
    return dest


def _dist_info_dir(dist) -> Path:
    for entry in dist.files or []:
        loc = entry.locate()
        for parent in loc.parents:
            if parent.name.endswith(".dist-info"):
                return parent
    name = (dist.metadata.get("Name") or "").replace(" ", "-")
    version = dist.version
    for base in site.getsitepackages() + [site.getusersitepackages()]:
        candidate = Path(base) / f"{name}-{version}.dist-info"
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError(f"No dist-info directory for {dist.metadata.get('Name')}")


def _copy_dist_licenses(pkg: str) -> list[Path]:
    dist = distribution(_dist_name(pkg))
    info = _dist_info_dir(dist)
    dest_root = OUT / pkg.replace("-", "_")
    dest_root.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    licenses_dir = info / "licenses"
    if licenses_dir.is_dir():
        written.extend(_copy_tree(licenses_dir, dest_root / "licenses"))

    for candidate in sorted(info.iterdir()):
        if candidate.is_dir():
            if candidate.name in ("licenses", "third-party-licenses"):
                written.extend(
                    _copy_tree(candidate, dest_root / candidate.name)
                )
            continue
        name = candidate.name
        if LICENSE_FILE_RE.search(name):
            written.append(_copy_file(candidate, dest_root / name))
        if name == "METADATA":
            continue
    if (info / "METADATA").is_file():
        for line in (info / "METADATA").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.lower().startswith("license-file:"):
                rel = line.split(":", 1)[1].strip()
                for base in (info, info / "licenses"):
                    src = base / rel
                    if src.is_file():
                        written.append(
                            _copy_file(src, dest_root / "license-files" / rel)
                        )
                        break
                else:
                    raise FileNotFoundError(
                        f"{pkg}: License-File {rel!r} not found under {info}"
                    )

    if not written:
        body = (dist.metadata.get("License") or "").strip()
        if body:
            dest = dest_root / "METADATA_LICENSE.txt"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(body, encoding="utf-8")
            written.append(dest)
        else:
            raise RuntimeError(f"{pkg}: no licence files collected")
    return written


def _copy_extras() -> list[Path]:
    if not EXTRA.is_dir():
        return []
    written: list[Path] = []
    for path in sorted(EXTRA.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(EXTRA)
        target = OUT / "extra" / rel
        written.append(_copy_file(path, target))
    return written


def _copy_python_runtime() -> list[Path]:
    written: list[Path] = []
    prefix = Path(sys.base_prefix)
    lic = prefix / "LICENSE.txt"
    if lic.is_file():
        written.append(_copy_file(lic, OUT / "python" / "LICENSE.txt"))
    elif sys.platform == "win32":
        raise FileNotFoundError(f"CPython LICENSE.txt not found at {lic}")
    else:
        note = OUT / "python" / "README.txt"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(
            "CPython LICENSE.txt is copied on Windows release builds only.\n",
            encoding="utf-8",
        )
        written.append(note)
    tcl_root = prefix / "tcl"
    if tcl_root.is_dir():
        for terms in tcl_root.rglob("license.terms"):
            rel = terms.relative_to(tcl_root)
            written.append(_copy_file(terms, OUT / "tcl" / rel))
    return written


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> None:
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True, exist_ok=True)
    manifest: list[str] = []

    for pkg in SHIPPED:
        try:
            distribution(_dist_name(pkg))
        except PackageNotFoundError as exc:
            raise SystemExit(f"Shipped package not installed: {pkg}") from exc
        for path in _copy_dist_licenses(pkg):
            manifest.append(f"{path.relative_to(OUT)}\t{pkg}\t{_sha256(path)}")

    for path in _copy_extras():
        manifest.append(f"{path.relative_to(OUT)}\textra\t{_sha256(path)}")

    for path in _copy_python_runtime():
        manifest.append(f"{path.relative_to(OUT)}\tpython\t{_sha256(path)}")

    notices = ROOT / "THIRD-PARTY-NOTICES.md"
    licence = ROOT / "LICENSE"
    _copy_file(notices, OUT / "THIRD-PARTY-NOTICES.md")
    _copy_file(licence, OUT / "LICENSE")
    manifest.append(f"THIRD-PARTY-NOTICES.md\troot\t{_sha256(notices)}")
    manifest.append(f"LICENSE\troot\t{_sha256(licence)}")

    (OUT / "MANIFEST.txt").write_text("\n".join(manifest) + "\n", encoding="utf-8")
    print(f"Licence files collected under {OUT} ({len(manifest)} entries)")


if __name__ == "__main__":
    main()