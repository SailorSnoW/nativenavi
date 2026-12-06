//! hle_mods.c's entry points (mods_rs.h): raw pointers become slices for mods.rs.
#![allow(unsafe_code)]

use crate::mods::{self, Patch, RecOut};
use crate::sys::{input, output};
use core::ffi::{CStr, c_char, c_int, c_long};
use core::ptr;

/// mods_rs.h dm_mods_image
#[repr(C)]
pub struct Image {
    base: *const u8,
    len: u64,
    text_end: u64,
    ro_off: u64,
    changed: *const [u32; 2],
    nchanged: usize,
    changed_ok: c_int,
    k18_off: u32,
}
const _: () = assert!(size_of::<Image>() == 56); // mods_rs.h asserts the same

/// # Safety
/// file..file+n readable; recs..recs+cap and data..data+data_cap initialized and writable, or null; data_len valid; no overlaps
#[unsafe(no_mangle)]
pub unsafe extern "C" fn dm_mods_parse(
    ips: c_int,
    file: *const u8,
    n: usize,
    recs: *mut RecOut,
    cap: usize,
    data: *mut u8,
    data_cap: usize,
    data_len: *mut u64,
) -> c_long {
    // SAFETY: hle_mods.c's read_file buffer and its two calloc blocks, all the loader thread's own
    let (file, recs, data, data_len) = unsafe { (input(file, n), output(recs, cap), output(data, data_cap), data_len.as_mut()) };
    let (Some(found), Some(data_len)) = (mods::parse(ips != 0, file, recs, data), data_len) else { return -1 };
    *data_len = found.bytes;
    c_long::try_from(found.recs).unwrap_or(-1)
}

/// A record's bytes as dm_mods_parse kept them at data: len of them, or with fill its one byte, len times
///
/// # Safety
/// data..data+len readable, or data..data+1 with fill and len > 0; or data null
unsafe fn kept<'a>(data: *const u8, len: usize, fill: c_int) -> Patch<'a> {
    // SAFETY: the caller's contract
    let bytes = unsafe { input(data, if fill != 0 { len.min(1) } else { len }) };
    match (fill != 0, bytes) {
        (true, &[byte]) => Patch::Fill(byte, len),
        _ => Patch::Bytes(bytes),
    }
}

/// # Safety
/// im valid, its base..base+len and changed..changed+nchanged readable; the record's bytes readable as `kept` reads them; tramp_off valid or null; at and fin valid
#[unsafe(no_mangle)]
pub unsafe extern "C" fn dm_mods_refusal(
    im: *const Image,
    off: u64,
    data: *const u8,
    len: u64,
    fill: c_int,
    tramp_off: *mut u64,
    tramp_end: u64,
    at: *mut u64,
    fin: *mut c_int,
) -> *const c_char {
    // SAFETY: the caller's locals
    let (Some(im), Some(at), Some(fin)) = (unsafe { im.as_ref() }, unsafe { at.as_mut() }, unsafe { fin.as_mut() }) else { return ptr::null() };
    let (Ok(image_len), Ok(len)) = (usize::try_from(im.len), usize::try_from(len)) else { return mods::Refusal::Outside.text().as_ptr() };
    // SAFETY: the image is mapped up to its key page and only the loader thread, which is here, writes it before it is sealed; the changed list and
    // the record's bytes are hle_mods.c's heap blocks
    let (bytes, changed, data) = unsafe { (input(im.base, image_len), input(im.changed, im.nchanged), kept(data, len, fill)) };
    // SAFETY: tramp_off is either null or a live local owned by the caller
    let tramp = unsafe { tramp_off.as_mut() }.map(|cur| (cur, tramp_end));
    let image = mods::Image { bytes, text_end: im.text_end, ro_off: im.ro_off, changed, changed_ok: im.changed_ok != 0, k18_off: im.k18_off };
    match image.refusal_with_tramp(off, data, tramp) {
        Some((why, where_)) => {
            (*at, *fin) = (where_, c_int::from(why.is_final()));
            why.text().as_ptr()
        }
        None => ptr::null(),
    }
}

