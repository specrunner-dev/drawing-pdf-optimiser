//! Linework steps: drop_noop_clips, dots_closepath, cut_points, chunk keys, elide/segments, dash_dots.
use crate::common::*;
use crate::ops::*;
use blake2::digest::{Update, VariableOutput};
use blake2::Blake2bVar;
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use pyo3::types::{PyBytes, PyList, PyString, PyTuple};

/// SETTERS key: SC=0 FC=1 w=2 J=3 j=4 M=5 d=6, or 255 when not a setter.
#[inline] pub(crate) fn setter_key(o: u8) -> u8 {
    match o {
        O_RG | O_G | O_K => 0, O_LRG | O_LG | O_LK => 1, O_W => 2, O_J => 3, O_LJ => 4,
        O_MM => 5, O_D => 6, _ => 255,
    }
}
#[inline] pub(crate) fn is_setter(o: u8) -> bool { setter_key(o) != 255 }
#[inline] pub(crate) fn is_safe_in_flat(o: u8) -> bool {
    is_path(o) || is_setter(o) || matches!(o, O_S | O_LS | O_LF | O_F | O_FS | O_B | O_BS | O_LB | O_LBS | O_N)
}

// ---------------------------------------------------------------- loading (line, op) lists
pub(crate) struct Loaded<'py> {
    items: Vec<Bound<'py, PyAny>>,
    ops: Vec<u8>,
}
pub(crate) fn load<'py>(ins: &Bound<'py, PyList>) -> PyResult<Loaded<'py>> {
    let n = ins.len();
    let mut items = Vec::with_capacity(n);
    let mut ops = Vec::with_capacity(n);
    for it in ins.iter() {
        let t = it.cast::<PyTuple>().map_err(|_| UsePython::new_err("not a tuple"))?;
        if t.len() != 2 { return Err(UsePython::new_err("tuple len")); }
        let op = t.get_item(1)?;
        let ops_ = op.cast::<PyString>().map_err(|_| UsePython::new_err("op not str"))?;
        ops.push(opcode(ops_.to_str()?.as_bytes()));
        items.push(it);
    }
    Ok(Loaded { items, ops })
}
pub(crate) fn line_of(item: &Bound<'_, PyAny>) -> PyResult<PyBackedStr> {
    let t = item.cast::<PyTuple>().map_err(|_| UsePython::new_err("not a tuple"))?;
    t.get_item(0)?.extract::<PyBackedStr>().map_err(|_| UsePython::new_err("line not str"))
}
pub(crate) fn lines_of(l: &Loaded<'_>) -> PyResult<Vec<PyBackedStr>> {
    l.items.iter().map(line_of).collect()
}

#[pyfunction]
pub(crate) fn drop_noop_clips<'py>(py: Python<'py>, ins: Bound<'py, PyList>) -> PyResult<Bound<'py, PyList>> {
    let l = load(&ins)?;
    let n = l.ops.len();
    let out = PyList::empty(py);
    let mut i = 0;
    while i < n {
        if l.ops[i] == O_Q {
            let mut j = i + 1;
            while j < n && is_path(l.ops[j]) { j += 1; }
            if j + 2 < n && j > i + 1 && (l.ops[j] == O_WCLIP || l.ops[j] == O_WCLIPS) && l.ops[j + 1] == O_N && l.ops[j + 2] == O_QQ {
                i = j + 3; continue;
            }
        }
        out.append(&l.items[i])?; i += 1;
    }
    Ok(out)
}

