//! Parse step: Rust tokeniser behind fastparse.parse_page_fast.
use crate::common::*;
use crate::ops::*;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyList, PyString, PyTuple};
use std::collections::HashMap;
use std::hash::{BuildHasherDefault, Hasher};

#[derive(Default)]
pub(crate) struct FxHasher { h: u64 }
impl Hasher for FxHasher {
    #[inline] fn write(&mut self, bytes: &[u8]) {
        for &b in bytes { self.h = (self.h.rotate_left(5) ^ (b as u64)).wrapping_mul(0x51_7c_c1_b7_27_22_0a_95); }
    }
    #[inline] fn finish(&self) -> u64 { self.h }
}
pub(crate) type FxMap<K, V> = HashMap<K, V, BuildHasherDefault<FxHasher>>;

pub(crate) fn scan_complex(b: &[u8], mut i: usize) -> Result<usize, Tk> {
    let n = b.len();
    loop {
        i = skip_ws(b, i);
        if i >= n { return Err(Tk::Bail); }
        let c = b[i];
        match c {
            b'(' => { i = skip_string(b, i)?; }
            b'<' => {
                if i + 1 < n && b[i + 1] == b'<' { i += 2; } else {
                    match b[i..].iter().position(|&x| x == b'>') { Some(p) => i = i + p + 1, None => return Err(Tk::Bail) }
                }
            }
            b'>' => { if !(i + 1 < n && b[i + 1] == b'>') { return Err(Tk::Bail); } i += 2; }
            b'[' | b']' | b'{' | b'}' => { i += 1; }
            b'/' => { let e = reg_end(b, i + 1); i = if e > i + 1 { e } else { i + 1 }; }
            b'%' | b')' => return Err(Tk::Bail),
            _ => {
                let e = reg_end(b, i);
                let tok = &b[i..e];
                i = e;
                if is_number(tok) || is_kw(tok) { continue; }
                if is_bail_op(tok) { return Err(Tk::Bail); }
                return Ok(i);
            }
        }
    }
}

pub(crate) const MAX_TOK: usize = 64;
pub(crate) const MAX_DIGITS: usize = 40;

pub(crate) fn int_str(t: &[u8]) -> Result<String, Tk> {
    // str(int(t)) for a token with no '.'
    let (neg, d) = match t[0] { b'-' => (true, &t[1..]), b'+' => (false, &t[1..]), _ => (false, t) };
    if d.len() > MAX_DIGITS { return Err(Tk::Bail); }
    let mut k = 0; while k < d.len() && d[k] == b'0' { k += 1; }
    let body = &d[k..];
    if body.is_empty() { return Ok("0".to_string()); }
    let mut s = String::with_capacity(body.len() + 1);
    if neg { s.push('-'); }
    s.push_str(std::str::from_utf8(body).unwrap());
    Ok(s)
}

