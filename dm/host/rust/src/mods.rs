//! A mod's patch files (.pchtxt, IPS, IPS32), which hle_mods.c applies to a module as it loads: their records, the build ID a file names, and the
//! checks that refuse a patch the running image cannot take. The files are the player's downloads: nothing in them is trusted. Safe code only:
//! mods_ffi.rs turns the C's raw pointers into slices.

use core::ffi::CStr;

/// A patch file's offsets count from the uncompressed NSO's header
const NSO_HEADER: u64 = 0x100;

fn hex_pair(hi: u8, lo: u8) -> Option<u8> {
    let digit = |c: u8| char::from(c).to_digit(16);
    Some((digit(hi)? << 4 | digit(lo)?) as u8)
}

/// Blanks cut from the front, blanks and line ends from the back
const fn trim(mut s: &[u8]) -> &[u8] {
    while let [b' ' | b'\t', rest @ ..] = s {
        s = rest;
    }
    while let [rest @ .., b'\n' | b'\r' | b' ' | b'\t'] = s {
        s = rest;
    }
    s
}

fn starts_ci(s: &[u8], prefix: &[u8]) -> bool {
    s.get(..prefix.len()).is_some_and(|head| head.eq_ignore_ascii_case(prefix))
}

/// libc's `strtoull(s, NULL, 0)` in the C locale, which mods rely on for `offset_shift`: a sign, 0x and 0 prefixes, the value at the first
/// byte that is no digit, `u64::MAX` past 64 bits, and a minus sign that negates modulo 2^64
fn strtoull0(mut s: &[u8]) -> u64 {
    while let [b' ' | 0x09..=0x0D, rest @ ..] = s {
        s = rest;
    }
    let negative = s.first() == Some(&b'-');
    if let [b'-' | b'+', rest @ ..] = s {
        s = rest;
    }
    let base = match s {
        [b'0', b'x' | b'X', digit, ..] if digit.is_ascii_hexdigit() => {
            s = &s[2..];
            16
        }
        [b'0', ..] => 8,
        _ => 10,
    };
    let (mut acc, mut any, mut overflow) = (0u64, false, false);
    for digit in s.iter().map_while(|&c| char::from(c).to_digit(base)) {
        any = true;
        match acc.checked_mul(u64::from(base)).and_then(|v| v.checked_add(u64::from(digit))) {
            Some(v) if !overflow => acc = v,
            _ => overflow = true,
        }
    }
    match (overflow, any && negative) {
        (true, _) => u64::MAX,
        (false, true) => acc.wrapping_neg(),
        (false, false) => acc,
    }
}

/// A record's bytes as its file spells them, decoded one at a time
#[derive(Clone, Debug, PartialEq)]
enum Payload<'a> {
    Bytes(&'a [u8]),
    /// IPS run-length record: the byte, and how many are left
    Fill(u8, usize),
    /// .pchtxt hex pairs, up to the first byte that is not one
    Hex(&'a [u8]),
    /// .pchtxt string, after its opening quote
    Quoted(&'a [u8]),
}

impl Iterator for Payload<'_> {
    type Item = u8;

    fn next(&mut self) -> Option<u8> {
        match self {
            Self::Bytes(b) => {
                let (&first, rest) = b.split_first()?;
                *b = rest;
                Some(first)
            }
            Self::Fill(byte, left) => {
                *left = left.checked_sub(1)?;
                Some(*byte)
            }
            Self::Hex(s) => {
                let (&[hi, lo], rest) = s.split_first_chunk::<2>()?;
                let byte = hex_pair(hi, lo);
                *s = if byte.is_some() { rest } else { &[] };
                byte
            }
            Self::Quoted(s) => next_quoted(s),
        }
    }
}

/// The string ends at a quote. `\x` without two hex digits gives no byte; a backslash before any other byte gives that byte
fn next_quoted(s: &mut &[u8]) -> Option<u8> {
    loop {
        let (&c, rest) = match s.split_first() {
            Some((b'"', _)) | None => {
                *s = &[];
                return None;
            }
            Some(split) => split,
        };
        let Some((&escaped, after)) = rest.split_first().filter(|_| c == b'\\') else {
            *s = rest;
            return Some(c);
        };
        *s = after;
        return Some(match escaped {
            b'n' => b'\n',
            b'r' => b'\r',
            b't' => b'\t',
            b'a' => 0x07,
            b'b' => 0x08,
            b'f' => 0x0C,
            b'v' => 0x0B,
            b'0' => 0,
            b'x' => {
                let Some((byte, tail)) = after.split_first_chunk::<2>().and_then(|(&[hi, lo], tail)| Some((hex_pair(hi, lo)?, tail))) else { continue };
                *s = tail;
                byte
            }
            other => other,
        });
    }
}

#[derive(Debug, PartialEq)]
struct Rec<'a> {
    off: u64,
    payload: Payload<'a>,
}

#[derive(PartialEq)]
enum End {
    Open,
    Whole,
    Cut,
}

/// "PATCH" with 3-byte offsets and "EOF", or "IPS32" with 4-byte offsets and "EEOF". A record: the offset, a 16-bit length and that many bytes; or
/// length 0, a 16-bit count and the byte to repeat. Big-endian
struct Ips<'a> {
    rest: &'a [u8],
    wide: bool,
    end: End,
}

impl<'a> Ips<'a> {
    fn new(file: &'a [u8]) -> Option<Self> {
        let (wide, rest) = match file.strip_prefix(b"IPS32") {
            Some(rest) => (true, rest),
            None => (false, file.strip_prefix(b"PATCH")?),
        };
        Some(Self { rest, wide, end: End::Open })
    }
}

impl<'a> Iterator for Ips<'a> {
    type Item = Rec<'a>;

    fn next(&mut self) -> Option<Rec<'a>> {
        let (width, marker): (usize, &[u8]) = if self.wide { (4, b"EEOF") } else { (3, b"EOF") };
        if self.end != End::Open {
            return None;
        }
        // an offset that spells the marker ends the file: the format's own ambiguity
        if self.rest.starts_with(marker) {
            self.end = End::Whole;
            return None;
        }
        self.end = End::Cut; // unless the record is all there
        let (head, body) = self.rest.split_at_checked(width + 2)?;
        let off = head[..width].iter().fold(0, |acc, &b| acc << 8 | u64::from(b));
        let len = usize::from(u16::from_be_bytes([head[width], head[width + 1]]));
        let (payload, rest) = if len != 0 {
            let (bytes, rest) = body.split_at_checked(len)?;
            (Payload::Bytes(bytes), rest)
        } else {
            let (&[hi, lo, byte], rest) = body.split_first_chunk::<3>()?;
            (Payload::Fill(byte, usize::from(u16::from_be_bytes([hi, lo]))), rest)
        };
        (self.rest, self.end) = (rest, End::Open);
        Some(Rec { off, payload })
    }
}

/// IPSwitch's text: `@` directives, and patch lines of 8 hex digits, a blank and the bytes as hex pairs or a quoted string. Anything else is a
/// comment. The text ends at a NUL, as the C string it was
struct Pchtxt<'a> {
    rest: Option<&'a [u8]>,
    shift: u64,
    enabled: bool,
    little: bool,
}