// ---------------------------------------------------------------- dots_closepath
pub(crate) fn strip_last_char(s: &str) -> &str { match s.char_indices().last() { Some((k, _)) => &s[..k], None => s } }
#[pyfunction]
pub(crate) fn dots_closepath<'py>(py: Python<'py>, ins: Bound<'py, PyList>) -> PyResult<Bound<'py, PyList>> {
    let l = load(&ins)?;
    let n = l.ops.len();
    let out = PyList::empty(py);
    let h = PyString::intern(py, "h");
    let mut i = 0;
    while i < n {
        if i + 1 < n && l.ops[i] == O_M && l.ops[i + 1] == O_L && (i + 2 >= n || !is_path(l.ops[i + 2])) {
            let a = line_of(&l.items[i])?; let b = line_of(&l.items[i + 1])?;
            if strip_last_char(&a) == strip_last_char(&b) {
                out.append(&l.items[i])?;
                out.append(PyTuple::new(py, [h.clone(), h.clone()])?)?;
                i += 2; continue;
            }
        }
        out.append(&l.items[i])?; i += 1;
    }
    Ok(out)
}

// ---------------------------------------------------------------- cut_points
pub(crate) fn latin1(s: &str, buf: &mut Vec<u8>) -> PyResult<()> {
    if s.is_ascii() { buf.extend_from_slice(s.as_bytes()); return Ok(()); }
    for ch in s.chars() { let c = ch as u32; if c > 255 { return Err(UsePython::new_err("non latin1")); } buf.push(c as u8); }
    Ok(())
}
#[pyfunction]
pub(crate) fn cut_points(ins: Bound<'_, PyList>, k: u64) -> PyResult<Vec<usize>> {
    let l = load(&ins)?;
    let n = l.ops.len();
    let mut cuts = Vec::new();
    let mut inbt = false; let mut h: u64 = 1;
    let mut tmp = Vec::new();
    for i in 0..n {
        let op = l.ops[i];
        if is_path(op) || matches!(op, O_TJ1 | O_TJ2 | O_QUOTE | O_DQUOTE | O_DO) {
            let line = line_of(&l.items[i])?;
            tmp.clear(); latin1(&line, &mut tmp)?;
            h = crc32fast::hash(&tmp) as u64;
        }
        if op == O_BT { inbt = true; }
        else if op == O_ET { inbt = false; }
        else if op == O_QQ && !inbt && i + 1 < n && h % k == 0 { cuts.push(i + 1); h = 1; }
    }
    Ok(cuts)
}

// ---------------------------------------------------------------- chunk keys (blake2b-160 of joined lines)
#[pyfunction]
pub(crate) fn chunk_keys<'py>(py: Python<'py>, ins: Bound<'py, PyList>, chunks: Vec<(usize, usize)>) -> PyResult<Bound<'py, PyList>> {
    let n = ins.len();
    let mut lines: Vec<PyBackedStr> = Vec::with_capacity(n);
    for it in ins.iter() { lines.push(line_of(&it)?); }
    let out = PyList::empty(py);
    for (s, e) in chunks {
        let mut h = Blake2bVar::new(20).map_err(|_| PyRuntimeError::new_err("blake2"))?;
        for i in s..e.min(n) {
            if i > s { h.update(b"\n"); }
            h.update(lines[i].as_bytes());
        }
        let mut d = [0u8; 20];
        h.finalize_variable(&mut d).map_err(|_| PyRuntimeError::new_err("blake2"))?;
        out.append(PyBytes::new(py, &d))?;
    }
    Ok(out)
}

// ---------------------------------------------------------------- elide + segments
#[derive(Clone, Default)]
pub(crate) struct OMap<'a> { v: Vec<(u8, &'a str)> }
impl<'a> OMap<'a> {
    #[inline] fn get(&self, k: u8) -> Option<&'a str> { self.v.iter().find(|x| x.0 == k).map(|x| x.1) }
    #[inline] fn set(&mut self, k: u8, val: &'a str) {
        if let Some(x) = self.v.iter_mut().find(|x| x.0 == k) { x.1 = val; } else { self.v.push((k, val)); }
    }
    #[inline] fn remove(&mut self, k: u8) { self.v.retain(|x| x.0 != k); }
}
pub(crate) struct ElideState<'a> { des: OMap<'a>, dstack: Vec<OMap<'a>> }