pub(crate) struct Fmt<'py> {
    py: Python<'py>,
    slow: Bound<'py, PyAny>,
    rnd: Option<i64>,
    grid: Option<(u128, u32)>, // grid = gm * 10^-ge, gm in {1,2,5}
    cache: FxMap<Vec<u8>, String>,
    rcache: FxMap<Vec<u8>, String>,
}
impl<'py> Fmt<'py> {
    fn call_slow(&self, t: &[u8], r: Option<i64>) -> Result<String, PyErr> {
        let res = self.slow.call1((PyBytes::new(self.py, t), r))?;
        res.extract::<String>()
    }
    /// _fnum
    fn fnum(&mut self, t: &[u8], line: &mut String) -> Result<Result<(), Tk>, PyErr> {
        if t.len() > MAX_TOK { return Ok(Err(Tk::Bail)); }
        if let Some(s) = self.cache.get(t) { line.push_str(s); return Ok(Ok(())); }
        let s = if !t.contains(&b'.') {
            match int_str(t) { Ok(s) => s, Err(e) => return Ok(Err(e)) }
        } else {
            let neg = t[0] == b'-';
            let u = if t[0] == b'-' || t[0] == b'+' { &t[1..] } else { t };
            let dot = u.iter().position(|&c| c == b'.').unwrap();
            let (ip, fp) = (&u[..dot], &u[dot + 1..]);
            if ip.len() + fp.len() > MAX_DIGITS { return Ok(Err(Tk::Bail)); }
            let mut a = 0; while a < ip.len() && ip[a] == b'0' { a += 1; }
            let ip = &ip[a..];
            let mut z = fp.len(); while z > 0 && fp[z - 1] == b'0' { z -= 1; }
            let fp = &fp[..z];
            if ip.len() + fp.len() > 24 {
                self.call_slow(t, None)?
            } else if ip.is_empty() && fp.is_empty() {
                "0".to_string()
            } else {
                let mut s = String::with_capacity(ip.len() + fp.len() + 2);
                if neg { s.push('-'); }
                s.push_str(std::str::from_utf8(ip).unwrap());
                if !fp.is_empty() { s.push('.'); s.push_str(std::str::from_utf8(fp).unwrap()); }
                s
            }
        };
        line.push_str(&s);
        self.cache.insert(t.to_vec(), s);
        Ok(Ok(()))
    }
    /// path-op operand with rnd set: str(int(t)) or fmt_num(Decimal(t), rnd)
    fn rnum(&mut self, t: &[u8], line: &mut String) -> Result<Result<(), Tk>, PyErr> {
        if t.len() > MAX_TOK { return Ok(Err(Tk::Bail)); }
        if !t.contains(&b'.') {
            let d = if t[0] == b'-' || t[0] == b'+' { &t[1..] } else { t };
            if d.len() > MAX_DIGITS { return Ok(Err(Tk::Bail)); }
            return Ok(int_str(t).map(|v| line.push_str(&v)));
        }
        if let Some(s) = self.rcache.get(t) { line.push_str(s); return Ok(Ok(())); }
        let s = match self.grid_fmt(t) { Some(s) => s, None => self.call_slow(t, self.rnd)? };
        line.push_str(&s);
        self.rcache.insert(t.to_vec(), s);
        Ok(Ok(()))
    }
    /// fmt_num(Decimal(t), rnd) with GRID = gm*10^-ge: (d / GRID).quantize(1) * GRID, normalised.
    /// Exact integer arithmetic; returns None for inputs outside the proven-exact range.
    fn grid_fmt(&self, t: &[u8]) -> Option<String> {
        let (gm, ge) = self.grid?;
        let neg = t[0] == b'-';
        let u = if t[0] == b'-' || t[0] == b'+' { &t[1..] } else { t };
        let dot = u.iter().position(|&c| c == b'.')?;
        let (ip, fp) = (&u[..dot], &u[dot + 1..]);
        let mut m: u128 = 0; let mut sig = 0usize; let mut started = false;
        for &c in ip.iter().chain(fp.iter()) {
            let dgt = (c - b'0') as u128;
            if !started && dgt == 0 { continue; }
            started = true; sig += 1;
            if sig > 26 { return None; }
            m = m * 10 + dgt;
        }
        let e = fp.len() as i64;
        let s = ge as i64 - e;
        let (nn, dd): (u128, u128);
        if s >= 0 {
            if s > 10 { return None; }
            nn = m * 10u128.pow(s as u32); dd = gm;
        } else {
            let ns = (-s) as u32;
            if ns > 36 { // m < 1e26 <= dd/2: quotient rounds to 0
                return Some("0".to_string());
            }
            nn = m; dd = gm * 10u128.pow(ns);
        }
        let mut q = nn / dd; let r = nn % dd;
        if 2 * r > dd || (2 * r == dd && q % 2 == 1) { q += 1; }
        let p = q * gm;
        if p == 0 { return Some("0".to_string()); }
        let mut digits = p.to_string();
        let ge = ge as usize;
        let mut out = String::new();
        if ge > 0 {
            if digits.len() < ge + 1 { digits = "0".repeat(ge + 1 - digits.len()) + &digits; }
            let (a, b) = digits.split_at(digits.len() - ge);
            let b = b.trim_end_matches('0');
            let a = if a == "0" { "" } else { a };
            if neg { out.push('-'); }
            out.push_str(a);
            if !b.is_empty() { out.push('.'); out.push_str(b); }
        } else {
            if neg { out.push('-'); }
            out.push_str(&digits);
        }
        Some(out)
    }
}

pub(crate) fn parse_grid(g: &str) -> Option<(u128, u32)> {
    // "0.02" -> (2, 2); only gm in {1,2,5} (exact division) is supported.
    let (ip, fp) = match g.find('.') { Some(p) => (&g[..p], &g[p + 1..]), None => (g, "") };
    if !ip.bytes().chain(fp.bytes()).all(|c| c.is_ascii_digit()) { return None; }
    let fp = fp.trim_end_matches('0');
    let all = format!("{}{}", ip, fp);
    let all = all.trim_start_matches('0');
    if all.is_empty() { return None; }
    let gm: u128 = all.parse().ok()?;
    let mut gm = gm; let mut ge = fp.len() as i64;
    while gm % 10 == 0 { gm /= 10; ge -= 1; }
    if ge < 0 || !matches!(gm, 1 | 2 | 5) { return None; }
    Some((gm, ge as u32))
}