impl<'a> Pchtxt<'a> {
    fn new(file: &'a [u8]) -> Self {
        let text = file.split(|&c| c == 0).next().unwrap_or(file);
        Self { rest: Some(text), shift: 0, enabled: true, little: false }
    }

    /// Directives match by their first letters, without case
    fn directive(&mut self, s: &[u8]) {
        if starts_ci(s, b"@stop") {
            self.rest = None;
        } else if starts_ci(s, b"@enabled") {
            self.enabled = true;
        } else if starts_ci(s, b"@disabled") {
            self.enabled = false;
        } else if starts_ci(s, b"@little-endian") {
            self.little = true;
        } else if starts_ci(s, b"@big-endian") {
            self.little = false;
        } else if starts_ci(s, b"@flag") {
            let flag = trim(&s[5..]);
            if starts_ci(flag, b"offset_shift") {
                self.shift = strtoull0(&flag[12..]);
            }
        }
    }

    fn patch(&self, s: &'a [u8]) -> Option<Rec<'a>> {
        let (digits, value) = s.split_first_chunk::<8>()?;
        if !self.enabled || !matches!(value.first(), Some(b' ' | b'\t')) {
            return None;
        }
        let mut off = 0;
        for &c in digits {
            off = off << 4 | char::from(c).to_digit(16)?;
        }
        if self.little {
            off = off.swap_bytes();
        }
        let payload = match trim(value) {
            [b'"', string @ ..] => Payload::Quoted(string),
            hex => Payload::Hex(hex),
        };
        // the shift is any 64-bit value and the sum wraps, as the C's: Image::refusal takes any offset
        Some(Rec { off: u64::from(off).wrapping_add(self.shift), payload })
    }
}

impl<'a> Iterator for Pchtxt<'a> {
    type Item = Rec<'a>;

    fn next(&mut self) -> Option<Rec<'a>> {
        while let Some(text) = self.rest {
            let (line, rest) = match text.iter().position(|&c| c == b'\n') {
                Some(end) => (&text[..end], Some(&text[end + 1..])),
                None => (text, None),
            };
            self.rest = rest;
            let s = trim(line);
            if s.first() == Some(&b'@') {
                self.directive(s);
            } else if let Some(rec) = self.patch(s) {
                return Some(rec);
            }
        }
        None
    }
}

/// A record as hle_mods.c keeps it (mods_rs.h dm_mods_rec): `off` as the file gives it, the bytes at data[at..at + len); with `fill`, the one
/// byte at data[at], `len` times
#[repr(C)]
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub(crate) struct RecOut {
    pub(crate) off: u64,
    pub(crate) len: u64,
    pub(crate) at: u64,
    pub(crate) fill: u64,
}
const _: () = assert!(size_of::<RecOut>() == 32); // mods_rs.h asserts the same

/// What a patch file holds: how many records with at least one byte, and the bytes kept for all of them
#[derive(Debug, PartialEq)]
pub(crate) struct Parsed {
    pub(crate) recs: usize,
    pub(crate) bytes: u64,
}

/// A record's bytes until they are written. An IPS run-length record stays its byte and count: 9 bytes of a file stand for up to 65,535
/// (docs/reference/services.md#an-ips-file-of-run-length-records-asked-for-thousands-of-times-its-size)
#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) enum Patch<'a> {
    Bytes(&'a [u8]),
    Fill(u8, usize),
}

impl Patch<'_> {
    const fn len(self) -> usize {
        match self {
            Self::Bytes(b) => b.len(),
            Self::Fill(_, n) => n,
        }
    }

    fn get(self, i: usize) -> Option<u8> {
        match self {
            Self::Bytes(b) => b.get(i).copied(),
            Self::Fill(byte, n) => (i < n).then_some(byte),
        }
    }
}

impl<'a, T: AsRef<[u8]> + ?Sized> From<&'a T> for Patch<'a> {
    fn from(bytes: &'a T) -> Self {
        Self::Bytes(bytes.as_ref())
    }
}

/// Counts a patch file's records and writes those that fit, whole, into `recs` and `data`, in the file's order; a run-length record keeps one
/// byte. None: an IPS file without its magic or its end marker, or cut inside a record.
pub(crate) fn parse(ips: bool, file: &[u8], recs: &mut [RecOut], data: &mut [u8]) -> Option<Parsed> {
    let mut found = Parsed { recs: 0, bytes: 0 };
    let mut keep = |rec: Rec<'_>| {
        let (len, kept, fill) = match rec.payload {
            Payload::Fill(_, n) => (n, n.min(1), true),
            ref bytes => {
                let n = bytes.clone().count();
                (n, n, false)
            }
        };
        if len == 0 {
            return;
        }
        let room = usize::try_from(found.bytes).ok().and_then(|at| data.get_mut(at..)?.get_mut(..kept));
        if let (Some(slot), Some(room)) = (recs.get_mut(found.recs), room) {
            *slot = RecOut { off: rec.off, len: len as u64, at: found.bytes, fill: u64::from(fill) };
            room.iter_mut().zip(rec.payload).for_each(|(to, byte)| *to = byte);
        }
        found.recs += 1;
        found.bytes += kept as u64;
    };
    if ips {
        let mut records = Ips::new(file)?;
        records.by_ref().for_each(&mut keep);
        if records.end != End::Whole {
            return None;
        }
    } else {
        Pchtxt::new(file).for_each(&mut keep);
    }
    Some(found)
}

/// Why a patch cannot be made in the running image; the text ends hle_mods.c's red line and DM_MODS_CHECK's rows, which dm/tools/mods_rewrite.py reads
#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) enum Refusal {
    Header,
    Outside,
    NoChangedList,
    Moved,
    Svc,
    SysReg,
    Exclusive,
    SpByRegister,
    SpByImmediate,
    X18,
}

impl Refusal {
    pub(crate) const fn text(self) -> &'static CStr {
        match self {
            Self::Header => c"lies in the NSO header",
            Self::Outside => c"lies outside the module's image",
            Self::NoChangedList => c"is code, and the module has no changed-words list of its build beside it (rewrite it with dm/tools/patch_nso.py)",
            Self::Moved => c"replaces an instruction the rewriter already moved out of line",
            Self::Svc => c"is an svc",
            Self::SysReg => c"reads or writes a thread or timer system register",
            Self::Exclusive => c"is an exclusive load or store",
            Self::SpByRegister => c"moves sp by a register (sub sp, sp, xN)",
            Self::SpByImmediate => c"moves sp by an immediate that is not a multiple of 16",
            Self::X18 => c"uses x18, which Apple's kernel owns",
        }
    }

    /// No rewrite of the module makes the patch possible
    pub(crate) const fn is_final(self) -> bool {
        matches!(self, Self::Header | Self::Outside)
    }
}

const fn x18_if(uses: bool) -> Option<Refusal> {
    if uses { Some(Refusal::X18) } else { None }
}

