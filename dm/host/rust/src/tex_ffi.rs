//! The graphics layer's texture layout and copies (dm/gfx/nvn/nvn_tex.h, dm/gfx/tex/nvn_deswizzle.h): raw pointers become references and slices for
//! tex.rs and swizzle.rs. A copy returns 0, or -1 with nothing copied.
//!
//! A texture's storage is the game's memory, which the game may write while the host reads it, as it could under the C. A copy reads each byte
//! once and decides nothing from what it reads, so a write that races it gives the old byte or the new one.
#![allow(unsafe_code)]

use crate::swizzle::{self, Pages, Run};
use crate::sys::{input, output};
use crate::tex::{self, Geom, TexDesc, TexLayout};
use core::ffi::{c_int, c_uint, c_void};

const _: () = assert!(size_of::<TexDesc>() == 40 && size_of::<TexLayout>() == 40 && size_of::<Run>() == 16); // the two headers assert the same

fn status<T>(done: Result<T, swizzle::Error>) -> c_int {
    if done.is_ok() { 0 } else { -1 }
}

/// # Safety
/// d is a valid description or null
unsafe fn image(d: *const TexDesc, level: c_uint, layer: c_uint) -> Option<Geom> {
    // SAFETY: a texture object's description, set when the texture is made, or a caller's local
    Geom::of(unsafe { d.as_ref() }?, level, layer)
}

/// # Safety
/// d is a valid description and o writable, or null
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_tex_layout(d: *const TexDesc, o: *mut TexLayout) {
    // SAFETY: a texture object's description and the caller's own structure
    if let (Some(d), Some(o)) = (unsafe { d.as_ref() }, unsafe { o.as_mut() }) {
        *o = tex::layout(d);
    }
}

/// # Safety
/// d is a valid description or null
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_tex_level_offset(d: *const TexDesc, level: c_uint) -> u64 {
    // SAFETY: as nvn_tex_layout
    unsafe { d.as_ref() }.map_or(0, |d| tex::level_offset(d, level))
}

/// # Safety
/// d is a valid description or null
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_tex_level_gobs(d: *const TexDesc, level: c_uint) -> u32 {
    // SAFETY: as nvn_tex_layout
    unsafe { d.as_ref() }.map_or(0, |d| tex::level_gobs(d, level))
}

/// # Safety
/// bw and bh are writable or null
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_fmt_bpb(format: c_int, bw: *mut c_int, bh: *mut c_int) -> c_int {
    let t = tex::format(format);
    // SAFETY: the caller's locals
    if let Some(bw) = unsafe { bw.as_mut() } {
        *bw = c_int::from(t.bw);
    }
    // SAFETY: the caller's locals
    if let Some(bh) = unsafe { bh.as_mut() } {
        *bh = c_int::from(t.bh);
    }
    c_int::from(t.bpb)
}

/// # Safety
/// d is a valid description, th and td writable, or null
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_tex_level_tiles(d: *const TexDesc, level: c_uint, th: *mut c_uint, td: *mut c_uint) {
    // SAFETY: a texture object's description and the caller's locals
    if let (Some(d), Some(th), Some(td)) = (unsafe { d.as_ref() }, unsafe { th.as_mut() }, unsafe { td.as_mut() }) {
        (*th, *td) = tex::level_tiles(d, level);
    }
}

/// # Safety
/// d is a valid description, tw, th and td writable, or null
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_tex_sparse_tiles(d: *const TexDesc, tw: *mut u32, th: *mut u32, td: *mut u32) -> c_int {
    // SAFETY: a texture object's description and the caller's locals
    let (Some(d), Some(tw), Some(th), Some(td)) = (unsafe { d.as_ref() }, unsafe { tw.as_mut() }, unsafe { th.as_mut() }, unsafe { td.as_mut() }) else {
        return 0;
    };
    let t = tex::sparse_tiles(d);
    (*tw, *th, *td) = (t.tw, t.th, t.td);
    c_int::try_from(t.levels).unwrap_or(c_int::MAX)
}

/// # Safety
/// w, h and row are writable or null
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_tbuf_rows(n: u64, bpb: u32, align: u32, w: *mut u32, h: *mut u32, row: *mut u32) -> c_int {
    // SAFETY: the caller's locals
    let (Some(w), Some(h), Some(row)) = (unsafe { w.as_mut() }, unsafe { h.as_mut() }, unsafe { row.as_mut() }) else { return 0 };
    let Some(t) = tex::tbuf_rows(n, bpb, align) else { return 0 };
    (*w, *h, *row) = (t.w, t.h, t.row);
    c_int::from(t.packed)
}