pub(crate) fn elide<'a>(lines: &'a [PyBackedStr], ops: &[u8], st: ElideState<'a>, keep_qq: bool, dash_safe: bool, res: &mut Vec<&'a str>) -> ElideState<'a> {
    let skey = |o: u8| -> u8 { let k = setter_key(o); if dash_safe && k == 6 { 255 } else { k } };
    let safe = |o: u8| -> bool { if dash_safe && o == O_D { false } else { is_safe_in_flat(o) } };
    let ElideState { des: des_in, dstack: dstack_in } = st;
    let mut des = des_in.clone();
    let mut emi: OMap = OMap::default();
    let mut estack: Vec<OMap> = dstack_in.iter().map(|_| OMap::default()).collect();
    let mut dstack = dstack_in;
    let mut pend: Vec<&'a str> = Vec::new();
    fn flush<'a>(des: &OMap<'a>, emi: &mut OMap<'a>, pend: &mut Vec<&'a str>, res: &mut Vec<&'a str>) {
        for &(k, v) in des.v.iter() { if emi.get(k) != Some(v) { res.push(v); emi.set(k, v); } }
        res.extend(pend.drain(..));
    }
    let n = ops.len();
    let mut i = 0;
    while i < n {
        let op = ops[i]; let line: &'a str = &lines[i];
        if op == O_Q {
            let mut j = i + 1; let mut ok = true;
            while j < n && ops[j] != O_QQ { if !safe(ops[j]) { ok = false; break; } j += 1; }
            if ok && j < n {
                let saved = des.clone();
                if keep_qq {
                    let mut end = j;
                    while end - 1 > i && skey(ops[end - 1]) != 255 { end -= 1; }
                    let mut bdes = des.clone(); let mut started = false;
                    for k in (i + 1)..end {
                        let (l2, p2): (&'a str, u8) = (&lines[k], ops[k]);
                        let sk = skey(p2);
                        if sk != 255 { if started { res.push(l2); } else { bdes.set(sk, l2); } continue; }
                        if !started {
                            if !pend.is_empty() { flush(&des, &mut emi, &mut pend, res); }
                            for &(kk, v) in bdes.v.iter() { if emi.get(kk) != Some(v) { res.push(v); emi.set(kk, v); } }
                            res.push("q"); started = true;
                        }
                        res.push(l2);
                    }
                    if started { res.push("Q"); }
                    des = saved; i = j + 1; continue;
                }
                for k in (i + 1)..j {
                    let (l2, p2): (&'a str, u8) = (&lines[k], ops[k]);
                    let sk = skey(p2);
                    if sk != 255 { des.set(sk, l2); }
                    else if is_path(p2) { pend.push(l2); }
                    else { flush(&des, &mut emi, &mut pend, res); res.push(l2); }
                }
                des = saved; i = j + 1; continue;
            }
            flush(&des, &mut emi, &mut pend, res); res.push(line); dstack.push(des.clone()); estack.push(emi.clone()); i += 1; continue;
        }
        if op == O_QQ {
            flush(&des, &mut emi, &mut pend, res); res.push(line);
            if let Some(d) = dstack.pop() { des = d; emi = estack.pop().unwrap_or_default(); }
            i += 1; continue;
        }
        let sk = skey(op);
        if sk != 255 { des.set(sk, line); i += 1; continue; }
        if op == O_COLF || op == O_COLS {
            let key: u8 = if op == O_COLF { 1 } else { 0 };
            des.remove(key);
            flush(&des, &mut emi, &mut pend, res);
            res.push(line);
            emi.remove(key);
            i += 1; continue;
        }
        if op == O_GS {
            for key in [2u8, 3, 4, 5, 6] { des.remove(key); }
            flush(&des, &mut emi, &mut pend, res);
            res.push(line);
            for key in [2u8, 3, 4, 5, 6] { emi.remove(key); }
            i += 1; continue;
        }
        if is_path(op) { pend.push(line); } else { flush(&des, &mut emi, &mut pend, res); res.push(line); }
        i += 1;
    }
    flush(&des, &mut emi, &mut pend, res);
    ElideState { des, dstack }
}

/// _segments_for_page(ins, chunks, unit_lens, elide, keep_qq, dash_safe) -> list[bytes]
#[pyfunction]
pub(crate) fn segments_for_page<'py>(py: Python<'py>, ins: Bound<'py, PyList>, chunks: Vec<(usize, usize)>, unit_lens: Vec<usize>, do_elide: bool, keep_qq: bool, dash_safe: bool) -> PyResult<Bound<'py, PyList>> {
    let l = load(&ins)?;
    let lines = lines_of(&l)?;
    let out = PyList::empty(py);
    let mut st = ElideState { des: OMap::default(), dstack: Vec::new() };
    let mut ci = 0usize;
    let mut res: Vec<&str> = Vec::new();
    let mut bytes: Vec<u8> = Vec::new();
    for &un in unit_lens.iter() {
        if ci + un - 1 >= chunks.len() || un == 0 { return Err(UsePython::new_err("chunk index")); }
        let s = chunks[ci].0; let e = chunks[ci + un - 1].1; ci += un;
        let e = e.min(lines.len()); let s = s.min(e);
        res.clear(); bytes.clear();
        if !do_elide {
            for x in &lines[s..e] { res.push(x); }
        } else {
            st = elide(&lines[s..e], &l.ops[s..e], st, keep_qq, dash_safe, &mut res);
        }
        for (k, x) in res.iter().enumerate() { if k > 0 { bytes.push(b'\n'); } latin1(x, &mut bytes)?; }
        bytes.push(b'\n');
        out.append(PyBytes::new(py, &bytes))?;
    }
    Ok(out)
}

// ---------------------------------------------------------------- dash_dots
pub(crate) fn py_split(s: &str) -> Vec<&str> {
    // str.split() for latin1-range text: Python whitespace below U+0100
    s.split(|c: char| matches!(c, '\t' | '\n' | '\x0b' | '\x0c' | '\r' | '\x1c' | '\x1d' | '\x1e' | '\x1f' | ' ' | '\u{85}' | '\u{a0}'))
        .filter(|x| !x.is_empty()).collect()
}
pub(crate) fn simple_float(t: &str) -> Option<f64> {
    // only canonical [-+]?digits[.digits] forms; anything else goes back to Python float()
    let b = t.as_bytes();
    if b.is_empty() || !b.iter().all(|&c| c.is_ascii_digit() || c == b'.' || c == b'-' || c == b'+') { return None; }
    if !is_number(b) { return None; }
    t.parse::<f64>().ok()
}
pub(crate) fn py_sum(xs: &[f64]) -> f64 {
    // builtins.sum(list_of_floats) in CPython 3.12+: int start 0, then Neumaier compensation
    if xs.is_empty() { return 0.0; }
    let mut f = 0.0f64 + xs[0];
    let mut c = 0.0f64;
    for &x in &xs[1..] {
        let t = f + x;
        if f.abs() >= x.abs() { c += (f - t) + x; } else { c += (x - t) + f; }
        f = t;
    }
    if c != 0.0 && c.is_finite() { f += c; }
    f
}

pub(crate) struct Dot { x: f64, y: f64, pre: Vec<usize>, end: usize }

#[pyfunction]
#[pyo3(signature = (ins, tol=0.005, min_run=6, max_period=8, hypot=None, fmtf=None))]
pub(crate) fn dash_dots<'py>(py: Python<'py>, ins: Bound<'py, PyList>, tol: f64, min_run: usize, max_period: usize, hypot: Option<Bound<'py, PyAny>>, fmtf: Option<Bound<'py, PyAny>>) -> PyResult<Bound<'py, PyList>> {
    let hypot = hypot.ok_or_else(|| UsePython::new_err("hypot"))?;
    let fmtf = fmtf.ok_or_else(|| UsePython::new_err("fmtf"))?;
    let l = load(&ins)?;
    let n = l.ops.len();
    let mut lines: Vec<Option<std::rc::Rc<str>>> = (0..n).map(|_| None).collect();
    let get_line = |k: usize, lines: &mut Vec<Option<std::rc::Rc<str>>>| -> PyResult<std::rc::Rc<str>> {
        if lines[k].is_none() { lines[k] = Some(std::rc::Rc::from(&*line_of(&l.items[k])?)); }
        Ok(lines[k].as_ref().unwrap().clone())
    };
    let ops = &l.ops;
    let full_setter = |o: u8| is_setter(o) && o != O_D;
    let dot_block = |i: usize, lines: &mut Vec<Option<std::rc::Rc<str>>>| -> PyResult<Option<Dot>> {
        if i >= n || ops[i] != O_Q { return Ok(None); }
        let mut j = i + 1; let mut pre = Vec::new();
        while j < n && full_setter(ops[j]) { pre.push(j); j += 1; }
        if j + 2 >= n || ops[j] != O_M || ops[j + 1] != O_L || ops[j + 2] != O_S { return Ok(None); }
        let la = get_line(j, lines)?; let lb = get_line(j + 1, lines)?;
        let a = py_split(&la); let b = py_split(&lb);
        let a2 = &a[..a.len().min(2)]; let b2 = &b[..b.len().min(2)];
        if a2 != b2 { return Ok(None); }
        let mut k = j + 3;
        while k < n && full_setter(ops[k]) { k += 1; }
        if k >= n || ops[k] != O_QQ { return Ok(None); }
        if a.len() < 2 { return Err(UsePython::new_err("short m")); }
        let x = simple_float(a[0]).ok_or_else(|| UsePython::new_err("float"))?;
        let y = simple_float(a[1]).ok_or_else(|| UsePython::new_err("float"))?;
        Ok(Some(Dot { x, y, pre, end: k + 1 }))
    };
    // pre comparison by string value
    let pre_eq = |a: &Vec<usize>, b: &Vec<usize>, lines: &mut Vec<Option<std::rc::Rc<str>>>| -> PyResult<bool> {
        if a.len() != b.len() { return Ok(false); }
        for (x, y) in a.iter().zip(b.iter()) {
            if x == y { continue; }
            let lx = get_line_static(&l, *x, lines)?; let ly = get_line_static(&l, *y, lines)?;
            if *lx != *ly { return Ok(false); }
        }
        Ok(true)
    };
    let out = PyList::empty(py);
    let mut i = 0usize;
    let mk = |py: Python<'py>, a: &str, b: &str| -> PyResult<Bound<'py, PyTuple>> { PyTuple::new(py, [PyString::new(py, a), PyString::new(py, b)]) };
    let f = |v: f64| -> PyResult<String> { fmtf.call1((v,))?.extract::<String>() };
    while i < n {
        let d0 = match dot_block(i, &mut lines)? { Some(d) => d, None => { out.append(&l.items[i])?; i += 1; continue; } };
        let mut pts: Vec<(f64, f64)> = vec![(d0.x, d0.y)];
        let mut ends: Vec<usize> = vec![d0.end];
        let mut j = d0.end;
        macro_rules! more {
            ($limit:expr) => {{
                let limit: usize = $limit;
                let mut r = true;
                while pts.len() < limit {
                    match dot_block(j, &mut lines)? {
                        Some(d) if pre_eq(&d.pre, &d0.pre, &mut lines)? => { pts.push((d.x, d.y)); ends.push(d.end); j = d.end; }
                        _ => { r = false; break; }
                    }
                }
                r
            }};
        }
        more!(min_run);
        let mut best: Option<(usize, Vec<f64>)> = None;
        let mut m = pts.len();
        let (mut x0, mut y0, mut ux, mut uy) = (0.0f64, 0.0f64, 0.0f64, 0.0f64);
        if pts.len() >= min_run {
            x0 = pts[0].0; y0 = pts[0].1;
            let dx = pts[1].0 - x0; let dy = pts[1].1 - y0;
            let ll: f64 = hypot.call1((dx, dy))?.extract()?;
            if ll <= 0.0 { more!(2000); m = pts.len(); }
            if ll > 0.0 {
                ux = dx / ll; uy = dy / ll;
                let mut t: Vec<f64> = vec![0.0]; m = 1; let mut k = 1usize;
                loop {
                    if k >= pts.len() && !more!(std::cmp::min(2000, pts.len() + 1)) { break; }
                    if k >= pts.len() { break; }
                    let (x, y) = pts[k];
                    let tt = (x - x0) * ux + (y - y0) * uy;
                    let off = (-(x - x0)) * uy + (y - y0) * ux;
                    if off.abs() > tol || tt <= t[t.len() - 1] + 1e-6 { break; }
                    t.push(tt); m += 1; k += 1;
                }
                let gaps: Vec<f64> = (0..t.len().saturating_sub(1)).map(|k| t[k + 1] - t[k]).collect();
                for p in 1..=max_period {
                    if gaps.len() < 2 * p { break; }
                    let pat: Vec<f64> = (0..p).map(|k| {
                        let sl: Vec<f64> = gaps.iter().skip(k).step_by(p).copied().collect();
                        py_sum(&sl) / (sl.len() as f64)
                    }).collect();
                    let mut ok = 1usize; let mut pos = 0.0f64;
                    for k in 0..gaps.len() {
                        pos += pat[k % p];
                        if (pos - t[k + 1]).abs() > tol { break; }
                        ok = k + 2;
                    }
                    if ok >= min_run && (best.is_none() || ok > best.as_ref().unwrap().0) { best = Some((ok, pat)); }
                    if let Some(b) = &best { if b.0 == t.len() { break; } }
                }
            }
        }
        if let Some((cnt, pat)) = best {
            if cnt < 1 || cnt > ends.len() { out.append(&l.items[i])?; i += 1; continue; }
            let terms: Vec<f64> = (0..cnt - 1).map(|k| pat[k % pat.len()]).collect();
            let tl = py_sum(&terms);
            let mn = pat.iter().cloned().fold(f64::INFINITY, |a, b| if b < a { b } else { a });
            let ext = 0.05 * mn;
            let x1 = x0 + ux * (tl + ext); let y1 = y0 + uy * (tl + ext);
            out.append(mk(py, "q", "q")?)?;
            for &pk in d0.pre.iter() {
                let ln = get_line_static(&l, pk, &mut lines)?;
                let parts = py_split(&ln);
                let last = parts.last().ok_or_else(|| UsePython::new_err("empty setter"))?;
                out.append(mk(py, &ln, last)?)?;
            }
            let mut dl = String::from("[");
            for (k, g) in pat.iter().enumerate() { if k > 0 { dl.push(' '); } dl.push_str("0 "); dl.push_str(&f(*g)?); }
            dl.push_str("] 0 d");
            out.append(mk(py, &dl, "d")?)?;
            out.append(mk(py, &format!("{} {} m", f(x0)?, f(y0)?), "m")?)?;
            out.append(mk(py, &format!("{} {} l", f(x1)?, f(y1)?), "l")?)?;
            out.append(mk(py, "S", "S")?)?;
            out.append(mk(py, "Q", "Q")?)?;
            i = ends[cnt - 1]; continue;
        }
        let skip = if pts.len() < min_run { pts.len() } else { std::cmp::max(1, m as i64 - 1) as usize };
        if skip < 1 || skip > ends.len() { out.append(&l.items[i])?; i += 1; continue; }
        let stop = ends[skip - 1];
        for k in i..stop { out.append(&l.items[k])?; }
        i = stop;
    }
    Ok(out)
}
pub(crate) fn get_line_static(l: &Loaded<'_>, k: usize, lines: &mut Vec<Option<std::rc::Rc<str>>>) -> PyResult<std::rc::Rc<str>> {
    if lines[k].is_none() { lines[k] = Some(std::rc::Rc::from(&*line_of(&l.items[k])?)); }
    Ok(lines[k].as_ref().unwrap().clone())
}