/// # Safety
/// base..base+image_len writable and touched by nothing else during the call; the record's bytes readable as `kept` reads them, outside the image
#[unsafe(no_mangle)]
pub unsafe extern "C" fn dm_mods_apply(base: *mut u8, image_len: u64, off: u64, data: *const u8, len: u64, fill: c_int) -> c_int {
    let (Ok(image_len), Ok(len)) = (usize::try_from(image_len), usize::try_from(len)) else { return 0 };
    // SAFETY: as dm_mods_refusal: the image before the loader seals it, and a heap block of hle_mods.c
    let (image, data) = unsafe { (output(base, image_len), kept(data, len, fill)) };
    c_int::from(mods::apply(image, off, data))
}

/// # Safety
/// base..base+size writable and touched by nothing else during the call; tramp_off valid
#[unsafe(no_mangle)]
pub unsafe extern "C" fn dm_mods_rewrite_x18(
    base: *mut u8,
    size: u64,
    code_end: u64,
    off: u64,
    len: u64,
    k18_off: u32,
    tramp_off: *mut u64,
    tramp_end: u64,
) -> c_int {
    let Ok(size) = usize::try_from(size) else { return -1 };
    // SAFETY: the loader's writable module image and the caller's cursor
    let (image, Some(tramp_off)) = (unsafe { output(base, size) }, unsafe { tramp_off.as_mut() }) else { return -1 };
    match mods::rewrite_x18(image, code_end, off, len, k18_off, tramp_off, tramp_end) {
        Some(n) => c_int::try_from(n).unwrap_or(-1),
        None => -1,
    }
}

/// # Safety
/// id and build are NUL-terminated strings, or null
#[unsafe(no_mangle)]
pub unsafe extern "C" fn dm_mods_bid_matches(id: *const c_char, build: *const c_char) -> c_int {
    if id.is_null() || build.is_null() {
        return 0;
    }
    // SAFETY: hle_mods.c's pfile_t.bid and module_t.build_id, both written with a terminator
    let (id, build) = unsafe { (CStr::from_ptr(id), CStr::from_ptr(build)) };
    c_int::from(mods::bid_matches(id.to_bytes(), build.to_bytes()))
}

#[cfg(test)]
mod tests {
    use super::*;

    const BUILD: &CStr = c"0123456789abcdef0123456789abcdef";

    /// The two calls hle_mods.c makes: one to size the blocks, one to fill them
    fn parse(ips: bool, file: &[u8]) -> Option<(Vec<RecOut>, Vec<u8>)> {
        let mut bytes = 0;
        // SAFETY: file is a live slice, the outputs are null with no room, bytes is a local
        let n = unsafe { dm_mods_parse(c_int::from(ips), file.as_ptr(), file.len(), ptr::null_mut(), 0, ptr::null_mut(), 0, &mut bytes) };
        let (mut recs, mut data) = (vec![RecOut::default(); usize::try_from(n).ok()?], vec![0; bytes as usize]);
        // SAFETY: live vectors of the lengths given
        let again =
            unsafe { dm_mods_parse(c_int::from(ips), file.as_ptr(), file.len(), recs.as_mut_ptr(), recs.len(), data.as_mut_ptr(), data.len(), &mut bytes) };
        assert_eq!((again, bytes as usize), (n, data.len()));
        Some((recs, data))
    }

    fn refusal(bytes: &[u8], changed: &[[u32; 2]], off: u64, data: &[u8]) -> Option<(&'static CStr, u64, c_int)> {
        refusal_of(bytes, changed, off, data, data.len() as u64, 0)
    }