#[unsafe(no_mangle)]
pub extern "C" fn nvn_bl_offset(x: u32, y: u32, z: u32, row_bytes: u32, rows: u32, th: c_uint, td: c_uint, switch2: c_int) -> u64 {
    Geom::laid(row_bytes, rows, th, td, switch2 != 0).map_or(0, |g| g.byte_offset(x, y, z))
}

/// # Safety
/// d is a valid description and the seven outputs writable, or null
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_deswizzle_geom(
    d: *const TexDesc,
    level: c_uint,
    layer: c_uint,
    row_bytes: *mut u32,
    rows: *mut u32,
    slices: *mut u32,
    base: *mut u64,
    th: *mut c_uint,
    td: *mut c_uint,
    bpb: *mut u32,
) -> c_int {
    // SAFETY: a texture object's description
    let Some(g) = (unsafe { image(d, level, layer) }) else { return -1 };
    // SAFETY: the caller's locals
    let outs = unsafe { (row_bytes.as_mut(), rows.as_mut(), slices.as_mut(), base.as_mut(), th.as_mut(), td.as_mut(), bpb.as_mut()) };
    let (Some(row_bytes), Some(rows), Some(slices), Some(base), Some(th), Some(td), Some(bpb)) = outs else { return -1 };
    (*row_bytes, *rows, *slices, *base, *th, *td, *bpb) = (g.row_bytes, g.rows, g.slices, g.base, g.th, g.td, g.bpb);
    0
}

/// # Safety
/// d valid; src..src+src_len readable, the bytes of the storage from byte src_at on; dst..dst+dst_len writable and touched by nothing else; no overlap
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_deswizzle_from(
    d: *const TexDesc,
    level: c_uint,
    layer: c_uint,
    src: *const u8,
    src_len: usize,
    src_at: u64,
    dst: *mut u8,
    dst_len: usize,
    pitch: usize,
) -> c_int {
    // SAFETY: a texture object's description
    let Some(g) = (unsafe { image(d, level, layer) }) else { return -1 };
    // SAFETY: the caller's storage or its gathered copy (the module comment says what a racing write does), and its own rows
    let (storage, rows) = unsafe { (input(src, src_len), output(dst, dst_len)) };
    status(swizzle::deswizzle_from(&g, storage, src_at, rows, pitch))
}

/// # Safety
/// As nvn_deswizzle_from, with the whole storage in src
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_deswizzle(
    d: *const TexDesc,
    level: c_uint,
    layer: c_uint,
    src: *const u8,
    src_len: usize,
    dst: *mut u8,
    dst_len: usize,
    pitch: usize,
) -> c_int {
    // SAFETY: the caller's contract
    unsafe { nvn_deswizzle_from(d, level, layer, src, src_len, 0, dst, dst_len, pitch) }
}

/// # Safety
/// d valid; src..src+src_len readable rows; dst..dst+dst_len the writable storage, which the host alone writes during the call; no overlap
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_swizzle(
    d: *const TexDesc,
    level: c_uint,
    layer: c_uint,
    src: *const u8,
    src_len: usize,
    pitch: usize,
    dst: *mut u8,
    dst_len: usize,
) -> c_int {
    // SAFETY: a texture object's description
    let Some(g) = (unsafe { image(d, level, layer) }) else { return -1 };
    // SAFETY: the caller's rows, and storage it has made writable (dm_guest_write_prepare) for a write the game asked for and waits on
    let (rows, storage) = unsafe { (input(src, src_len), output(dst, dst_len)) };
    status(swizzle::swizzle(&g, rows, pitch, storage))
}

/// # Safety
/// As nvn_swizzle
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_swizzle_region(
    d: *const TexDesc,
    level: c_uint,
    layer: c_uint,
    z: u32,
    x: u32,
    y: u32,
    wb: usize,
    hb: usize,
    src: *const u8,
    src_len: usize,
    pitch: usize,
    dst: *mut u8,
    dst_len: usize,
) -> c_int {
    // SAFETY: a texture object's description
    let Some(g) = (unsafe { image(d, level, layer) }) else { return -1 };
    // SAFETY: as nvn_swizzle; the rows are the game's, which waits for the write it asked for
    let (rows, storage) = unsafe { (input(src, src_len), output(dst, dst_len)) };
    status(swizzle::region_in(&g, [x, y, z], (wb, hb), rows, pitch, storage))
}

