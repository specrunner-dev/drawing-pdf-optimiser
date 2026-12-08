"""Shared helpers for agent-text audit pytest checks (doc/code sync)."""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# README + docs markdown scanned for backtick file paths.
DOC_GLOB = ("README.md", "docs/*.md")

_PATH_IN_BACKTICKS = re.compile(r"`([^`\n]+)`")
_SKIP_BACKTICK = re.compile(
    r"^(https?://|good|better|best|\d|name-optimised|all|scan|parse|noop|dashdots|dots|cuts|keys|segments)$",
    re.I,
)
_looks_like_path = re.compile(
    r"(?:^|[\w.-]+/)[\w./-]+\.(?:md|py|json|txt|yml|toml|spec|ico)$|^[\w.-]+\.(?:md|py|json|txt|yml|toml|spec)$",
    re.I,
)

CLAIMS_EVIDENCE = ROOT / "docs" / "claims-evidence.md"
AUTOMATED_TESTS_IN_EVIDENCE = re.compile(r"(?i)(covered by )?automated tests")

# Claim substring (evidence cell) -> test paths that must exist.
CLAIM_EVIDENCE_TEST_FILES: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"shrinks architectural", re.I), ("tests/test_pipeline.py",)),
    (
        re.compile(r"never overwrites", re.I),
        ("tests/test_outputs.py", "tests/test_gui_features.py"),
    ),
    (re.compile(r"settings stay", re.I), ("tests/test_settings_tally.py",)),
    (
        re.compile(r"does not add new encryption", re.I),
        ("tests/test_gui_encrypt_exit.py",),
    ),
    (
        re.compile(r"password to open are skipped", re.I),
        ("tests/test_security.py", "tests/test_pipeline.py"),
    ),
)

PRESET_PPI_LINE = re.compile(
    r"images above (\d+(?:\.\d+)?) ppi reduced to (\d+(?:\.\d+)?) ppi",
    re.I,
)

RUST_README = ROOT / "rust" / "dpo_rust" / "README.md"
RUST_PIECES_IN_TABLE = re.compile(r"^\|\s*`(\w+)`\s*\|", re.M)
RUST_PIECES_IN_RS = re.compile(r'add\("PIECES",\s*vec!\[([^\]]+)\]')

BENCHMARK_CI_ACCEPTANCE = re.compile(
    r"(?i)manual and CI acceptance|for manual and CI acceptance",
)

NATIVE_PY = ROOT / "src" / "drawing_pdf_optimiser" / "native.py"
MAX_NATIVE_RUST_README_OVERLAP_BYTES = 400


def markdown_paths_to_verify(*, extra_missing: tuple[str, ...] = ()) -> list[str]:
    found: list[str] = []
    for pattern in DOC_GLOB:
        for path in sorted(ROOT.glob(pattern)):
            text = path.read_text(encoding="utf-8")
            for raw in _PATH_IN_BACKTICKS.findall(text):
                candidate = raw.strip()
                if _SKIP_BACKTICK.match(candidate):
                    continue
                if " " in candidate or candidate.startswith("python "):
                    continue
                if not _looks_like_path.search(candidate):
                    continue
                if candidate.startswith("http"):
                    continue
                found.append(candidate.replace("\\", "/"))
    for p in extra_missing:
        found.append(p)
    return sorted(set(found))


def claims_evidence_rows() -> list[tuple[str, str]]:
    if not CLAIMS_EVIDENCE.is_file():
        return []
    rows: list[tuple[str, str]] = []
    for line in CLAIMS_EVIDENCE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line.startswith("|") or line.startswith("| Claim") or line.startswith("|-"):
            continue
        parts = [c.strip() for c in line.split("|")[1:-1]]
        if len(parts) >= 2:
            rows.append((parts[0], parts[1]))
    return rows


def rust_pieces_from_lib_rs() -> frozenset[str]:
    lib = (ROOT / "rust" / "dpo_rust" / "src" / "lib.rs").read_text(encoding="utf-8")
    m = RUST_PIECES_IN_RS.search(lib)
    if not m:
        raise AssertionError("Could not parse PIECES from rust/dpo_rust/src/lib.rs")
    names = re.findall(r'"(\w+)"', m.group(1))
    return frozenset(names)


def rust_readme_piece_names(readme_text: str | None = None) -> frozenset[str]:
    text = readme_text if readme_text is not None else RUST_README.read_text(encoding="utf-8")
    return frozenset(RUST_PIECES_IN_TABLE.findall(text))


def native_module_docstring() -> str:
    src = NATIVE_PY.read_text(encoding="utf-8")
    mod = ast.parse(src)
    for node in mod.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            if isinstance(node.value.value, str):
                return node.value.value
    return ""


def longest_common_substring_bytes(a: str, b: str) -> int:
    if not a or not b:
        return 0
    a_norm = " ".join(a.split())
    b_norm = " ".join(b.split())
    best_text = ""
    la, lb = len(a_norm), len(b_norm)
    for i in range(la):
        for j in range(lb):
            k = 0
            while i + k < la and j + k < lb and a_norm[i + k] == b_norm[j + k]:
                k += 1
            if k > len(best_text):
                best_text = a_norm[i : i + k]
    return len(best_text.encode("utf-8"))


def overlap_native_rust_readme(native_doc: str, rust_readme: str) -> int:
    return longest_common_substring_bytes(native_doc, rust_readme)