/// tokenize(buf, rnd, grid, slow) -> (status, out, spans, slots)
/// status 0: ok; 1: bail (caller uses parse_page); 2: use the Python fast parser.
#[pyfunction]
#[pyo3(signature = (buf, rnd, grid, slow))]
pub(crate) fn tokenize<'py>(py: Python<'py>, buf: &[u8], rnd: Option<i64>, grid: Option<String>, slow: Bound<'py, PyAny>) -> PyResult<Bound<'py, PyTuple>> {
    let grid_p = match (&rnd, &grid) { (Some(_), Some(g)) => parse_grid(g), _ => None };
    let mut fm = Fmt { py, slow, rnd, grid: grid_p, cache: FxMap::default(), rcache: FxMap::default() };
    let mut ops: FxMap<Vec<u8>, (Bound<'py, PyString>, String, bool)> = FxMap::default();
    let mut out: Vec<Bound<'py, PyAny>> = Vec::with_capacity(buf.len() / 16);
    let spans = PyList::empty(py);
    let slots = PyList::empty(py);
    let n = buf.len();
    let mut pos = 0usize;
    let status = |s: i64, py: Python<'py>| -> PyResult<Bound<'py, PyTuple>> {
        PyTuple::new(py, [s.into_pyobject(py)?.into_any(), py.None().into_bound(py), py.None().into_bound(py), py.None().into_bound(py)])
    };
    let mut nums: Vec<(usize, usize)> = Vec::new();
    let mut idx: usize = 0;
    loop {
        pos = skip_ws(buf, pos);
        if pos >= n { break; }
        // _SIMPLE.match at pos
        nums.clear();
        let mut p = pos;
        let mut op_span: Option<(usize, usize)> = None;
        let mut has_nul = false;
        loop {
            let e = reg_end(buf, p);
            if e == p { break; }
            let tok = &buf[p..e];
            if is_number(tok) {
                if e < n && is_ws(buf[e]) {
                    nums.push((p, e));
                    let w = skip_ws(buf, e);
                    if buf[e..w].contains(&0) { has_nul = true; }
                    p = w; continue;
                }
                break;
            }
            let c = tok[0];
            if c.is_ascii_alphabetic() || c == b'\'' || c == b'"' { op_span = Some((p, e)); }
            break;
        }
        let simple = match op_span { Some((a, b)) => !is_kw(&buf[a..b]) && !is_bail_op(&buf[a..b]), None => false };
        if simple {
            if has_nul { return status(2, py); }
            let (a, b) = op_span.unwrap();
            let opb = &buf[a..b];
            if !ops.contains_key(opb) {
                let s: String = opb.iter().map(|&c| c as char).collect();
                let path = is_path(opcode(opb));
                ops.insert(opb.to_vec(), (PyString::intern(py, &s), s, path));
            }
            let (op_py, op_s, path) = ops.get(opb).unwrap();
            if nums.is_empty() {
                out.push(PyTuple::new(py, [op_py.clone(), op_py.clone()])?.into_any());
            } else {
                let mut line = String::with_capacity(16 * nums.len());
                for &(s, e) in nums.iter() {
                    let t = &buf[s..e];
                    let r = if rnd.is_some() && *path { fm.rnum(t, &mut line)? } else { fm.fnum(t, &mut line)? };
                    match r { Ok(()) => { line.push(' '); } Err(Tk::Bail) => return status(1, py), Err(Tk::Python) => return status(2, py) }
                }
                line.push_str(op_s);
                out.push(PyTuple::new(py, [PyString::new(py, &line), op_py.clone()])?.into_any());
            }
            idx += 1;
            pos = b;
            continue;
        }
        let end = match scan_complex(buf, pos) { Ok(e) => e, Err(Tk::Bail) => return status(1, py), Err(Tk::Python) => return status(2, py) };
        spans.append((pos, end))?;
        slots.append(idx)?;
        out.push(py.None().into_bound(py));
        idx += 1;
        pos = end;
    }
    let out = PyList::new(py, out)?;
    PyTuple::new(py, [0i64.into_pyobject(py)?.into_any(), out.into_any(), spans.into_any(), slots.into_any()])
}

// ---------------------------------------------------------------- drop_noop_clips
pub(crate) fn is_bail_op(t: &[u8]) -> bool { matches!(t, b"BI" | b"ID" | b"EI") }