/// # Safety
/// As nvn_deswizzle_from; dst holds nx x ny blocks
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_deswizzle_pick(
    d: *const TexDesc,
    level: c_uint,
    layer: c_uint,
    src: *const u8,
    src_len: usize,
    src_at: u64,
    step: u32,
    dst: *mut u8,
    dst_len: usize,
    nx: u32,
    ny: u32,
) -> c_int {
    // SAFETY: a texture object's description
    let Some(g) = (unsafe { image(d, level, layer) }) else { return -1 };
    // SAFETY: as nvn_deswizzle_from
    let (storage, cells) = unsafe { (input(src, src_len), output(dst, dst_len)) };
    status(swizzle::pick(&g, storage, src_at, step, cells, nx, ny))
}

/// # Safety
/// d valid; tile..tile+tile_len readable; dst..dst+dst_len writable and touched by nothing else; wb and rows writable; no overlap
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_deswizzle_tile(
    d: *const TexDesc,
    level: c_uint,
    tx: u32,
    ty: u32,
    tile: *const u8,
    tile_len: usize,
    dst: *mut u8,
    dst_len: usize,
    pitch: usize,
    wb: *mut u32,
    rows: *mut u32,
) -> c_int {
    // SAFETY: the caller's locals
    let (Some(wb), Some(nrows)) = (unsafe { wb.as_mut() }, unsafe { rows.as_mut() }) else { return -1 };
    (*wb, *nrows) = (0, 0);
    // SAFETY: a texture object's description
    let Some(g) = (unsafe { image(d, level, 0) }) else { return -1 };
    // SAFETY: the host's copy of one tile and its staging rows
    let (tile, out) = unsafe { (input(tile, tile_len), output(dst, dst_len)) };
    let done = swizzle::tile(&g, tx, ty, tile, out, pitch);
    if let Ok(part) = done {
        (*wb, *nrows) = part;
    }
    status(done)
}

/// What nvn_deswizzle.c does with each run: not 0 to stop taking them
pub type Give = unsafe extern "C" fn(ctx: *mut c_void, run: Run) -> c_int;

/// # Safety
/// d valid; src as nvn_deswizzle_from; wpg..wpg+wpg_n readable or null; dst..dst+dst_len writable or null; give callable with ctx; nbytes writable
#[unsafe(no_mangle)]
pub unsafe extern "C" fn dm_tex_written(
    d: *const TexDesc,
    level: c_uint,
    layer: c_uint,
    src: *const u8,
    src_len: usize,
    src_at: u64,
    wpg: *const u8,
    wpg_base: usize,
    wpg_n: usize,
    page_shift: c_uint,
    dst: *mut u8,
    dst_len: usize,
    pitch: usize,
    give: Option<Give>,
    ctx: *mut c_void,
    nbytes: *mut u64,
) -> c_int {
    // SAFETY: a texture object's description and the caller's local
    let (Some(g), Some(give), Some(nbytes)) = (unsafe { image(d, level, layer) }, give, unsafe { nbytes.as_mut() }) else { return -1 };
    // SAFETY: as nvn_deswizzle_from; the page map is the caller's own array
    let (storage, marks) = unsafe { (input(src, src_len), input(wpg, wpg_n)) };
    let pages = Pages { written: marks, base: wpg_base as u64, storage: src.addr() as u64, shift: page_shift };
    // SAFETY: the caller's rows, which nothing else touches
    let rows = (!dst.is_null()).then(|| (unsafe { output(dst, dst_len) }, pitch));
    let mut stopped = false;
    let done = swizzle::written(&g, storage, src_at, (!wpg.is_null()).then_some(&pages), rows, |run| {
        // SAFETY: the caller's function and its context, as it handed them over
        stopped = stopped || unsafe { give(ctx, run) } != 0;
    });
    match done {
        Ok(bytes) if !stopped => {
            *nbytes = bytes;
            0
        }
        _ => -1,
    }
}

/// # Safety
/// As nvn_deswizzle_from; runs..runs+nruns readable or null
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvn_deswizzle_runs_copy(
    d: *const TexDesc,
    level: c_uint,
    layer: c_uint,
    src: *const u8,
    src_len: usize,
    src_at: u64,
    runs: *const Run,
    nruns: c_uint,
    dst: *mut u8,
    dst_len: usize,
    pitch: usize,
) -> c_int {
    // SAFETY: a texture object's description
    let Some(g) = (unsafe { image(d, level, layer) }) else { return -1 };
    // SAFETY: as nvn_deswizzle_from; the runs are the caller's own list
    let (storage, runs, rows) = unsafe { (input(src, src_len), input(runs, nruns as usize), output(dst, dst_len)) };
    status(swizzle::runs_copy(&g, storage, src_at, runs, rows, pitch))
}