    /// With fill, data is a run-length record's one byte and len what it stands for
    fn refusal_of(bytes: &[u8], changed: &[[u32; 2]], off: u64, data: &[u8], len: u64, fill: c_int) -> Option<(&'static CStr, u64, c_int)> {
        let im = Image {
            base: bytes.as_ptr(),
            len: bytes.len() as u64,
            text_end: 0x40,
            ro_off: 0,
            changed: changed.as_ptr(),
            nchanged: changed.len(),
            changed_ok: 1,
            k18_off: 0,
        };
        let (mut at, mut fin) = (7, 7);
        // SAFETY: im describes live slices; data is one; at and fin are locals
        let why = unsafe { dm_mods_refusal(&im, off, data.as_ptr(), len, fill, ptr::null_mut(), 0, &mut at, &mut fin) };
        if why.is_null() {
            assert_eq!((at, fin), (7, 7), "a patch that passes leaves the outputs alone");
            return None;
        }
        // SAFETY: a refusal's text is a static C string
        Some((unsafe { CStr::from_ptr(why) }, at, fin))
    }

    #[test]
    fn parse_through_the_c_entry_point() {
        let (recs, data) = parse(false, b"@flag offset_shift 0x100\n00000010 1F2003D5\n00004000 \"hi\\0\"\n").unwrap();
        assert_eq!(recs, [RecOut { off: 0x110, len: 4, at: 0, fill: 0 }, RecOut { off: 0x4100, len: 3, at: 4, fill: 0 }]);
        assert_eq!(data, b"\x1F\x20\x03\xD5hi\0");
        let (recs, data) = parse(true, b"IPS32\x00\x00\x41\x08\x00\x00\x00\x03\xABEEOF").unwrap();
        assert_eq!((recs.as_slice(), data.as_slice()), (&[RecOut { off: 0x4108, len: 3, at: 0, fill: 1 }][..], &[0xAB][..]));
        assert!(parse(true, b"IPS32\x00\x00\x41\x08\x00\x00\x00\x03\xAB").is_none() && parse(true, b"").is_none());
        assert_eq!(parse(false, b"").unwrap(), (vec![], vec![]));
        // SAFETY: no file, no outputs
        assert_eq!(unsafe { dm_mods_parse(0, ptr::null(), 0, ptr::null_mut(), 0, ptr::null_mut(), 0, ptr::null_mut()) }, -1);
    }

