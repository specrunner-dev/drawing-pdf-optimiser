//! PDF content operator codes shared by the parse step and the linework steps.

// ---------------------------------------------------------------- op codes
pub(crate) const O_OTHER: u8 = 0;
pub(crate) const O_Q: u8 = 1; // q
pub(crate) const O_QQ: u8 = 2; // Q
pub(crate) const O_M: u8 = 3;
pub(crate) const O_L: u8 = 4;
pub(crate) const O_C: u8 = 5;
pub(crate) const O_V: u8 = 6;
pub(crate) const O_Y: u8 = 7;
pub(crate) const O_RE: u8 = 8;
pub(crate) const O_H: u8 = 9;
pub(crate) const O_N: u8 = 12;
pub(crate) const O_S: u8 = 13;
pub(crate) const O_LS: u8 = 14;
pub(crate) const O_LF: u8 = 15;
pub(crate) const O_F: u8 = 16;
pub(crate) const O_FS: u8 = 17;
pub(crate) const O_B: u8 = 18;
pub(crate) const O_BS: u8 = 19;
pub(crate) const O_LB: u8 = 20;
pub(crate) const O_LBS: u8 = 21;
pub(crate) const O_RG: u8 = 22;
pub(crate) const O_G: u8 = 23;
pub(crate) const O_K: u8 = 24;
pub(crate) const O_LRG: u8 = 25;
pub(crate) const O_LG: u8 = 26;
pub(crate) const O_LK: u8 = 27;
pub(crate) const O_W: u8 = 28;
pub(crate) const O_J: u8 = 29;
pub(crate) const O_LJ: u8 = 30;
pub(crate) const O_MM: u8 = 31;
pub(crate) const O_D: u8 = 32;
pub(crate) const O_BT: u8 = 33;
pub(crate) const O_ET: u8 = 34;
pub(crate) const O_TJ1: u8 = 35;
pub(crate) const O_TJ2: u8 = 36;
pub(crate) const O_QUOTE: u8 = 37;
pub(crate) const O_DQUOTE: u8 = 38;
pub(crate) const O_DO: u8 = 39;
pub(crate) const O_COLF: u8 = 40;
pub(crate) const O_COLS: u8 = 41;
pub(crate) const O_GS: u8 = 42;
pub(crate) const O_WCLIP: u8 = 10;
pub(crate) const O_WCLIPS: u8 = 11;

pub(crate) fn opcode(s: &[u8]) -> u8 {
    match s {
        b"q" => O_Q, b"Q" => O_QQ, b"m" => O_M, b"l" => O_L, b"c" => O_C, b"v" => O_V,
        b"y" => O_Y, b"re" => O_RE, b"h" => O_H, b"W" => O_WCLIP, b"W*" => O_WCLIPS,
        b"n" => O_N, b"S" => O_S, b"s" => O_LS, b"f" => O_LF, b"F" => O_F, b"f*" => O_FS,
        b"B" => O_B, b"B*" => O_BS, b"b" => O_LB, b"b*" => O_LBS, b"RG" => O_RG, b"G" => O_G,
        b"K" => O_K, b"rg" => O_LRG, b"g" => O_LG, b"k" => O_LK, b"w" => O_W, b"J" => O_J,
        b"j" => O_LJ, b"M" => O_MM, b"d" => O_D, b"BT" => O_BT, b"ET" => O_ET,
        b"Tj" => O_TJ1, b"TJ" => O_TJ2, b"'" => O_QUOTE, b"\"" => O_DQUOTE, b"Do" => O_DO,
        b"cs" | b"sc" | b"scn" => O_COLF, b"CS" | b"SC" | b"SCN" => O_COLS, b"gs" => O_GS,
        _ => O_OTHER,
    }
}
#[inline] pub(crate) fn is_path(o: u8) -> bool { (O_M..=O_H).contains(&o) }
