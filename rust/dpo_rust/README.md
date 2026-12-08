# dpo_rust: optional Rust speed-ups

Drawing PDF Optimiser runs fine without this extension. When it is installed, some pure-Python
hot spots run in Rust instead. Output is byte-identical: each Rust function mirrors a Python
function, and anything it does not reproduce exactly goes back to the Python code.

Piece names and dispatch live in `rust/dpo_rust/src/lib.rs` (`PIECES`) and `drawing_pdf_optimiser/native.py`.

## Build

Toolchain is pinned in `rust-toolchain.toml`; dependencies in `Cargo.lock`.

```
pip install maturin==1.16.0
maturin build --release --locked -m rust/dpo_rust/Cargo.toml -o rust-wheels
pip install --no-index --find-links rust-wheels dpo_rust
```

Licences: `cargo deny --locked check` (see `deny.toml`, MIT/Apache/BSD only). After a
dependency change run `python scripts/collect_rust_licenses.py` and update
THIRD-PARTY-NOTICES.md with the table it prints.

## Tests

`tests/test_native_*.py` compare Rust and Python output. They skip when the extension is
missing, unless `DPO_REQUIRE_RUST=1` (CI sets it).