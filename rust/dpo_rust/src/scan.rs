//! Image-position (PPI) scanner: mirrors pikepdf.parse_content_stream(stream, "q Q cm Do")
//! plus the CTM stack in ppi._walk_ops. Returns None (caller uses the Python path) for anything
//! it does not model exactly.
use crate::common::*;
use pyo3::prelude::*;
use pyo3::types::{PyList, PyTuple};

#[derive(Clone, Copy)]
pub(crate) enum Opd { Num(f64), Name(usize, usize), Other }
pub(crate) fn clean_word(t: &[u8]) -> bool {
    let c = t[0];
    (c.is_ascii_alphabetic() || c == b'\'' || c == b'"')
        && t.iter().all(|&x| x.is_ascii_alphanumeric() || x == b'*' || x == b'\'' || x == b'"')
}
/// Max nesting of '[' / '<<'. Deeper input returns None so the Python path runs.
/// The walker is a loop, so a deep nest cannot overflow the process stack.
pub(crate) const MAX_CONTAINER_DEPTH: usize = 256;

/// Skip one array/dict body starting after '[' or '<<'; returns index after the matching close.
pub(crate) fn skip_container(b: &[u8], mut i: usize, close_dict: bool) -> Option<usize> {
    let n = b.len();
    let mut stack: Vec<bool> = vec![close_dict];
    while !stack.is_empty() {
        i = skip_ws(b, i);
        if i >= n { return None; }
        let want_dict = *stack.last().unwrap();
        match b[i] {
            b'(' => { i = skip_string(b, i).ok()?; }
            b'[' => {
                if stack.len() >= MAX_CONTAINER_DEPTH { return None; }
                stack.push(false);
                i += 1;
            }
            b']' => {
                if want_dict { return None; }
                stack.pop();
                i += 1;
            }
            b'<' => {
                if i + 1 < n && b[i + 1] == b'<' {
                    if stack.len() >= MAX_CONTAINER_DEPTH { return None; }
                    stack.push(true);
                    i += 2;
                } else {
                    let p = b[i..].iter().position(|&x| x == b'>')?;
                    if !b[i + 1..i + p].iter().all(|c| c.is_ascii_hexdigit() || is_ws(*c)) { return None; }
                    i = i + p + 1;
                }
            }
            b'>' => {
                if want_dict && i + 1 < n && b[i + 1] == b'>' {
                    stack.pop();
                    i += 2;
                } else {
                    return None;
                }
            }
            b'/' => { let e = reg_end(b, i + 1); if e == i + 1 || b[i + 1..e].contains(&b'#') { return None; } i = e; }
            b'%' | b')' | b'{' | b'}' => return None,
            _ => {
                let e = reg_end(b, i); let tok = &b[i..e];
                if !(is_number(tok) || is_kw(tok)) { return None; }
                i = e;
            }
        }
    }
    Some(i)
}
#[pyfunction]
pub fn ppi_scan<'py>(py: Python<'py>, buf: &[u8], ctm: (f64, f64, f64, f64, f64, f64)) -> PyResult<Option<Bound<'py, PyTuple>>> {
    let n = buf.len();
    let mut i = 0usize;
    let mut opds: Vec<Opd> = Vec::with_capacity(16);
    let mut stack: Vec<[f64; 6]> = vec![[ctm.0, ctm.1, ctm.2, ctm.3, ctm.4, ctm.5]];
    let mut nops: u64 = 0;
    let events = PyList::empty(py);
    loop {
        i = skip_ws(buf, i);
        if i >= n { break; }
        match buf[i] {
            b'(' => { match skip_string(buf, i) { Ok(e) => i = e, Err(_) => return Ok(None) } opds.push(Opd::Other); }
            b'[' => { match skip_container(buf, i + 1, false) { Some(e) => i = e, None => return Ok(None) } opds.push(Opd::Other); }
            b'<' => {
                if i + 1 < n && buf[i + 1] == b'<' { match skip_container(buf, i + 2, true) { Some(e) => i = e, None => return Ok(None) } }
                else {
                    let p = match buf[i..].iter().position(|&x| x == b'>') { Some(p) => p, None => return Ok(None) };
                    if !buf[i + 1..i + p].iter().all(|c| c.is_ascii_hexdigit() || is_ws(*c)) { return Ok(None); }
                    i = i + p + 1;
                }
                opds.push(Opd::Other);
            }
            b'/' => {
                let e = reg_end(buf, i + 1);
                if e == i + 1 || buf[i + 1..e].contains(&b'#') || !buf[i + 1..e].is_ascii() { return Ok(None); }
                opds.push(Opd::Name(i + 1, e)); i = e;
            }
            b'>' | b']' | b')' | b'%' | b'{' | b'}' => return Ok(None),
            _ => {
                let e = reg_end(buf, i); let tok = &buf[i..e]; i = e;
                if is_number(tok) {
                    let digits = tok.iter().filter(|c| c.is_ascii_digit()).count();
                    if !tok.contains(&b'.') && digits > 18 { return Ok(None); }
                    let s = std::str::from_utf8(tok).unwrap();
                    let v: f64 = match s.parse() { Ok(v) => v, Err(_) => return Ok(None) };
                    opds.push(Opd::Num(v)); continue;
                }
                if is_kw(tok) { opds.push(Opd::Other); continue; }
                if !clean_word(tok) { return Ok(None); }
                match tok {
                    b"BI" | b"ID" | b"EI" => return Ok(None),
                    b"q" => { nops += 1; let top = *stack.last().unwrap(); stack.push(top); }
                    b"Q" => { nops += 1; if stack.len() > 1 { stack.pop(); } }
                    b"cm" => {
                        nops += 1;
                        if opds.len() >= 6 {
                            let mut m = [0f64; 6];
                            for k in 0..6 { match opds[k] { Opd::Num(v) => m[k] = v, _ => return Ok(None) } }
                            let [a1, b1, c1, d1, e1, f1] = *stack.last().unwrap();
                            let [a2, b2, c2, d2, e2, f2] = m;
                            let r = [a1 * a2 + b1 * c2, a1 * b2 + b1 * d2, c1 * a2 + d1 * c2, c1 * b2 + d1 * d2,
                                     e1 * a2 + f1 * c2 + e2, e1 * b2 + f1 * d2 + f2];
                            *stack.last_mut().unwrap() = r;
                        }
                    }
                    b"Do" => {
                        let k = nops; nops += 1;
                        if !opds.is_empty() {
                            match opds[0] {
                                Opd::Name(a, b) => {
                                    let c = stack.last().unwrap();
                                    let name = std::str::from_utf8(&buf[a..b]).unwrap();
                                    events.append((k, format!("/{}", name), (c[0], c[1], c[2], c[3], c[4], c[5])))?;
                                }
                                _ => return Ok(None),
                            }
                        }
                    }
                    _ => {}
                }
                opds.clear();
            }
        }
    }
    Ok(Some(PyTuple::new(py, [nops.into_pyobject(py)?.into_any(), events.into_any()])?))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn skip_array(b: &[u8]) -> Option<usize> { skip_container(b, 1, false) }
    fn skip_dict(b: &[u8]) -> Option<usize> { skip_container(b, 2, true) }

    #[test]
    fn skip_shallow_array_and_dict() {
        assert_eq!(skip_array(b"[]"), Some(2));
        assert_eq!(skip_array(b"[1 2 /N (hi)]X"), Some(13));
        assert_eq!(skip_dict(b"<< /A 1 >>X"), Some(10));
        assert_eq!(skip_array(b"[<< /A 1 >>]"), Some(12));
    }

    #[test]
    fn skip_nested_at_depth_cap() {
        let d = MAX_CONTAINER_DEPTH;
        let arr = [b"[".repeat(d), b"]".repeat(d)].concat();
        assert_eq!(skip_array(&arr), Some(arr.len()));
        let dict = [b"<<".repeat(d), b">>".repeat(d)].concat();
        assert_eq!(skip_dict(&dict), Some(dict.len()));
    }

    #[test]
    fn skip_nested_past_depth_cap_returns_none() {
        let d = MAX_CONTAINER_DEPTH + 1;
        let arr = [b"[".repeat(d), b"]".repeat(d)].concat();
        assert_eq!(skip_array(&arr), None);
        let dict = [b"<<".repeat(d), b">>".repeat(d)].concat();
        assert_eq!(skip_dict(&dict), None);
        // Pathological depth must not overflow the stack.
        let huge = 20_000;
        let arr = [b"[".repeat(huge), b"]".repeat(huge)].concat();
        assert_eq!(skip_array(&arr), None);
        let dict = [b"<<".repeat(huge), b">>".repeat(huge)].concat();
        assert_eq!(skip_dict(&dict), None);
    }
}