#[cfg(test)]
mod tests {
    use super::*;
    use core::ptr;

    unsafe extern "C" fn keep(ctx: *mut c_void, run: Run) -> c_int {
        // SAFETY: the tests below hand a (Vec<Run>, usize): the runs taken, and how many may be
        let (runs, room) = unsafe { &mut *ctx.cast::<(Vec<Run>, usize)>() };
        if runs.len() == *room {
            return 1;
        }
        runs.push(run);
        0
    }

    #[test]
    fn a_round_trip_through_the_c_entry_points() {
        let d = TexDesc { target: 1, format: 0x25, width: 40, height: 12, depth: 1, levels: 3, ..TexDesc::default() };
        let mut l = TexLayout::default();
        let (mut row_bytes, mut rows, mut slices, mut base, mut th, mut td, mut bpb) = (0, 0, 0, 0, 0, 0, 0);
        // SAFETY: live locals
        let known = unsafe {
            nvn_tex_layout(&d, &mut l);
            nvn_deswizzle_geom(&d, 1, 0, &mut row_bytes, &mut rows, &mut slices, &mut base, &mut th, &mut td, &mut bpb)
        };
        assert_eq!((known, row_bytes, rows, slices, bpb), (0, 80, 6, 1, 4));
        // SAFETY: a live description
        assert_eq!(base, unsafe { nvn_tex_level_offset(&d, 1) });
        let (mut storage, pitch) = (vec![0u8; l.size as usize], 96);
        let image: Vec<u8> = (0..5 * pitch + 80).map(|i| i as u8).collect();
        let mut back = vec![0xEE; image.len()];
        // SAFETY: live vectors with their lengths
        let (wrote, read) = unsafe {
            (
                nvn_swizzle(&d, 1, 0, image.as_ptr(), image.len(), pitch, storage.as_mut_ptr(), storage.len()),
                nvn_deswizzle(&d, 1, 0, storage.as_ptr(), storage.len(), back.as_mut_ptr(), back.len(), pitch),
            )
        };
        assert_eq!((wrote, read), (0, 0));
        assert!(back.chunks(pitch).zip(image.chunks(pitch)).all(|(got, want)| got[..80] == want[..80] && got[80..].iter().all(|&b| b == 0xEE)));

        // one block of row 2 written alone, as WriteTexels does
        let (texel, at) = ([1u8, 2, 3, 4], nvn_bl_offset(20, 2, 0, 80, 6, th, td, 0));
        // SAFETY: live buffers with their lengths
        let (part, outside, short) = unsafe {
            (
                nvn_swizzle_region(&d, 1, 0, 0, 20, 2, 4, 1, texel.as_ptr(), 4, 4, storage.as_mut_ptr(), storage.len()),
                nvn_swizzle_region(&d, 1, 0, 0, 80, 2, 4, 1, texel.as_ptr(), 4, 4, storage.as_mut_ptr(), storage.len()),
                nvn_swizzle_region(&d, 1, 0, 0, 20, 2, 4, 1, texel.as_ptr(), 4, 4, storage.as_mut_ptr(), base as usize),
            )
        };
        assert_eq!((part, outside, short), (0, -1, -1));
        assert_eq!(storage[(base + at) as usize..][..4], texel);

        // every piece in one run a row; a list that stops taking runs fails the read
        let (mut taken, mut bytes) = ((Vec::<Run>::new(), usize::MAX), 0);
        // SAFETY: live buffers with their lengths; keep is handed what it expects
        let all = unsafe {
            let ctx = ptr::from_mut(&mut taken).cast();
            dm_tex_written(&d, 1, 0, storage.as_ptr(), storage.len(), 0, ptr::null(), 0, 0, 14, ptr::null_mut(), 0, 0, Some(keep), ctx, &mut bytes)
        };
        assert_eq!((all, bytes, taken.0.len()), (0, 480, 6));
        let mut copied = vec![0xEE; image.len()];
        // SAFETY: live buffers with their lengths
        let copy =
            unsafe { nvn_deswizzle_runs_copy(&d, 1, 0, storage.as_ptr(), storage.len(), 0, taken.0.as_ptr(), 6, copied.as_mut_ptr(), copied.len(), pitch) };
        assert_eq!(copy, 0);
        assert_eq!(copied[2 * pitch + 20..][..4], texel);
        let (mut few, mut bytes) = ((Vec::<Run>::new(), 2usize), 7);
        // SAFETY: as above
        let stopped = unsafe {
            let ctx = ptr::from_mut(&mut few).cast();
            dm_tex_written(&d, 1, 0, storage.as_ptr(), storage.len(), 0, ptr::null(), 0, 0, 14, ptr::null_mut(), 0, 0, Some(keep), ctx, &mut bytes)
        };
        assert_eq!((stopped, bytes, few.0.len()), (-1, 7, 2));
    }

