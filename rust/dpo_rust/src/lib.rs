//! Optional Rust speed-ups for Drawing PDF Optimiser.
//! Every function mirrors a Python function byte for byte. When an input needs behaviour this
//! port does not replicate exactly, it signals "use Python" (UsePython, a status code or None)
//! and the caller runs the original Python code. Any other error, including a Rust panic, also
//! makes the caller fall back to Python (see drawing_pdf_optimiser/native.py).
use pyo3::prelude::*;

mod common;
mod linework;
mod ops;
mod parse;
mod scan;

#[pymodule]
fn dpo_rust(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("UsePython", m.py().get_type::<common::UsePython>())?;
    m.add("PIECES", vec!["scan", "parse", "noop", "dashdots", "dots", "cuts", "keys", "segments"])?;
    m.add_function(wrap_pyfunction!(scan::ppi_scan, m)?)?;
    m.add_function(wrap_pyfunction!(parse::tokenize, m)?)?;
    m.add_function(wrap_pyfunction!(linework::drop_noop_clips, m)?)?;
    m.add_function(wrap_pyfunction!(linework::dots_closepath, m)?)?;
    m.add_function(wrap_pyfunction!(linework::cut_points, m)?)?;
    m.add_function(wrap_pyfunction!(linework::chunk_keys, m)?)?;
    m.add_function(wrap_pyfunction!(linework::segments_for_page, m)?)?;
    m.add_function(wrap_pyfunction!(linework::dash_dots, m)?)?;
    m.add_function(wrap_pyfunction!(panic_for_tests, m)?)?;
    Ok(())
}

/// Test hook: always panics, so tests can prove a panic falls back to Python.
#[pyfunction]
fn panic_for_tests() -> PyResult<()> {
    panic!("dpo_rust deliberate test panic")
}