/// An instruction the rewriter replaces would run against Apple's kernel as written. FP / SIMD registers share the field: v18 is not x18
const fn needs_rewriter(w: u32) -> Option<Refusal> {
    let (rd, rn, rt2, rm) = (w & 31, (w >> 5) & 31, (w >> 10) & 31, (w >> 16) & 31);
    if w & 0xFFE0_001F == 0xD400_0001 {
        return Some(Refusal::Svc);
    }
    if w & 0xFFD8_0000 == 0xD518_0000 && (w >> 16) & 7 == 3 && matches!((w >> 12) & 15, 13 | 14) {
        return Some(Refusal::SysReg);
    }
    if w & 0x3F80_0000 == 0x0800_0000 {
        return Some(Refusal::Exclusive);
    }
    if w & 0xFFE0_0000 == 0xCB20_0000 && rd == 31 && rn == 31 {
        return Some(Refusal::SpByRegister);
    }
    if w & 0xBF80_0000 == 0x9100_0000 && rd == 31 && rn == 31 && (w >> 22) & 1 == 0 && !((w >> 10) & 0xFFF).is_multiple_of(16) {
        return Some(Refusal::SpByImmediate);
    }
    match (w >> 25) & 15 {
        // data processing, immediate
        8 | 9 => {
            let op = (w >> 23) & 7;
            x18_if(rd == 18 || (op >= 2 && op != 5 && rn == 18) || (op == 7 && rm == 18))
        }
        // branches and system
        10 | 11 => {
            if w & 0x7E00_0000 == 0x3400_0000 || w & 0x7E00_0000 == 0x3600_0000 || w & 0xFFC0_0000 == 0xD500_0000 {
                x18_if(rd == 18)
            } else if w & 0xFE00_0000 == 0xD600_0000 {
                x18_if(rn == 18 || rd == 18)
            } else {
                None
            }
        }
        // loads and stores
        4 | 6 | 12 | 14 => {
            let vec = (w >> 26) & 1 == 1;
            let literal = w & 0x3B00_0000 == 0x1800_0000;
            let pair = w & 0x3A00_0000 == 0x2800_0000;
            let single = w & 0x3A00_0000 == 0x3800_0000;
            let excl = w & 0x3F00_0000 == 0x0800_0000;
            let simd_struct = w & 0xBE00_0000 == 0x0C00_0000;
            let prefetch = w & 0xFFC0_0000 == 0xF980_0000 || w & 0xFFE0_0C00 == 0xF8A0_0800 || w & 0xFFE0_0C00 == 0xF880_0000 || w & 0xFF00_0000 == 0xD800_0000;
            let register_offset = single && (w >> 24) & 1 == 0 && (w >> 21) & 1 == 1 && (w >> 10) & 1 == 0;
            x18_if(
                (!literal && rn == 18)
                    || (!vec && !prefetch && rd == 18)
                    || ((excl || (pair && !vec)) && rt2 == 18)
                    || (excl && rm == 18)
                    || (register_offset && rm == 18)
                    || (simd_struct && (w >> 23) & 1 == 1 && rm == 18),
            )
        }
        // data processing, register
        5 | 13 => {
            let ccmp = w & 0x1FE0_0000 == 0x1A40_0000;
            let three = w & 0x1F00_0000 == 0x1B00_0000;
            x18_if(rn == 18 || (!ccmp && rd == 18) || (!(ccmp && (w >> 11) & 1 == 1) && rm == 18) || (three && rt2 == 18))
        }
        // FP and SIMD: only a move to or from a general register names one
        7 | 15 => {
            let to_from_int = w & 0x5F00_0000 == 0x1E00_0000 && (w & 0x0020_0000 == 0 || w & 0x0000_FC00 == 0);
            let simd_copy = w & 0x9FE0_8400 == 0x0E00_0400;
            x18_if((to_from_int || simd_copy) && (rd == 18 || rn == 18))
        }
        _ => None,
    }
}

/// Size in bytes of one load-time x18 trampoline (7 AArch64 words).
pub(crate) const X18_TRAMP_BYTES: u64 = 28;

fn branch_b(from: u64, to: u64) -> Option<u32> {
    if !from.is_multiple_of(4) || !to.is_multiple_of(4) {
        return None;
    }
    let delta = i128::from(to) - i128::from(from);
    if !(-(1i128 << 27)..(1i128 << 27)).contains(&delta) {
        return None;
    }
    Some(0x1400_0000 | (((delta >> 2) as u32) & 0x03FF_FFFF))
}

/// Rewrites a 64-bit load/store saving or restoring x18 (signed-offset stp/ldp or unsigned-offset str/ldr, rn != 18)
/// into a 7-word trampoline at `tramp` backed by the thread's K18 slot (`tpidrro_el0 + k18_off`).
fn x18_trampoline(w: u32, at: u64, tramp: u64, tramp_end: u64, k18_off: u32) -> Option<(u32, [u32; 7])> {
    if k18_off == 0 || !k18_off.is_multiple_of(8) || k18_off / 8 >= 4096 {
        return None;
    }
    if !tramp.is_multiple_of(4) || tramp_end.checked_sub(tramp).is_none_or(|avail| avail < X18_TRAMP_BYTES) {
        return None;
    }
    let (rt, rn) = (w & 31, (w >> 5) & 31);
    if rn == 18 {
        return None;
    }
    let (is_load, pair, rt2) = match w & 0xFFC0_0000 {
        0xA900_0000 | 0xA940_0000 => {
            let is_load = (w & 0x0040_0000) != 0;
            let rt2 = (w >> 10) & 31;
            let imm7 = ((w >> 15) & 0x7F) as i32;
            let imm7 = if imm7 >= 64 { imm7 - 128 } else { imm7 };
            // Negative [sp, #imm] would overlap the red-zone scratch save at [sp, #-16]; ldp x18, x18 is UNPREDICTABLE.
            if (rt != 18 && rt2 != 18) || (is_load && rt == 18 && rt2 == 18) || (rn == 31 && imm7 < 0) {
                return None;
            }
            (is_load, true, rt2)
        }
        0xF900_0000 | 0xF940_0000 => {
            if rt != 18 {
                return None;
            }
            ((w & 0x0040_0000) != 0, false, 31)
        }
        _ => return None,
    };
    let mut free = (0u32..16).filter(|&r| r != rn && r != rt && (!pair || r != rt2));
    let (s, t) = (free.next()?, free.next()?);
    let mut sub = w;
    if rt == 18 {
        sub = (sub & !31) | s;
    }
    if pair && rt2 == 18 {
        sub = (sub & !(31 << 10)) | (s << 10);
    }
    let b_to = branch_b(at, tramp)?;
    let b_back = branch_b(tramp.checked_add(24)?, at.checked_add(4)?)?;
    let stp_save = 0xA900_0000 | (0x7E << 15) | (t << 10) | (31 << 5) | s; // stp xS, xT, [sp, #-16]
    let mrs_tlr = 0xD53B_D060 | t; // mrs xT, tpidrro_el0
    let and_align = 0x927D_F000 | (t << 5) | t; // and xT, xT, #~7
    let k18_imm12 = k18_off / 8;
    let ldr_k18 = 0xF940_0000 | (k18_imm12 << 10) | (t << 5) | s;
    let str_k18 = 0xF900_0000 | (k18_imm12 << 10) | (t << 5) | s;
    let ldp_rest = 0xA940_0000 | (0x7E << 15) | (t << 10) | (31 << 5) | s; // ldp xS, xT, [sp, #-16]
    let code = if is_load {
        [stp_save, mrs_tlr, and_align, sub, str_k18, ldp_rest, b_back]
    } else {
        [stp_save, mrs_tlr, and_align, ldr_k18, sub, ldp_rest, b_back]
    };
    Some((b_to, code))
}