    #[test]
    fn refusal_and_apply_through_the_c_entry_points() {
        let mut bytes = [0xE0, 0x03, 0x01, 0xAA].repeat(0x20); // mov x0, x1
        let changed = [[0x20, 8]];
        let nop = [0x1F, 0x20, 0x03, 0xD5];
        assert_eq!(refusal(&bytes, &changed, 0x100, &nop), None);
        assert_eq!(refusal(&bytes, &changed, 0x100, &[0xF2, 0x03, 0x00, 0xAA]), Some((c"uses x18, which Apple's kernel owns", 0, 0)));
        assert_eq!(refusal(&bytes, &changed, 0x120, &nop), Some((c"replaces an instruction the rewriter already moved out of line", 0x20, 0)));
        assert_eq!(refusal(&bytes, &changed, 0x10, &nop), Some((c"lies in the NSO header", 0x10, 1)));
        // a .pchtxt's offset 0 shifted by -0x100, 0x201 bytes: its end wraps past 2^64 to 1
        let wrap = [0xEE; 0x201];
        assert_eq!(refusal(&bytes, &changed, 0xFFFF_FFFF_FFFF_FF00, &wrap), Some((c"lies outside the module's image", 0xFFFF_FFFF_FFFF_FE00, 1)));
        assert_eq!(refusal(&[], &[], 0x100, &[]), None); // no image and no list: null pointers of no length
        // SAFETY: bytes is a live vector, the patches live arrays
        unsafe {
            assert_eq!(dm_mods_apply(bytes.as_mut_ptr(), bytes.len() as u64, 0xFFFF_FFFF_FFFF_FF00, wrap.as_ptr(), wrap.len() as u64, 0), 0);
            assert_eq!(dm_mods_apply(bytes.as_mut_ptr(), bytes.len() as u64, 0x17E, nop.as_ptr(), 4, 0), 0);
            assert_eq!(dm_mods_apply(bytes.as_mut_ptr(), bytes.len() as u64, 0x17C, nop.as_ptr(), 4, 0), 1);
            assert_eq!(dm_mods_apply(ptr::null_mut(), 0, 0x100, nop.as_ptr(), 0, 0), 1);
        }
        assert!(bytes[..0x7C] == [0xE0, 0x03, 0x01, 0xAA].repeat(0x1F) && bytes[0x7C..] == nop);
        // SAFETY: null pointers only
        assert!(unsafe { dm_mods_refusal(ptr::null(), 0x100, ptr::null(), 0, 0, ptr::null_mut(), 0, ptr::null_mut(), ptr::null_mut()) }.is_null());
        // x18 trampoline through FFI
        let mut full = vec![0u8; 0x200];
        let stp = 0xA908_7BF2u32.to_le_bytes();
        let im = Image { base: full.as_ptr(), len: 0x80, text_end: 0x40, ro_off: 0x80, changed: ptr::null(), nchanged: 0, changed_ok: 1, k18_off: 265 * 8 };
        let (mut tramp, mut at, mut fin) = (0x100u64, 0u64, 0);
        // SAFETY: im, stp, tramp, at, fin and full are live locals
        unsafe {
            assert!(dm_mods_refusal(&im, 0x140, stp.as_ptr(), 4, 0, &mut tramp, 0x200, &mut at, &mut fin).is_null());
            assert_eq!(tramp, 0x100 + mods::X18_TRAMP_BYTES);
            assert_eq!(dm_mods_apply(full.as_mut_ptr(), 0x80, 0x140, stp.as_ptr(), 4, 0), 1);
            tramp = 0x100;
            assert_eq!(dm_mods_rewrite_x18(full.as_mut_ptr(), full.len() as u64, 0x80, 0x140, 4, 265 * 8, &mut tramp, 0x200), 1);
            assert_eq!(tramp, 0x100 + mods::X18_TRAMP_BYTES);
            assert_eq!(dm_mods_rewrite_x18(full.as_mut_ptr(), full.len() as u64, 0x80, 0x140, 4, 265 * 8, ptr::null_mut(), 0x200), -1);
        }
        // a run-length record: its one byte, len times
        assert_eq!(refusal_of(&bytes, &[], 0x110, &[0xF2], 1, 1), Some((c"uses x18, which Apple's kernel owns", 0x10, 0)));
        assert_eq!(refusal_of(&bytes, &[], 0x150, &[0x00], 0x30, 1), None);
        assert_eq!(refusal_of(&bytes, &[], 0x150, &[0x00], 0x31, 1), Some((c"lies outside the module's image", 0x50, 1)));
        let mut image = [0u8; 16];
        // SAFETY: image and the run's byte are live arrays
        unsafe {
            assert_eq!(dm_mods_apply(image.as_mut_ptr(), 16, 0x104, [0x1F].as_ptr(), 8, 1), 1);
            assert_eq!(dm_mods_apply(image.as_mut_ptr(), 16, 0x10C, [0x2E].as_ptr(), 5, 1), 0);
        }
        assert_eq!(image, [0, 0, 0, 0, 0x1F, 0x1F, 0x1F, 0x1F, 0x1F, 0x1F, 0x1F, 0x1F, 0, 0, 0, 0]);
    }

    #[test]
    fn build_ids_through_the_c_entry_point() {
        // SAFETY: C string literals
        unsafe {
            assert_eq!(dm_mods_bid_matches(c"0123456789ABCDEF0123456789ABCDEF00000000".as_ptr(), BUILD.as_ptr()), 1);
            assert_eq!(dm_mods_bid_matches(c"0123456789abcdef".as_ptr(), BUILD.as_ptr()), 0);
            assert_eq!(dm_mods_bid_matches(c"".as_ptr(), BUILD.as_ptr()), 0);
            assert_eq!(dm_mods_bid_matches(ptr::null(), BUILD.as_ptr()) + dm_mods_bid_matches(BUILD.as_ptr(), ptr::null()), 0);
        }
    }
}
