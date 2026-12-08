"""Agent-text audit: doc paths, claims evidence map, README presets, benchmarks, Rust docs."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from drawing_pdf_optimiser import presets as presets_mod

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_text_audit_lib as lib  # noqa: E402

ROOT = lib.ROOT
SEED = os.environ.get("DPO_AGENT_TEXT_AUDIT_SEED", "")


def test_doc_path_exists() -> None:
    extra: tuple[str, ...] = ()
    if SEED == "doc_path_exists":
        extra = ("docs/missing.md",)
    missing = [p for p in lib.markdown_paths_to_verify(extra_missing=extra) if not (ROOT / p).is_file()]
    assert not missing, f"Missing paths referenced in docs: {missing}"


def test_claims_evidence_test_map() -> None:
    phantom = "tests/test_phantom_claim_evidence.py"
    if SEED == "claims_evidence_test_map":
        required = (phantom,)
    else:
        required = ()

    for claim, evidence in lib.claims_evidence_rows():
        if not lib.AUTOMATED_TESTS_IN_EVIDENCE.search(evidence):
            continue
        matched_files: list[str] = []
        for pattern, files in lib.CLAIM_EVIDENCE_TEST_FILES:
            if pattern.search(claim):
                matched_files.extend(files)
        if SEED == "claims_evidence_test_map" and "encryption" in claim.lower():
            matched_files.extend(required)
        assert matched_files, f"No test mapping for claim with automated-tests evidence: {claim!r}"
        for rel in matched_files:
            assert (ROOT / rel).is_file(), f"Missing test file {rel} for claim {claim!r}"


def test_preset_readme_sync() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    if SEED == "preset_readme_sync":
        readme = readme.replace("375 ppi", "370 ppi", 1)

    pairs = lib.PRESET_PPI_LINE.findall(readme)
    assert len(pairs) >= 2, "README preset table must list Better and Best PPI thresholds"

    expected: dict[float, float] = {}
    for name in ("better", "best"):
        preset = presets_mod.PRESETS[name]
        target = preset.image_target_ppi
        assert target is not None
        expected[target * 1.25] = target

    for above_s, target_s in pairs:
        above = float(above_s)
        target = float(target_s)
        assert above in expected, f"Unexpected threshold {above} ppi in README"
        assert expected[above] == target, (
            f"README {above}→{target} ppi does not match presets.py "
            f"({expected[above]} target, {above / 1.25} expected above)"
        )


def test_benchmark_ci_claim() -> None:
    benchmarks = (ROOT / "docs" / "BENCHMARKS.md").read_text(encoding="utf-8")
    if SEED == "benchmark_ci_claim":
        benchmarks = benchmarks.replace(
            "optional manual acceptance checks",
            "optional manual and CI acceptance checks",
            1,
        )
    ci_yml = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    if lib.BENCHMARK_CI_ACCEPTANCE.search(benchmarks):
        runs_in_ci = "run_acceptance.py" in ci_yml or "download_benchmarks.py" in ci_yml
        assert runs_in_ci, (
            "docs/BENCHMARKS.md implies CI runs acceptance checks but "
            ".github/workflows/ci.yml does not call run_acceptance or download_benchmarks"
        )


def test_rust_readme_pieces() -> None:
    readme = lib.RUST_README.read_text(encoding="utf-8")
    if SEED == "rust_readme_pieces":
        readme += "\n| `phantom_piece` | `x` | `y.rs` |\n"
    expected = lib.rust_pieces_from_lib_rs()
    listed = lib.rust_readme_piece_names(readme)
    assert listed <= expected, f"README lists unknown pieces: {sorted(listed - expected)}"
    assert listed == expected or not listed, (
        "If rust/dpo_rust/README lists pieces, it must list exactly lib.rs PIECES"
    )


def test_duplicate_native_readme() -> None:
    native_doc = lib.native_module_docstring()
    rust_readme = lib.RUST_README.read_text(encoding="utf-8")
    if SEED == "duplicate_native_readme":
        native_doc = native_doc + "\n" + rust_readme
    overlap = lib.overlap_native_rust_readme(native_doc, rust_readme)
    assert overlap <= lib.MAX_NATIVE_RUST_README_OVERLAP_BYTES, (
        f"native.py module docstring shares {overlap} B with rust/dpo_rust/README.md "
        f"(max {lib.MAX_NATIVE_RUST_README_OVERLAP_BYTES}); dedupe agent-facing prose"
    )