/// A module's image up to its key page, as the rewriter wrote it
pub(crate) struct Image<'a> {
    pub(crate) bytes: &'a [u8],
    pub(crate) text_end: u64,
    pub(crate) ro_off: u64,
    /// <name>.changed.tsv: offset and length of each run of words the rewriter changed, in order
    pub(crate) changed: &'a [[u32; 2]],
    /// The list is of the module's build
    pub(crate) changed_ok: bool,
    /// Byte offset of the K18 thread slot from tpidrro_el0 (0 = no load-time x18 trampolines)
    pub(crate) k18_off: u32,
}

impl Image<'_> {
    fn changed_hit(&self, off: u64, len: u64) -> bool {
        // the C's bisection step for step, not partition_point: a list that is out of order gets the answer it always got
        let (mut lo, mut hi) = (0, self.changed.len());
        while lo < hi {
            let mid = (lo + hi) / 2;
            if u64::from(self.changed[mid][0]) + u64::from(self.changed[mid][1]) <= off {
                lo = mid + 1;
            } else {
                hi = mid;
            }
        }
        self.changed.get(lo).is_some_and(|run| u64::from(run[0]) < off.saturating_add(len))
    }

    /// The reason a patch of `data` at the file's offset `rec_off` is refused, and the image offset it is about
    #[cfg(test)]
    pub(crate) fn refusal<'p>(&self, rec_off: u64, data: impl Into<Patch<'p>>) -> Option<(Refusal, u64)> {
        self.refusal_with_tramp(rec_off, data, None)
    }

    /// Like `refusal`, advancing `tramp` for each x18 load/store that can move into the module's trampoline tail
    pub(crate) fn refusal_with_tramp<'p>(&self, rec_off: u64, data: impl Into<Patch<'p>>, mut tramp: Option<(&mut u64, u64)>) -> Option<(Refusal, u64)> {
        let data = data.into();
        let Some(off) = rec_off.checked_sub(NSO_HEADER) else {
            return Some((Refusal::Header, rec_off));
        };
        let (len, image_len) = (data.len() as u64, self.bytes.len() as u64);
        // a .pchtxt's offset_shift makes off any 64-bit value: no sum before this check
        // (docs/reference/services.md#a-pchtxts-offset_shift-wrote-a-patch-before-the-modules-image)
        if off > image_len || len > image_len - off {
            return Some((Refusal::Outside, off));
        }
        let end = off + len;
        // a patch may write the padding up to the read-only data (a code cave), sealed with the text and never rewritten
        let code_end = self.ro_off.max(self.text_end);
        if off >= code_end {
            return None;
        }
        if off < self.text_end && !self.changed_ok {
            return Some((Refusal::NoChangedList, off));
        }
        let text_end = end.min(self.text_end);
        if off < text_end && self.changed_hit(off, text_end - off) {
            return Some((Refusal::Moved, off));
        }
        let mut at = off - off % 4;
        while at < end.min(code_end) {
            let Some(&was) = usize::try_from(at).ok().and_then(|a| self.bytes.get(a..)?.first_chunk::<4>()) else {
                return Some((Refusal::Outside, at)); // an image that ends inside the word
            };
            let mut now = was;
            for (addr, byte) in (at..).zip(&mut now) {
                if let Some(patched) = addr.checked_sub(off).and_then(|i| data.get(usize::try_from(i).ok()?)) {
                    *byte = patched;
                }
            }
            let word = u32::from_le_bytes(now);
            if now != was
                && let Some(why) = needs_rewriter(word)
            {
                if why == Refusal::X18
                    && let Some((cur, end_)) = tramp.as_mut()
                    && x18_trampoline(word, at, **cur, *end_, self.k18_off).is_some()
                {
                    **cur += X18_TRAMP_BYTES;
                } else {
                    return Some((why, at));
                }
            }
            at += 4;
        }
        None
    }
}

/// Writes a patch; false, with nothing written, unless it lies in the image
pub(crate) fn apply<'p>(image: &mut [u8], rec_off: u64, data: impl Into<Patch<'p>>) -> bool {
    let data = data.into();
    let target = rec_off.checked_sub(NSO_HEADER).and_then(|off| usize::try_from(off).ok()).and_then(|off| image.get_mut(off..)?.get_mut(..data.len()));
    target
        .map(|slot| match data {
            Patch::Bytes(bytes) => slot.copy_from_slice(bytes),
            Patch::Fill(byte, _) => slot.fill(byte),
        })
        .is_some()
}

/// Rewrites every rewritable x18 load/store word touched by a record in `[0, code_end)` to branch into `tramp_off..tramp_end`.
pub(crate) fn rewrite_x18(image: &mut [u8], code_end: u64, rec_off: u64, rec_len: u64, k18_off: u32, tramp_off: &mut u64, tramp_end: u64) -> Option<usize> {
    let off = rec_off.checked_sub(NSO_HEADER)?;
    let end = off.checked_add(rec_len)?;
    if off >= code_end {
        return Some(0);
    }
    let mut at = off - off % 4;
    let limit = end.min(code_end);
    let mut count = 0usize;
    while at < limit {
        let a = usize::try_from(at).ok()?;
        let word = u32::from_le_bytes(*image.get(a..)?.first_chunk::<4>()?);
        if needs_rewriter(word) == Some(Refusal::X18) {
            let (b_to, code) = x18_trampoline(word, at, *tramp_off, tramp_end, k18_off)?;
            let t = usize::try_from(*tramp_off).ok()?;
            let dst = image.get_mut(t..)?.get_mut(..X18_TRAMP_BYTES as usize)?;
            for (chunk, insn) in dst.chunks_exact_mut(4).zip(code) {
                chunk.copy_from_slice(&insn.to_le_bytes());
            }
            image.get_mut(a..a + 4)?.copy_from_slice(&b_to.to_le_bytes());
            *tramp_off += X18_TRAMP_BYTES;
            count += 1;
        }
        at += 4;
    }
    Some(count)
}

/// A patch file names its build with the trailing zeros cut or all 32 bytes; the loader keeps 16
pub(crate) fn bid_matches(id: &[u8], build: &[u8]) -> bool {
    id.len() >= 8 && build.len() == 32 && build.iter().enumerate().all(|(k, b)| id.get(k).unwrap_or(&b'0').eq_ignore_ascii_case(b))
}

#[cfg(test)]
mod tests {
    use super::*;

    const MOV: [u8; 4] = [0xE0, 0x03, 0x01, 0xAA];
    const NOP: [u8; 4] = [0x1F, 0x20, 0x03, 0xD5];
    const X18: [u8; 4] = [0xF2, 0x03, 0x00, 0xAA];

    /// (offset, bytes) of every record, a run-length record's repeated; None for an IPS file that is not whole
    fn records(ips: bool, file: &[u8]) -> Option<Vec<(u64, Vec<u8>)>> {
        let need = parse(ips, file, &mut [], &mut [])?;
        let (mut recs, mut data) = (vec![RecOut::default(); need.recs], vec![0xEE; need.bytes as usize]);
        assert_eq!(parse(ips, file, &mut recs, &mut data), Some(need));
        let mut next = 0;
        let out = recs.iter().map(|r| {
            assert!(r.at == next && r.len > 0 && r.fill <= 1, "the bytes follow each other");
            next += if r.fill == 1 { 1 } else { r.len };
            let kept = &data[r.at as usize..next as usize];
            (r.off, if r.fill == 1 { vec![kept[0]; r.len as usize] } else { kept.to_vec() })
        });
        Some(out.collect())
    }

