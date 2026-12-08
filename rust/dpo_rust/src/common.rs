//! Shared lexer helpers (mirror fastparse / pikepdf tokenising rules).

pyo3::create_exception!(dpo_rust, UsePython, pyo3::exceptions::PyException);

#[inline] pub(crate) fn is_ws(c: u8) -> bool { matches!(c, 0 | 9 | 10 | 12 | 13 | 32) }
#[inline] pub(crate) fn is_delim(c: u8) -> bool { matches!(c, b'(' | b')' | b'<' | b'>' | b'[' | b']' | b'{' | b'}' | b'/' | b'%') }
#[inline] pub(crate) fn is_reg(c: u8) -> bool { !is_ws(c) && !is_delim(c) }
pub(crate) fn skip_ws(b: &[u8], mut i: usize) -> usize { while i < b.len() && is_ws(b[i]) { i += 1; } i }
pub(crate) fn reg_end(b: &[u8], mut i: usize) -> usize { while i < b.len() && is_reg(b[i]) { i += 1; } i }
/// Full match of [+-]?(?:\d+\.?\d*|\.\d+)
pub(crate) fn is_number(t: &[u8]) -> bool {
    let mut i = 0;
    if i < t.len() && (t[i] == b'+' || t[i] == b'-') { i += 1; }
    let s = i;
    while i < t.len() && t[i].is_ascii_digit() { i += 1; }
    let int_digits = i - s;
    if int_digits > 0 {
        if i < t.len() && t[i] == b'.' { i += 1; while i < t.len() && t[i].is_ascii_digit() { i += 1; } }
        return i == t.len();
    }
    if i < t.len() && t[i] == b'.' {
        i += 1; let f = i;
        while i < t.len() && t[i].is_ascii_digit() { i += 1; }
        return i > f && i == t.len();
    }
    false
}
pub(crate) fn is_kw(t: &[u8]) -> bool { matches!(t, b"true" | b"false" | b"null") }

#[allow(dead_code)] // Tk::Python is matched by the parse step but not yet produced
pub(crate) enum Tk { Bail, Python }

pub(crate) fn skip_string(b: &[u8], mut i: usize) -> Result<usize, Tk> {
    let mut depth: i64 = 0;
    while i < b.len() {
        let c = b[i];
        if c == b'\\' { i += 2; continue; }
        if c == b'(' { depth += 1; } else if c == b')' { depth -= 1; if depth == 0 { return Ok(i + 1); } }
        i += 1;
    }
    Err(Tk::Bail)
}
