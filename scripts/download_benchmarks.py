#!/usr/bin/env python3
"""Download public NSW Planning Portal benchmark PDFs (not committed)."""
from __future__ import annotations

import json
import re
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "bench"
BENCHMARKS = ROOT / "docs" / "BENCHMARKS.md"
TARGETS = ROOT / "docs" / "benchmark-targets.json"

MAX_DOWNLOAD_BYTES = 250 * 1024 * 1024

ALLOWED_HOSTS = frozenset(
    {
        "apps.planningportal.nsw.gov.au",
        "majorprojects.planningportal.nsw.gov.au",
        "www.planningportal.nsw.gov.au",
    }
)

URL_RE = re.compile(r"https://[^\s|]+")
TABLE_ROW = re.compile(r"^\| `([^`]+)` \| .+ \| (https://\S+) \|")


def urls_from_benchmarks() -> list[tuple[str, str]]:
    if not BENCHMARKS.is_file():
        return []
    out: list[tuple[str, str]] = []
    for line in BENCHMARKS.read_text(encoding="utf-8").splitlines():
        m = TABLE_ROW.match(line.strip())
        if m:
            out.append((m.group(1), m.group(2).rstrip("|").strip()))
        else:
            for url in URL_RE.findall(line):
                if "planningportal" in url:
                    name = Path(urlparse(url).path).name or "download.pdf"
                    out.append((name, url))
    seen: set[str] = set()
    unique: list[tuple[str, str]] = []
    for name, url in out:
        if url not in seen:
            seen.add(url)
            unique.append((Path(name).name, url))
    return unique


def _validate_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"URL must use https: {url}")
    host = parsed.hostname or ""
    if host not in ALLOWED_HOSTS:
        raise ValueError(f"URL host not allowed: {host}")


def _safe_dest(name: str, sub: str) -> Path:
    base = BENCH.resolve()
    dest = (base / sub / Path(name).name).resolve()
    if not str(dest).startswith(str(base)):
        raise ValueError("unsafe destination path")
    return dest


class _HostValidatingRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_url(newurl)
        return urllib.request.Request(
            newurl,
            data=req.data,
            headers=dict(req.header_items()),
            origin_req_host=req.origin_req_host,
            unverifiable=True,
            method=req.get_method(),
        )


def download(name: str, url: str, dest: Path) -> None:
    _validate_url(url)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 10_000:
        print(f"skip {dest.name} ({dest.stat().st_size} B)")
        return
    print(f"fetch {name} ...")
    opener = urllib.request.build_opener(_HostValidatingRedirectHandler)
    req = urllib.request.Request(url, headers={"User-Agent": "drawing-pdf-optimiser/1.0"})
    with opener.open(req, timeout=600) as resp:
        final_url = resp.geturl()
        _validate_url(final_url)
        chunks: list[bytes] = []
        total = 0
        while True:
            block = resp.read(1 << 20)
            if not block:
                break
            total += len(block)
            if total > MAX_DOWNLOAD_BYTES:
                raise ValueError(
                    f"download exceeded size cap ({MAX_DOWNLOAD_BYTES} B): {name}"
                )
            chunks.append(block)
        data = b"".join(chunks)
    dest.write_bytes(data)
    print(f"  wrote {dest} ({len(data)} B)")


def main() -> None:
    entries = urls_from_benchmarks()
    if not entries:
        print("No URLs in docs/BENCHMARKS.md")
        return
    targets = {}
    if TARGETS.is_file():
        targets = json.loads(TARGETS.read_text(encoding="utf-8"))
    for name, url in entries:
        sub = "autocad" if "civil" in name or "ivanhoe" in name else "revit"
        if name not in targets and "civil" in name:
            sub = "autocad"
        download(name, url, _safe_dest(name, sub))


if __name__ == "__main__":
    main()