    fn pchtxt(text: &[u8]) -> Vec<(u64, Vec<u8>)> {
        records(false, text).unwrap()
    }

    #[test]
    fn strtoull_follows_libc() {
        let cases: [(&[u8], u64); 20] = [
            (b"", 0),
            (b"abc", 0),
            (b"256", 256),
            (b"\t12", 12),
            (b"\x0b\x0c 7", 7),
            (b"+0x10", 16),
            (b"0X1f", 31),
            (b"0x1g", 1),
            (b"0x 5", 0),
            (b"017", 15),
            (b"08", 0),
            (b"0b11", 0),
            (b"- 5", 0),
            (b"--5", 0),
            (b"1 2", 1),
            (b"-1", u64::MAX),
            (b"0x7FFFFFFFFFFFFFFF", i64::MAX as u64),
            (b"18446744073709551615", u64::MAX),
            (b"18446744073709551616", u64::MAX),
            (b"-99999999999999999999999", u64::MAX),
        ];
        for (text, want) in cases {
            assert_eq!(strtoull0(text), want, "{:?}", core::str::from_utf8(text));
        }
    }

    #[test]
    fn trim_and_prefixes() {
        assert_eq!(trim(b" \t "), b"");
        assert_eq!(trim(b"a b\t"), b"a b");
        assert_eq!(trim(b"\na"), b"\na"); // a line end is cut only from the back
        assert!(starts_ci(b"@STOPPED", b"@stop") && !starts_ci(b"", b"@") && !starts_ci(b"\xe9stop", b"@stop"));
        assert_eq!((hex_pair(b'a', b'B'), hex_pair(b'0', b'g'), hex_pair(b' ', b'1')), (Some(0xAB), None, None));
    }