    #[test]
    fn null_pointers_and_short_buffers_are_refused() {
        let d = TexDesc { target: 1, format: 0x25, width: 16, height: 16, depth: 1, levels: 1, ..TexDesc::default() };
        let (storage, mut rows, mut out) = (vec![0u8; 1024], vec![0xEEu8; 1024], [7u32; 3]);
        let (mut tiles, mut bw) = ([7u32; 2], 0);
        // SAFETY: null pointers, which every entry point takes, and live buffers with their lengths
        unsafe {
            nvn_tex_layout(ptr::null(), ptr::null_mut());
            nvn_tex_level_tiles(&d, 0, ptr::null_mut(), &mut tiles[1]);
            assert_eq!((nvn_tex_level_offset(ptr::null(), 0), nvn_tex_level_gobs(ptr::null(), 0)), (0, 0));
            assert_eq!((nvn_fmt_bpb(0x25, &mut bw, ptr::null_mut()), bw), (4, 1));
            assert_eq!(nvn_tex_sparse_tiles(&d, &mut out[0], ptr::null_mut(), &mut out[2]), 0);
            assert_eq!(nvn_tbuf_rows(100, 4, 4, &mut out[0], &mut out[1], ptr::null_mut()), 0);
            assert_eq!(nvn_tbuf_rows(100, 4, 4, &mut out[0], &mut out[1], &mut out[2]), 1);
            assert_eq!(out, [100, 1, 400]);
            assert_eq!(
                nvn_deswizzle_geom(&d, 0, 0, &mut out[0], &mut out[1], &mut out[2], ptr::null_mut(), ptr::null_mut(), ptr::null_mut(), ptr::null_mut()),
                -1
            );
            assert_eq!(nvn_deswizzle(ptr::null(), 0, 0, storage.as_ptr(), 1024, rows.as_mut_ptr(), 1024, 64), -1);
            assert_eq!(nvn_deswizzle(&d, 0, 0, ptr::null(), 1024, rows.as_mut_ptr(), 1024, 64), -1);
            assert_eq!(nvn_deswizzle(&d, 0, 0, storage.as_ptr(), 1024, ptr::null_mut(), 1024, 64), -1);
            assert_eq!(nvn_deswizzle(&d, 0, 0, storage.as_ptr(), 1023, rows.as_mut_ptr(), 1024, 64), -1);
            assert_eq!(nvn_deswizzle(&d, 1, 0, storage.as_ptr(), 1024, rows.as_mut_ptr(), 1024, 64), -1);
            assert_eq!(nvn_swizzle(&d, 0, 0, storage.as_ptr(), 1023, 64, rows.as_mut_ptr(), 1024), -1);
            assert_eq!(nvn_deswizzle_pick(&d, 0, 0, storage.as_ptr(), 1024, 0, 4, rows.as_mut_ptr(), 63, 4, 4), -1);
            assert_eq!(nvn_deswizzle_tile(&d, 0, 0, 0, storage.as_ptr(), 1024, rows.as_mut_ptr(), 1024, 64, ptr::null_mut(), &mut out[0]), -1);
            assert_eq!(nvn_deswizzle_runs_copy(&d, 0, 0, storage.as_ptr(), 1024, 0, &Run { z: 0, y: 16, j0: 0, n: 1 }, 1, rows.as_mut_ptr(), 1024, 64), -1);
            let mut bytes = 0;
            assert_eq!(
                dm_tex_written(&d, 0, 0, storage.as_ptr(), 1024, 0, ptr::null(), 0, 0, 14, ptr::null_mut(), 0, 0, None, ptr::null_mut(), &mut bytes),
                -1
            );
            assert_eq!(nvn_bl_offset(0, 0, 0, 64, 8, 16, 0, 0), 0);
        }
        assert!(tiles == [7, 7] && rows.iter().all(|&b| b == 0xEE));
    }
}