    #[test]
    fn quoted_strings_follow_the_c() {
        let quoted = |s: &'static [u8]| Payload::Quoted(s).collect::<Vec<u8>>();
        assert_eq!(quoted(br#"hi\0""#), b"hi\0");
        assert_eq!(quoted(br"\n\r\t\a\b\f\v\0"), [10, 13, 9, 7, 8, 12, 11, 0]);
        assert_eq!(quoted(br#"a\"b\\c"#), br#"a"b\c"#);
        assert_eq!(quoted(br"\x41\xZ1\x4"), b"AZ14"); // \x without two digits gives nothing, then the text goes on
        assert_eq!(quoted(b"end\\"), b"end\\"); // a backslash at the line's end
        assert_eq!(quoted(br#"one" two"#), b"one");
        assert_eq!(quoted(b"\\q"), b"q");
        assert_eq!(quoted(b""), b"");
    }

    #[test]
    fn a_payload_stays_at_its_end() {
        let mut hex = Payload::Hex(b"00zz11");
        assert_eq!((hex.next(), hex.next(), hex.next()), (Some(0), None, None));
        let mut quoted = Payload::Quoted(br#"a"b"#);
        assert_eq!((quoted.next(), quoted.next(), quoted.next()), (Some(b'a'), None, None));
        assert_eq!(Payload::Fill(0x55, 3).collect::<Vec<_>>(), [0x55; 3]);
        assert_eq!(Payload::Hex(b"0011223").count(), 3);
    }

    #[test]
    fn ips_of_both_kinds() {
        assert_eq!(records(true, b"PATCH\x12\x34\x56\x00\x01\xEEEOF").unwrap(), [(0x12_3456, vec![0xEE])]);
        assert_eq!(records(true, b"IPS32\x12\x34\x56\x78\x00\x01\xEEEEOF").unwrap(), [(0x1234_5678, vec![0xEE])]);
        assert_eq!(records(true, b"PATCHEOF").unwrap(), []);
        for no_magic in [&b""[..], b"IPS33EEOF", b"patchEOF"] {
            assert_eq!(records(true, no_magic), None);
        }
        // t_mods.c's Beta file: a data record and a run
        let beta = b"IPS32\x00\x00\x01\x10\x00\x04\xC0\x03\x5F\xD6\x00\x00\x41\x08\x00\x00\x00\x03\xABEEOF";
        assert_eq!(records(true, beta).unwrap(), [(0x110, vec![0xC0, 0x03, 0x5F, 0xD6]), (0x4108, vec![0xAB; 3])]);
        // an empty run is left out and the file goes on
        assert_eq!(records(true, b"PATCH\x00\x00\x10\x00\x00\x00\x00\x55\x00\x00\x20\x00\x00\x00\x02\x66EOF").unwrap(), [(0x20, vec![0x66; 2])]);
        for cut in 5..beta.len() - 4 {
            assert_eq!(records(true, &beta[..cut]), None, "cut at {cut}");
        }
        assert_eq!(records(true, &beta[..beta.len() - 1]), None, "no end marker");
    }

    #[test]
    fn a_run_keeps_its_byte_until_it_is_written() {
        // 9 bytes a record of 65,535: what is kept is one byte a record, not what it stands for
        let mut file = b"IPS32".to_vec();
        for k in 0..1000u32 {
            file.extend((0x100 + k).to_be_bytes());
            file.extend([0, 0, 0xFF, 0xFF, 0xAB]);
        }
        file.extend(b"EEOF");
        assert_eq!(parse(true, &file, &mut [], &mut []), Some(Parsed { recs: 1000, bytes: 1000 }));
        let (mut recs, mut data) = (vec![RecOut::default(); 1000], vec![0; 1000]);
        parse(true, &file, &mut recs, &mut data);
        assert!(recs.iter().enumerate().all(|(k, r)| *r == RecOut { off: 0x100 + k as u64, len: 0xFFFF, at: k as u64, fill: 1 }) && data == [0xAB; 1000]);
        // a run checks and writes as the bytes it stands for
        let mut bytes = MOV.repeat(0x20);
        let img = Image { bytes: &MOV.repeat(0x20), text_end: 0x80, ro_off: 0x80, changed: &[], changed_ok: true, k18_off: 0 };
        assert_eq!(img.refusal(0x100, Patch::Fill(0, 0x80)), None);
        assert_eq!(img.refusal(0x101, Patch::Fill(0, 0x80)), Some((Refusal::Outside, 1)));
        assert_eq!(img.refusal(0x104, Patch::Fill(0x12, 1)), Some((Refusal::X18, 4))); // e0 03 01 aa becomes 12 03 01 aa: orr x18, x24, x1
        assert!(
            apply(&mut bytes, 0x104, Patch::Fill(0x1F, 4)) && bytes[..8] == [0xE0, 0x03, 0x01, 0xAA, 0x1F, 0x1F, 0x1F, 0x1F] && bytes[8..] == MOV.repeat(0x1E)
        );
        assert!(!apply(&mut bytes, 0x17D, Patch::Fill(0, 4)) && bytes[0x7C..] == MOV);
    }

    #[test]
    fn an_ips_offset_that_spells_the_end_marker_ends_the_file() {
        assert_eq!(records(true, b"PATCHEOF\x00\x01\xEE").unwrap(), []);
        assert_eq!(records(true, b"IPS32EOF"), None); // the other kind's marker is a record header, and here a cut one
        let mut ips = Ips::new(b"PATCH\x00").unwrap();
        assert!(ips.next().is_none() && ips.next().is_none() && ips.end == End::Cut);
    }

    #[test]
    fn pchtxt_of_the_host_test() {
        // t_mods.c's Alpha file
        let text = b"@nsobid-0123456789ABCDEF0123456789ABCDEF00000000\n@flag offset_shift 0x100\n// a comment\n@enabled\n\
            00000010 1F2003D5 // nop\n00004000 \"hi\\0\"\n@disabled\n00000020 1F2003D5\n@enabled\n00000030 C0035FD6\n@stop\n00000040 1F2003D5\n";
        assert_eq!(pchtxt(text), [(0x110, NOP.to_vec()), (0x4100, b"hi\0".to_vec()), (0x130, vec![0xC0, 0x03, 0x5F, 0xD6])]);
    }

    #[test]
    fn pchtxt_offsets() {
        assert_eq!(pchtxt(b"@little-endian\n10000000 AA\n@big-endian\n10000000 BB"), [(0x10, vec![0xAA]), (0x1000_0000, vec![0xBB])]);
        assert_eq!(pchtxt(b"@flag offset_shift -0x100\n00000000 AA")[0].0, 0xFFFF_FFFF_FFFF_FF00);
        assert_eq!(pchtxt(b"@FLAG\tOffset_Shift 16\n@flag print_values\n0000000a\tAA")[0].0, 26);
        assert_eq!(pchtxt(b"@flagoffset_shift0x20\n00000000 AA")[0].0, 0x20);
        assert_eq!(pchtxt(b"@flag offset_shift 5\n@flag offset_shift\n00000000 AA")[0].0, 0); // no number: 0
        assert_eq!(pchtxt(b"ffffffff AA\n@flag offset_shift 1\nffffffff AA").iter().map(|r| r.0).collect::<Vec<_>>(), [0xFFFF_FFFF, 0x1_0000_0000]);
    }

    #[test]
    fn pchtxt_lines_that_are_no_patch() {
        for text in [
            &b""[..],
            b"\n\n",
            b"// 00000010 AA",
            b"0000001 AA",
            b"000000100 AA",
            b"00000010:AA",
            b"0000001G AA",
            b"+0000010 AA",
            b"00000010",
            b"00000010 ",
            b"00000010 Z",
            b"00000010 A",
            b"00000010 \"\"",
            b"@",
            b"@en",
            b"@unknown\n@disabled\n00000010 AA",
            b"@stop\n00000010 AA",
            b"@STOPPED\n00000010 AA",
        ] {
            assert_eq!(pchtxt(text), [], "{:?}", core::str::from_utf8(text));
        }
    }

    #[test]
    fn pchtxt_line_shapes() {
        assert_eq!(pchtxt(b"  \t00000010 \t AABB  \r\n00000020\tCC"), [(0x10, vec![0xAA, 0xBB]), (0x20, vec![0xCC])]);
        assert_eq!(pchtxt(b"00000010 AAB"), [(0x10, vec![0xAA])]);
        assert_eq!(pchtxt(b"00000010 AA BB"), [(0x10, vec![0xAA])]);
        assert_eq!(pchtxt(b"00000010 \"a b\"  "), [(0x10, b"a b".to_vec())]);
        assert_eq!(pchtxt(b"00000010 AA\0\n00000020 BB"), [(0x10, vec![0xAA])]); // the text ends at a NUL
        assert_eq!(pchtxt(b"@disabled\n00000010 AA\n@Enabled x\n00000020 BB"), [(0x20, vec![0xBB])]);
    }

    #[test]
    fn parse_writes_only_what_fits_whole() {
        let text = b"00000010 AABB\n00000020 CCDDEE\n00000030 FF";
        let need = Parsed { recs: 3, bytes: 6 };
        let (mut recs, mut data) = ([RecOut::default(); 3], [0x11; 6]);
        // room for two records, and bytes for the first only
        assert_eq!(parse(false, text, &mut recs[..2], &mut data[..4]), Some(need));
        assert_eq!(recs, [RecOut { off: 0x10, len: 2, at: 0, fill: 0 }, RecOut::default(), RecOut::default()]);
        assert_eq!(data, [0xAA, 0xBB, 0x11, 0x11, 0x11, 0x11]);
    }

    #[test]
    fn instructions_the_rewriter_replaces() {
        let fine = [
            0xD503_201F, // nop
            0xD65F_03C0, // ret
            0x5280_0240, // mov w0, #18
            0x1400_0012, // b +0x48
            0x9100_4820, // add x0, x1, #18
            0xFD40_0012, // ldr d18, [x0]
            0xD53B_4200, // mrs x0, nzcv
            0xF980_0012, // prfm with prefetch operation 18
            0xD103_03FF, // sub sp, sp, #0xc0
            0xD140_07FF, // sub sp, sp, #1, lsl #12
            0xD102_6020, // sub x0, x1, #0x98
        ];
        for w in fine {
            assert_eq!(needs_rewriter(w), None, "{w:#x}");
        }
        let refused = [
            (0xAA00_03F2, Refusal::X18),           // mov x18, x0
            (0xF940_0012, Refusal::X18),           // ldr x18, [x0]
            (0xF900_0240, Refusal::X18),           // str x0, [x18]
            (0xD61F_0240, Refusal::X18),           // br x18
            (0x8B12_0020, Refusal::X18),           // add x0, x1, x18
            (0xA900_4812, Refusal::X18),           // stp x18, x18, [x0]
            (0xD400_0001, Refusal::Svc),           // svc 0
            (0xD53B_D040, Refusal::SysReg),        // mrs x0, tpidr_el0
            (0xD53B_D060, Refusal::SysReg),        // mrs x0, tpidrro_el0
            (0xD53B_E020, Refusal::SysReg),        // mrs x0, cntpct_el0
            (0x085F_7C20, Refusal::Exclusive),     // ldxrb w0, [x1]
            (0xCB20_63FF, Refusal::SpByRegister),  // sub sp, sp, x0
            (0xD102_63FF, Refusal::SpByImmediate), // sub sp, sp, #0x98
            (0x9102_63FF, Refusal::SpByImmediate), // add sp, sp, #0x98
        ];
        for (w, why) in refused {
            assert_eq!(needs_rewriter(w), Some(why), "{w:#x}");
        }
    }

    #[test]
    fn every_class_of_instruction() {
        assert_eq!(needs_rewriter(0x9200_0012), Some(Refusal::X18)); // and x18, x0, #1: rd
        assert_eq!(needs_rewriter(0x9200_0240), Some(Refusal::X18)); // and x0, x18, #1: rn of a logical immediate
        assert_eq!(needs_rewriter(0x1000_0012), Some(Refusal::X18)); // adr x18
        assert_eq!(needs_rewriter(0x1000_0240), None); // adr x0 with 18 in the immediate
        assert_eq!(needs_rewriter(0x93D2_FC00), Some(Refusal::X18)); // extr x0, x0, x18, #63
        assert_eq!(needs_rewriter(0x9372_FC00), None); // a bitfield move with 18 in its immediate
        assert_eq!(needs_rewriter(0xB400_0012), Some(Refusal::X18)); // cbz x18
        assert_eq!(needs_rewriter(0x3600_0012), Some(Refusal::X18)); // tbz w18
        assert_eq!(needs_rewriter(0xD503_3012), Some(Refusal::X18)); // a system word with Rt 18
        assert_eq!(needs_rewriter(0xD63F_0012), Some(Refusal::X18)); // a branch-register word with rd 18
        assert_eq!(needs_rewriter(0x5400_0012), None); // b.cond: no register
        assert_eq!(needs_rewriter(0x5800_0012), Some(Refusal::X18)); // ldr x18, literal
        assert_eq!(needs_rewriter(0x5800_0240), None); // ldr x0, literal: the rn field is part of the offset
        assert_eq!(needs_rewriter(0xA940_4800), Some(Refusal::X18)); // ldp x0, x18, [x0]
        assert_eq!(needs_rewriter(0x6D40_4800), None); // ldp d0, d18, [x0]
        assert_eq!(needs_rewriter(0xF872_6800), Some(Refusal::X18)); // ldr x0, [x0, x18]
        assert_eq!(needs_rewriter(0x0CD2_7000), Some(Refusal::X18)); // ld1 post-indexed by x18
        assert_eq!(needs_rewriter(0x9B12_7C00), Some(Refusal::X18)); // mul x0, x0, x18
        assert_eq!(needs_rewriter(0x9B00_4800), Some(Refusal::X18)); // madd with ra 18
        assert_eq!(needs_rewriter(0xFA52_0800), None); // ccmp x0, #18: an immediate where rm stands
        assert_eq!(needs_rewriter(0xFA52_0000), Some(Refusal::X18)); // ccmp x0, x18
        assert_eq!(needs_rewriter(0x9E67_0012), Some(Refusal::X18)); // fmov x18, d0
        assert_eq!(needs_rewriter(0x1E60_4012), None); // fmov d18, d0
        assert_eq!(needs_rewriter(0x4E08_1E40), Some(Refusal::X18)); // mov v0.d[0], x18
        assert_eq!(needs_rewriter(0x0000_0012), None); // an undefined word
    }

    #[test]
    fn reasons_differ_and_two_are_final() {
        use Refusal as R;
        let all = [R::Header, R::Outside, R::NoChangedList, R::Moved, R::Svc, R::SysReg, R::Exclusive, R::SpByRegister, R::SpByImmediate, R::X18];
        for (i, a) in all.iter().enumerate() {
            assert_eq!(a.is_final(), i < 2);
            assert!(!a.text().is_empty() && all.iter().skip(i + 1).all(|b| b.text() != a.text()));
        }
    }

    fn image(bytes: &[u8]) -> Image<'_> {
        Image { bytes, text_end: 0x40, ro_off: 0, changed: &[[0x20, 8]], changed_ok: true, k18_off: 0 }
    }

    #[test]
    fn bounds_never_wrap() {
        let bytes = MOV.repeat(0x20);
        let img = image(&bytes);
        // t_mods.c's wrap file: offset 0 shifted by -0x100, 0x201 bytes
        assert_eq!(img.refusal(0xFFFF_FFFF_FFFF_FF00, &[0xEE; 0x201]), Some((Refusal::Outside, 0xFFFF_FFFF_FFFF_FE00)));
        assert_eq!(img.refusal(u64::MAX, &[0]), Some((Refusal::Outside, u64::MAX - 0x100)));
        assert_eq!(img.refusal(0x100 + 0x80, &[]), None); // an empty patch at the very end
        assert_eq!(img.refusal(0x100 + 0x81, &[]), Some((Refusal::Outside, 0x81)));
        assert_eq!(img.refusal(0x100 + 0x7F, &[0, 0]), Some((Refusal::Outside, 0x7F)));
        assert_eq!(img.refusal(0, &[0]), Some((Refusal::Header, 0)));
        assert_eq!(img.refusal(0xFF, &[0]), Some((Refusal::Header, 0xFF)));
    }

    #[test]
    fn code_is_checked_up_to_the_read_only_data() {
        let bytes = MOV.repeat(0x20);
        let mut img = image(&bytes);
        assert_eq!(img.refusal(0x100, &NOP), None);
        assert_eq!(img.refusal(0x100, &X18), Some((Refusal::X18, 0)));
        assert_eq!(img.refusal(0x101, &[0xFF]), None); // one changed byte, still a harmless word
        assert_eq!(img.refusal(0x100, &[NOP, X18, NOP].concat()), Some((Refusal::X18, 4)));
        assert_eq!(img.refusal(0x11E, &[0; 4]), Some((Refusal::Moved, 0x1E)));
        assert_eq!(img.refusal(0x13C, &[NOP, X18].concat()), None); // the x18 word lands past the text
        img.ro_off = 0x48;
        assert_eq!(img.refusal(0x13C, &[NOP, X18].concat()), Some((Refusal::X18, 0x40))); // the code cave is code
        assert_eq!(img.refusal(0x148, &X18), None);
        img.changed_ok = false;
        assert_eq!(img.refusal(0x100, &NOP), Some((Refusal::NoChangedList, 0)));
        assert_eq!(img.refusal(0x140, &NOP), None); // the cave needs no list
        assert_eq!(img.refusal(0x140, &X18), Some((Refusal::X18, 0x40)));
    }

    #[test]
    fn a_word_the_patch_leaves_as_it_was_passes() {
        let mut bytes = MOV.repeat(4);
        bytes[4..8].copy_from_slice(&X18);
        let img = Image { bytes: &bytes, text_end: 16, ro_off: 0, changed: &[], changed_ok: true, k18_off: 0 };
        assert_eq!(img.refusal(0x104, &X18), None); // the same x18 word that is there
        assert_eq!(img.refusal(0x102, &[0x01, 0xAA, 0xF2, 0x03]), None); // across two words, changing neither
        assert_eq!(img.refusal(0x106, &[0x00]), None); // the byte already there
        assert_eq!(img.refusal(0x106, &[0x01]), Some((Refusal::X18, 4))); // mov x18, x1: changed, still x18
    }

    #[test]
    fn an_image_that_ends_inside_a_word() {
        let bytes = [MOV.as_slice(), &[0xE0, 0x03]].concat();
        let img = Image { bytes: &bytes, text_end: 8, ro_off: 0, changed: &[], changed_ok: true, k18_off: 0 };
        assert_eq!(img.refusal(0x104, &[0xFF]), Some((Refusal::Outside, 4)));
        assert_eq!(img.refusal(0x100, &NOP), None);
    }

    #[test]
    fn changed_runs() {
        let runs: Vec<[u32; 2]> = (0..10).map(|k| [k * 0x100 + 0x80, 8]).collect();
        let img = Image { bytes: &[], text_end: 0, ro_off: 0, changed: &runs, changed_ok: true, k18_off: 0 };
        for k in 0..10u64 {
            let at = k * 0x100 + 0x80;
            assert!(img.changed_hit(at, 1) && img.changed_hit(at + 7, 1) && img.changed_hit(at - 1, 2));
            assert!(!img.changed_hit(at - 1, 1) && !img.changed_hit(at + 8, 0x78));
        }
        assert!(!img.changed_hit(0xA00, u64::MAX) && img.changed_hit(0, u64::MAX));
        assert!(!Image { changed: &[], ..img }.changed_hit(0, u64::MAX));
        let top = [[u32::MAX, u32::MAX]];
        assert!(Image { changed: &top, ..image(&[]) }.changed_hit(u64::from(u32::MAX), 1));
    }

    #[test]
    fn apply_stays_inside() {
        let mut bytes = [0u8; 16];
        assert!(apply(&mut bytes, 0x100, &[1; 16]) && bytes == [1; 16]);
        assert!(apply(&mut bytes, 0x110, &[]));
        for (off, len) in [(0x101, 16), (0x111, 0), (0xFFu64, 1), (u64::MAX, 1), (0xFFFF_FFFF_FFFF_FF00, 0x201)] {
            assert!(!apply(&mut bytes, off, &vec![2; len]), "{off:#x} {len}");
        }
        assert_eq!(bytes, [1; 16]);
    }

    #[test]
    fn build_ids() {
        let build = b"0123456789abcdef0123456789abcdef";
        assert!(bid_matches(b"0123456789ABCDEF0123456789ABCDEF", build));
        assert!(bid_matches(b"0123456789abcdef0123456789abcdef00000000", build)); // the zero tail of a 20-byte one
        assert!(bid_matches(b"0123456789abcdef0123456789abcdefFFFF", build)); // past 32 digits nothing is compared
        assert!(bid_matches(b"0123456789abcdef", b"0123456789abcdef0000000000000000")); // with its zeros cut
        assert!(!bid_matches(b"0123456789abcdef", build));
        assert!(!bid_matches(b"1123456789abcdef0123456789abcdef", build));
        assert!(bid_matches(b"00000000", &[b'0'; 32]) && !bid_matches(b"0000000", &[b'0'; 32]));
        assert!(!bid_matches(b"00000000", &[b'0'; 31]) && !bid_matches(b"00000000", &[b'0'; 33]));
    }

    #[test]
    fn x18_save_restore_trampolines() {
        let stp_x18_x30 = 0xA908_7BF2u32; // stp x18, x30, [sp, #0x80]
        let ldp_x18_x30 = 0xA948_7BF2u32; // ldp x18, x30, [sp, #0x80]
        let stp_x30_x18 = 0xA908_4BFEu32; // stp x30, x18, [sp, #0x80]
        let ldp_x30_x18 = 0xA948_4BFEu32; // ldp x30, x18, [sp, #0x80]
        let str_x18 = 0xF900_0BF2u32; // str x18, [sp, #0x10]
        let ldr_x18 = 0xF940_0BF2u32; // ldr x18, [sp, #0x10]
        let k18 = 265 * 8;
        // Accepted forms encode exact branch + 7-word trampoline with free scratch registers
        let (b_to, code) = x18_trampoline(stp_x18_x30, 0x40, 0x100, 0x200, k18).unwrap();
        assert_eq!(b_to, 0x1400_0030); // b +0xc0 (0x40 -> 0x100)
        assert_eq!(
            code,
            [
                0xA93F_07E0, // stp x0, x1, [sp, #-16]
                0xD53B_D061, // mrs x1, tpidrro_el0
                0x927D_F021, // and x1, x1, #~7
                0xF944_2420, // ldr x0, [x1, #2120]
                0xA908_7BE0, // stp x0, x30, [sp, #0x80]
                0xA97F_07E0, // ldp x0, x1, [sp, #-16]
                0x17FF_FFCB, // b -0xd4 (0x118 -> 0x44)
            ]
        );
        let (_, ldp_code) = x18_trampoline(ldp_x18_x30, 0x44, 0x11C, 0x200, k18).unwrap();
        assert_eq!(ldp_code[3], 0xA948_7BE0); // ldp x0, x30, [sp, #0x80]
        assert_eq!(ldp_code[4], 0xF904_2420); // str x0, [x1, #2120]
        // Other register positions and single load/store
        for w in [stp_x30_x18, ldp_x30_x18, str_x18, ldr_x18, 0xA900_4812] {
            assert!(x18_trampoline(w, 0x40, 0x100, 0x200, k18).is_some(), "{w:#x}");
        }
        // Scratch registers avoid rn and the paired register (ldp x18, x0, [x1, #0x10] -> S=2, T=3)
        let (_, avoid) = x18_trampoline(0xA941_0032, 0x40, 0x100, 0x200, k18).unwrap();
        assert_eq!(avoid[0] & 31, 2);
        assert_eq!((avoid[0] >> 10) & 31, 3);
        assert_eq!(avoid[3], 0xA941_0022); // ldp x2, x0, [x1, #0x10]
        // Refused forms: mov x18, rn==18, negative [sp], ldp x18 x18, pre/post index, bad k18, short space, out of branch reach
        for w in [0xAA00_03F2, 0xA900_7E50, 0xA93F_7BF2, 0xA940_4812, 0xA9BF_7BF2, 0xF900_0240] {
            assert!(x18_trampoline(w, 0x40, 0x100, 0x200, k18).is_none(), "{w:#x}");
        }
        assert!(x18_trampoline(stp_x18_x30, 0x40, 0x100, 0x200, 0).is_none());
        assert!(x18_trampoline(stp_x18_x30, 0x40, 0x100, 0x200, 4096 * 8).is_none());
        assert!(x18_trampoline(stp_x18_x30, 0x40, 0x100, 0x11B, k18).is_none());
        assert!(x18_trampoline(stp_x18_x30, 0x40, 0x0800_0040, 0x0800_0100, k18).is_none());

        // End-to-end check + apply + rewrite_x18 on a code cave stub
        let mut full = vec![0u8; 0x200];
        let stub = [stp_x18_x30.to_le_bytes(), NOP, ldp_x18_x30.to_le_bytes()].concat();
        let img = Image { bytes: &full[..0x80], text_end: 0x40, ro_off: 0x80, changed: &[], changed_ok: true, k18_off: k18 };
        // Without enough trampoline room for both, the second is refused
        let mut sim = 0x100u64;
        assert_eq!(img.refusal_with_tramp(0x140, &stub, Some((&mut sim, 0x120))), Some((Refusal::X18, 0x48)));
        // With room for both, refusal passes and advances sim by 2 * 28 = 56
        let mut sim = 0x100u64;
        assert_eq!(img.refusal_with_tramp(0x140, &stub, Some((&mut sim, 0x200))), None);
        assert_eq!(sim, 0x100 + 2 * X18_TRAMP_BYTES);
        assert!(apply(&mut full[..0x80], 0x140, &stub));
        let mut cur = 0x100u64;
        assert_eq!(rewrite_x18(&mut full, 0x80, 0x140, stub.len() as u64, k18, &mut cur, 0x200), Some(2));
        assert_eq!(cur, 0x100 + 2 * X18_TRAMP_BYTES);
        assert_eq!(u32::from_le_bytes(full[0x40..0x44].try_into().unwrap()), 0x1400_0030);
        assert_eq!(full[0x44..0x48], NOP);
        assert_eq!(u32::from_le_bytes(full[0x48..0x4C].try_into().unwrap()), 0x1400_0035); // 0x48 -> 0x11c
    }
}
