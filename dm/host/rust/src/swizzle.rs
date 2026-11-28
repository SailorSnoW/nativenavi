//! Copies between block-linear storage and rows of bytes (dm/gfx/tex/nvn_deswizzle.h; the addressing is deko3d's and Ryujinx's BlockLinearLayout): a whole image either way, the middle blocks of a level's cells,
//! one tile of a sparse level, and the pieces of the host pages written since a stamp. A row is copied in 16-byte pieces: 16 bytes of a row lie
//! together in a GOB in both orders. The storage and the rows are slices, and every function checks both before it copies, so a refusal leaves
//! them untouched. Safe code only: tex_ffi.rs talks to the C.

use crate::tex::{Geom, KOX, KOY, PIECE};

/// A GOB order's four piece offsets, as constants the compiler folds into the copies.
trait Order {
    const KOX: [usize; 4];
    const KOY: [usize; 8];
    /// Bytes of a GOB from a row's first piece to the end of its last.
    const SPAN: usize = Self::KOX[3] + PIECE;
}

const fn offsets(of: &[u64; 8]) -> [usize; 8] {
    let (mut out, mut i) = ([0; 8], 0);
    while i < 8 {
        out[i] = of[i] as usize;
        i += 1;
    }
    out
}

struct X1;
struct Switch2;

impl Order for X1 {
    const KOX: [usize; 4] = [KOX[0][0] as usize, KOX[0][1] as usize, KOX[0][2] as usize, KOX[0][3] as usize];
    const KOY: [usize; 8] = offsets(&KOY[0]);
}

impl Order for Switch2 {
    const KOX: [usize; 4] = [KOX[1][0] as usize, KOX[1][1] as usize, KOX[1][2] as usize, KOX[1][3] as usize];
    const KOY: [usize; 8] = offsets(&KOY[1]);
}

/// Copies pieces `j0..j1` of a row out of `gobs`, the storage from the row's first byte on, where the row's GOB columns lie
/// `block` bytes apart. A whole column is 64 bytes of the row against one `SPAN` of storage: two slices of fixed size, so their
/// four copies need no check and no length.
fn pieces_out<O: Order>(row: &mut [u8], gobs: &[u8], block: usize, j0: usize, j1: usize) -> Result<(), Error> {
    let one = |row: &mut [u8], j: usize| {
        let piece = row.get_mut(j * PIECE..).ok_or(Error::Rows)?;
        let (n, so) = (piece.len().min(PIECE), (j >> 2) * block + O::KOX[j & 3]);
        piece[..n].copy_from_slice(gobs.get(so..so + n).ok_or(Error::Storage)?);
        Ok(())
    };
    let (c0, c1) = (j0.div_ceil(4), (j1 / 4).min(row.len() / 64));
    if c0 >= c1 {
        return (j0..j1).try_for_each(|j| one(row, j));
    }
    (j0..c0 * 4).try_for_each(|j| one(row, j))?;
    // every column but perhaps the last has a whole block of storage behind it: two exact iterators, one tight loop
    let whole = gobs.get(c0 * block..).ok_or(Error::Storage)?.chunks_exact(block);
    let c1 = c1.min(c0 + whole.len());
    let (cols, _) = row[c0 * 64..c1 * 64].as_chunks_mut::<64>();
    for (out, gob) in cols.iter_mut().zip(whole) {
        let gob = gob.get(..O::SPAN).ok_or(Error::Storage)?;
        for k in 0..4 {
            out[k * PIECE..(k + 1) * PIECE].copy_from_slice(&gob[O::KOX[k]..O::KOX[k] + PIECE]);
        }
    }
    (c1 * 4..j1).try_for_each(|j| one(row, j))
}

/// Reads a whole row out of `gobs`: [`pieces_out`] for all of a row, without the ends a run of pieces has. A full read calls it
/// for every row, and on rows of a few columns what a call costs before its loop is what the read costs.
#[inline]
fn row_out<O: Order>(row: &mut [u8], gobs: &[u8], block: usize) -> Result<(), Error> {
    let (cols, tail) = row.as_chunks_mut::<64>();
    let mut src = gobs.chunks(block);
    for out in cols {
        let gob = src.next().and_then(|gob| gob.get(..O::SPAN)).ok_or(Error::Storage)?;
        for k in 0..4 {
            out[k * PIECE..(k + 1) * PIECE].copy_from_slice(&gob[O::KOX[k]..O::KOX[k] + PIECE]);
        }
    }
    if !tail.is_empty() {
        let gob = src.next().ok_or(Error::Storage)?;
        for (k, piece) in tail.chunks_mut(PIECE).enumerate() {
            piece.copy_from_slice(gob.get(O::KOX[k]..O::KOX[k] + piece.len()).ok_or(Error::Storage)?);
        }
    }
    Ok(())
}

/// Writes a whole row into `gobs`, as [`row_out`] reads one.
fn row_in<O: Order>(row: &[u8], gobs: &mut [u8], block: usize) -> Result<(), Error> {
    let (cols, tail) = row.as_chunks::<64>();
    let mut dst = gobs.chunks_mut(block);
    for src in cols {
        let gob = dst.next().and_then(|gob| gob.get_mut(..O::SPAN)).ok_or(Error::Storage)?;
        for k in 0..4 {
            gob[O::KOX[k]..O::KOX[k] + PIECE].copy_from_slice(&src[k * PIECE..(k + 1) * PIECE]);
        }
    }
    if !tail.is_empty() {
        let gob = dst.next().ok_or(Error::Storage)?;
        for (k, piece) in tail.chunks(PIECE).enumerate() {
            gob.get_mut(O::KOX[k]..O::KOX[k] + piece.len()).ok_or(Error::Storage)?.copy_from_slice(piece);
        }
    }
    Ok(())
}

/// Writes the whole columns of the eight rows of a row of GOBs, which `band` holds `pitch` apart: a GOB is 512 bytes of storage
/// written once, front to back, where eight passes over the rows would each come back to it. Measured a quarter faster than row by
/// row for writes, and no faster for reads, which stay row by row.
fn gobs_in<O: Order>(band: &[u8], pitch: usize, cols: usize, gobs: &mut [u8], block: usize) -> Result<(), Error> {
    let mut rows = band.chunks(pitch);
    let rows: [&[u8]; 8] = core::array::from_fn(|_| rows.next().unwrap_or_default());
    let mut cells: [&[[u8; 64]]; 8] = Default::default();
    for (cells, row) in cells.iter_mut().zip(rows) {
        *cells = row.get(..cols * 64).ok_or(Error::Rows)?.as_chunks().0;
    }
    let mut dst = gobs.chunks_mut(block);
    for c in 0..cols {
        let gob: &mut [u8; 512] = dst.next().and_then(|gob| gob.first_chunk_mut()).ok_or(Error::Storage)?;
        for (r, row) in cells.iter().enumerate() {
            let src = &row[c];
            for k in 0..4 {
                gob[O::KOY[r] + O::KOX[k]..O::KOY[r] + O::KOX[k] + PIECE].copy_from_slice(&src[k * PIECE..(k + 1) * PIECE]);
            }
        }
    }
    Ok(())
}

/// Rows `y..y + n` of slice `z` are one row of GOBs with whole columns: `n` is 8 then, else 1.
fn band(g: &Geom, y: u32, cols: usize) -> u32 {
    if y.is_multiple_of(8) && g.rows - y >= 8 && cols != 0 { 8 } else { 1 }
}

fn rows_out<O: Order>(g: &Geom, bl: &[u8], dst: &mut [u8], pitch: usize) -> Result<(), Error> {
    let block = g.block() as usize;
    for z in 0..g.slices {
        for y in 0..g.rows {
            let at = row_at(g, z, y, pitch);
            let row = dst.get_mut(at..at + g.row_bytes as usize).ok_or(Error::Rows)?;
            row_out::<O>(row, bl.get(g.row_offset(z, y) as usize..).ok_or(Error::Storage)?, block)?;
        }
    }
    Ok(())
}

fn rows_in<O: Order>(g: &Geom, src: &[u8], pitch: usize, bl: &mut [u8]) -> Result<(), Error> {
    let (block, row_bytes) = (g.block() as usize, g.row_bytes as usize);
    let cols = row_bytes / 64;
    for z in 0..g.slices {
        let mut y = 0;
        while y < g.rows {
            let (n, at) = (band(g, y, cols), row_at(g, z, y, pitch));
            if n == 8 {
                let rows = src.get(at..at + 7 * pitch + row_bytes).ok_or(Error::Rows)?;
                gobs_in::<O>(rows, pitch, cols, bl.get_mut(g.row_offset(z, y) as usize..).ok_or(Error::Storage)?, block)?;
            }
            for y in y..y + n {
                let at = row_at(g, z, y, pitch);
                let row = src.get(at..at + row_bytes).ok_or(Error::Rows)?;
                let from = if n == 8 { cols * 64 } else { 0 };
                if from < row_bytes {
                    let gobs = bl.get_mut(g.row_offset(z, y) as usize + (from / 64) * block..).ok_or(Error::Storage)?;
                    row_in::<O>(&row[from..], gobs, block)?;
                }
            }
            y += n;
        }
    }
    Ok(())
}

fn to_rows(g: &Geom, bl: &[u8], dst: &mut [u8], pitch: usize) -> Result<(), Error> {
    if g.row_bytes == 0 {
        return Ok(()); // rows of no bytes need no buffer, so nothing else bounds their count
    }
    if g.switch2 { rows_out::<Switch2>(g, bl, dst, pitch) } else { rows_out::<X1>(g, bl, dst, pitch) }
}

fn to_storage(g: &Geom, src: &[u8], pitch: usize, bl: &mut [u8]) -> Result<(), Error> {
    if g.row_bytes == 0 {
        return Ok(());
    }
    if g.switch2 { rows_in::<Switch2>(g, src, pitch, bl) } else { rows_in::<X1>(g, src, pitch, bl) }
}

/// Why a copy was refused.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Error {
    /// The function does not read this kind of image.
    Unsupported,
    /// The rows are closer together than a row is long.
    Pitch,
    /// The image starts before the byte the storage slice starts at.
    Before,
    /// The storage slice ends before the image does.
    Storage,
    /// The buffer of rows is too short.
    Rows,
    /// A run names a row or a piece the image does not have.
    Run,
}

/// The part of `storage`, which starts at byte `at` of the texture's storage, from the image's start on; checked to hold the image.
fn storage_of<'a>(g: &Geom, storage: &'a [u8], at: u64) -> Result<&'a [u8], Error> {
    let start = usize::try_from(g.base.checked_sub(at).ok_or(Error::Before)?).map_err(|_| Error::Storage)?;
    let bl = storage.get(start..).ok_or(Error::Storage)?;
    if g.extent().is_none_or(|n| n > bl.len()) {
        return Err(Error::Storage);
    }
    Ok(bl)
}

/// Checks that `len` bytes of rows `pitch` apart hold the image.
fn rows_fit(g: &Geom, len: usize, pitch: usize) -> Result<(), Error> {
    match g.linear_len(pitch) {
        None => Err(Error::Pitch),
        Some(n) if n > len => Err(Error::Rows),
        Some(_) => Ok(()),
    }
}

fn checked<'a>(g: &Geom, storage: &'a [u8], at: u64, rows_len: usize, pitch: usize) -> Result<&'a [u8], Error> {
    if pitch < g.row_bytes as usize {
        return Err(Error::Pitch);
    }
    let bl = storage_of(g, storage, at)?;
    rows_fit(g, rows_len, pitch)?;
    Ok(bl)
}

/// Where row `y` of slice `z` starts in a buffer of rows.
fn row_at(g: &Geom, z: u32, y: u32, pitch: usize) -> usize {
    (z as usize * g.rows as usize + y as usize) * pitch
}

/// Reads image `g` out of the texture's `storage` into `dst`, block rows `pitch` bytes apart; a 3D level's
/// slice `k` starts at row `k` times the level's block rows.
///
/// # Errors
/// [`Error`] says which buffer or argument does not fit; nothing is copied then.
#[cfg(test)]
pub(crate) fn deswizzle(g: &Geom, storage: &[u8], dst: &mut [u8], pitch: usize) -> Result<(), Error> {
    deswizzle_from(g, storage, 0, dst, pitch)
}

/// [`deswizzle`] from a slice that starts at byte `at` of the texture's storage: a sparse texture's mip tail gathered on its own.
///
/// # Errors
/// As [`deswizzle`], and [`Error::Before`] when the image starts before `at`.
pub(crate) fn deswizzle_from(g: &Geom, storage: &[u8], at: u64, dst: &mut [u8], pitch: usize) -> Result<(), Error> {
    let bl = checked(g, storage, at, dst.len(), pitch)?;
    to_rows(g, bl, dst, pitch)
}

/// Writes the rows of `src`, `pitch` bytes apart, as image `g` into the texture's `storage`.
///
/// # Errors
/// [`Error`] says which buffer or argument does not fit; nothing is written then.
pub(crate) fn swizzle(g: &Geom, src: &[u8], pitch: usize, storage: &mut [u8]) -> Result<(), Error> {
    let start = checked(g, storage, 0, src.len(), pitch).map(|bl| storage.len() - bl.len())?;
    to_storage(g, src, pitch, &mut storage[start..])
}

/// Writes `size.1` rows of `size.0` bytes of `src`, `pitch` bytes apart, at byte `at[0]` of block row `at[1]` of slice `at[2]` of image `g`.
///
/// # Errors
/// [`Error::Rows`] for a region outside the image or rows `src` does not hold, [`Error::Storage`] when the storage does not hold the image; nothing is
/// written then.
pub(crate) fn region_in(g: &Geom, at: [u32; 3], size: (usize, usize), src: &[u8], pitch: usize, storage: &mut [u8]) -> Result<(), Error> {
    let ([x, y, z], (width, rows)) = (at, size);
    let within = |from: u32, n: usize, all: u32| (from as usize).checked_add(n).is_some_and(|end| end <= all as usize);
    let held = rows.saturating_sub(1).checked_mul(pitch).and_then(|n| n.checked_add(width));
    if z >= g.slices || !within(x, width, g.row_bytes) || !within(y, rows, g.rows) || held.is_none_or(|n| n > src.len()) {
        return Err(Error::Rows);
    }
    let start = storage_of(g, storage, 0).map(|bl| storage.len() - bl.len())?;
    let bl = &mut storage[start..];
    for (r, y) in (0..rows).zip(y..) {
        let (mut left, mut x) = (src.get(r * pitch..r * pitch + width).ok_or(Error::Rows)?, x);
        while !left.is_empty() {
            // a row's bytes are contiguous up to the next multiple of 16
            let (piece, rest) = left.split_at(left.len().min(PIECE - x as usize % PIECE));
            let to = g.byte_offset(x, y, z) as usize;
            bl.get_mut(to..to + piece.len()).ok_or(Error::Storage)?.copy_from_slice(piece);
            (left, x) = (rest, x + piece.len() as u32);
        }
    }
    Ok(())
}

/// Reads the middle block of each `step` by `step` cell, `nx` by `ny` of them, into `dst`: a small picture of a level too large to
/// read whole. Only for blocks of 1, 2, 4, 8 or 16 bytes and levels of one slice.
///
/// # Errors
/// [`Error::Unsupported`] for other blocks, a 3D level or a zero `step`; [`Error::Rows`] when `dst` is shorter than `nx * ny` blocks.
pub(crate) fn pick(g: &Geom, storage: &[u8], at: u64, step: u32, dst: &mut [u8], nx: u32, ny: u32) -> Result<(), Error> {
    if step == 0 || g.slices != 1 || g.bpb > 16 || !g.bpb.is_power_of_two() {
        return Err(Error::Unsupported);
    }
    let (Some(last_x), Some(last_y)) = ((g.row_bytes / g.bpb).checked_sub(1), g.rows.checked_sub(1)) else {
        return Err(Error::Unsupported);
    };
    let bl = storage_of(g, storage, at)?;
    let bpb = g.bpb as usize;
    if (nx as usize).checked_mul(ny as usize).and_then(|n| n.checked_mul(bpb)).is_none_or(|n| n > dst.len()) {
        return Err(Error::Rows);
    }
    let mid = |i: u32, last: u32| i.wrapping_mul(step).wrapping_add(step / 2).min(last);
    let cells = (0..ny).flat_map(|j| (0..nx).map(move |i| (i, j)));
    for ((i, j), out) in cells.zip(dst.chunks_exact_mut(bpb)) {
        let at = g.byte_offset(mid(i, last_x) * g.bpb, mid(j, last_y), 0) as usize;
        out.copy_from_slice(bl.get(at..at + bpb).ok_or(Error::Storage)?);
    }
    Ok(())
}

/// Reads the 64 KB tile (`tx`, `ty`) of `g`, a level of a sparse texture, out of `tile` into `dst`, rows `pitch` bytes apart, and returns
/// the bytes a row and the rows of the part inside the level: (0, 0) for a tile past it.
///
/// A tiled level is padded to whole tiles, each one block row of `128 >> th` GOB columns, so a tile is a block-linear surface of
/// its own.
///
/// # Errors
/// [`Error::Unsupported`] for a 3D level or blocks deeper than one GOB or higher than 128.
pub(crate) fn tile(g: &Geom, tx: u32, ty: u32, tile: &[u8], dst: &mut [u8], pitch: usize) -> Result<(u32, u32), Error> {
    if g.td != 0 || g.slices != 1 || g.th > 7 {
        return Err(Error::Unsupported);
    }
    let (tile_bytes, tile_rows) = ((128u32 >> g.th) * 64, 8u32 << g.th);
    let (x0, y0) = (tx.wrapping_mul(tile_bytes), ty.wrapping_mul(tile_rows));
    if x0 >= g.row_bytes || y0 >= g.rows {
        return Ok((0, 0));
    }
    let part = Geom { row_bytes: (g.row_bytes - x0).min(tile_bytes), rows: (g.rows - y0).min(tile_rows), base: 0, row_laid: tile_bytes, ..*g };
    let bl = checked(&part, tile, 0, dst.len(), pitch)?;
    to_rows(&part, bl, dst, pitch)?;
    Ok((part.row_bytes, part.rows))
}

/// `n` consecutive pieces of block row `y` of slice `z`, from piece `j0`.
#[repr(C)]
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub(crate) struct Run {
    /// Slice.
    pub(crate) z: u32,
    /// Block row.
    pub(crate) y: u32,
    /// First piece.
    pub(crate) j0: u32,
    /// How many pieces.
    pub(crate) n: u32,
}

/// Which host pages were written: one byte a page.
#[derive(Debug, Clone, Copy)]
pub(crate) struct Pages<'a> {
    /// Not zero for a written page.
    pub(crate) written: &'a [u8],
    /// The address of the first page of `written`.
    pub(crate) base: u64,
    /// The address the storage slice starts at.
    pub(crate) storage: u64,
    /// log2 of the host's page size.
    pub(crate) shift: u32,
}

impl Pages<'_> {
    /// The page of the storage byte at `offset`, when the map covers it.
    fn page(&self, offset: usize) -> Option<usize> {
        let page = self.storage.wrapping_add(offset as u64).checked_sub(self.base)? >> (self.shift & 63);
        usize::try_from(page).ok().filter(|&p| p < self.written.len())
    }

    fn marked(&self, page: Option<usize>) -> bool {
        page.is_some_and(|p| self.written[p] != 0)
    }
}

/// Gathers the pieces that are read into runs and counts their bytes.
struct Runs<F: FnMut(Run)> {
    cur: Run,
    bytes: u64,
    row_bytes: u32,
    give: F,
}

impl<F: FnMut(Run)> Runs<F> {
    /// `n` pieces of row `y` of slice `z` from piece `j` were read.
    fn add(&mut self, z: u32, y: u32, j: u32, n: u32) {
        self.bytes += u64::from(self.row_bytes).min(u64::from(j + n) * PIECE as u64) - u64::from(j) * PIECE as u64;
        if self.cur.n != 0 && self.cur.z == z && self.cur.y == y && self.cur.j0 + self.cur.n == j {
            self.cur.n += n;
        } else {
            self.end();
            self.cur = Run { z, y, j0: j, n };
        }
    }

    fn end(&mut self) {
        if self.cur.n != 0 {
            (self.give)(self.cur);
        }
        self.cur.n = 0;
    }
}

/// Reads the pieces of image `g` that lie in written pages (all of them without `pages`) out of `storage`,
/// which starts at byte `at` of the texture's storage. Each run of consecutive pieces of a row goes to `run`; with `dst`, a buffer
/// and its row pitch, the pieces are also copied to their place in it. Returns the bytes of the pieces.
///
/// # Errors
/// As [`crate::swizzle::deswizzle_from`]; nothing is copied and no run is given then.
pub(crate) fn written(
    g: &Geom,
    storage: &[u8],
    at: u64,
    pages: Option<&Pages>,
    mut dst: Option<(&mut [u8], usize)>,
    run: impl FnMut(Run),
) -> Result<u64, Error> {
    let bl = match &dst {
        Some((rows, pitch)) => checked(g, storage, at, rows.len(), *pitch)?,
        None => storage_of(g, storage, at)?,
    };
    if g.row_bytes == 0 {
        return Ok(0);
    }
    let first = storage.len() - bl.len();
    let (pieces, block, span) = (g.pieces(), g.block() as usize, if g.switch2 { Switch2::SPAN } else { X1::SPAN });
    let mut runs = Runs { cur: Run::default(), bytes: 0, row_bytes: g.row_bytes, give: run };
    for z in 0..g.slices {
        for y in 0..g.rows {
            let yb = g.row_offset(z, y) as usize;
            let mut read = |runs: &mut Runs<_>, j: u32, n: u32| -> Result<(), Error> {
                if let Some((rows, pitch)) = &mut dst {
                    let at = row_at(g, z, y, *pitch);
                    let (row, gobs) = (rows.get_mut(at..at + g.row_bytes as usize).ok_or(Error::Rows)?, bl.get(yb..).ok_or(Error::Storage)?);
                    copy(g, row, gobs, j, j + n)?;
                }
                runs.add(z, y, j, n);
                Ok(())
            };
            let Some(pages) = pages else {
                read(&mut runs, 0, pieces)?;
                continue;
            };
            // a GOB column's pieces of this row lie within `span` bytes: nearly always in one page, which answers for all of them
            for j in (0..pieces).step_by(4) {
                let (n, gob) = ((pieces - j).min(4), first + yb + (j as usize >> 2) * block);
                let (lo, hi) = (pages.page(gob), pages.page(gob + span - 1));
                if lo == hi {
                    if pages.marked(lo) {
                        read(&mut runs, j, n)?;
                    }
                    continue;
                }
                for j in j..j + n {
                    if pages.marked(pages.page(first + yb + g.piece_in_row(j as usize) as usize)) {
                        read(&mut runs, j, 1)?;
                    }
                }
            }
        }
    }
    runs.end();
    Ok(runs.bytes)
}

/// Copies pieces `j0..j1` of a row out of `gobs`, the storage from the row's first byte on.
fn copy(g: &Geom, row: &mut [u8], gobs: &[u8], j0: u32, j1: u32) -> Result<(), Error> {
    let (block, j0, j1) = (g.block() as usize, j0 as usize, j1 as usize);
    if g.switch2 { pieces_out::<Switch2>(row, gobs, block, j0, j1) } else { pieces_out::<X1>(row, gobs, block, j0, j1) }
}

/// Copies the pieces of `runs`, made by [`written`] for the same image, out of `storage` to their place in `dst`.
///
/// # Errors
/// As [`crate::swizzle::deswizzle_from`], and [`Error::Run`] for a run outside the image; nothing is copied then.
pub(crate) fn runs_copy(g: &Geom, storage: &[u8], at: u64, runs: &[Run], dst: &mut [u8], pitch: usize) -> Result<(), Error> {
    let bl = checked(g, storage, at, dst.len(), pitch)?;
    if runs.iter().any(|r| r.z >= g.slices || r.y >= g.rows || r.j0.checked_add(r.n).is_none_or(|end| end > g.pieces())) {
        return Err(Error::Run);
    }
    for r in runs {
        let at = row_at(g, r.z, r.y, pitch);
        let (row, gobs) = (dst.get_mut(at..at + g.row_bytes as usize).ok_or(Error::Rows)?, bl.get(g.row_offset(r.z, r.y) as usize..).ok_or(Error::Storage)?);
        copy(g, row, gobs, r.j0, r.j0 + r.n)?;
    }
    Ok(())
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::tex::{TexDesc, layout};

    fn tex(target: i32, format: i32, width: u32, height: u32, depth: u32, levels: u32) -> TexDesc {
        TexDesc { target, format, width, height, depth, levels, ..TexDesc::default() }
    }

    fn image(d: &TexDesc, level: u32, layer: u32) -> Geom {
        Geom::of(d, level, layer).unwrap()
    }

    fn noise(n: usize) -> Vec<u8> {
        (0..n).map(|i| (i * 131 + (i >> 8) + 7) as u8).collect()
    }

    #[test]
    fn a_round_trip_keeps_every_byte_and_touches_nothing_else() {
        let descs = [
            tex(1, 0x25, 100, 60, 1, 4),
            tex(2, 0x25, 40, 30, 20, 3),
            tex(8, 0x42, 64, 64, 0, 7),
            tex(1, 0x19, 77, 33, 1, 1),
            tex(3, 0x05, 50, 3, 0, 2),
            TexDesc { gob_order: 1, ..tex(1, 0x25, 100, 60, 1, 4) },
            TexDesc { flags: 0x20, ..tex(1, 0x25, 300, 300, 1, 5) },
        ];
        for d in descs {
            let l = layout(&d);
            let mut storage = vec![0xEE; l.size as usize];
            let mut expect = Vec::new();
            for layer in 0..l.layers {
                for level in 0..d.levels {
                    let g = Geom::of(&d, level, layer).unwrap();
                    let pitch = g.row_bytes as usize + 24;
                    let rows = noise(g.linear_len(pitch).unwrap() + level as usize + layer as usize);
                    swizzle(&image(&d, level, layer), &rows, pitch, &mut storage).unwrap();
                    expect.push((level, layer, pitch, rows));
                }
            }
            for (level, layer, pitch, rows) in expect {
                let g = Geom::of(&d, level, layer).unwrap();
                let mut back = vec![0xEE; rows.len()];
                deswizzle(&image(&d, level, layer), &storage, &mut back, pitch).unwrap();
                for (y, (a, b)) in back.chunks(pitch).zip(rows.chunks(pitch)).enumerate() {
                    let n = (g.row_bytes as usize).min(a.len());
                    assert_eq!(a[..n], b[..n], "{d:?} {level} {layer} row {y}");
                    assert!(a[n..].iter().all(|&x| x == 0xEE), "between the rows");
                }
            }
        }
    }

    #[test]
    fn short_buffers_are_refused_before_anything_is_copied() {
        let d = tex(1, 0x25, 100, 60, 1, 2);
        let g = Geom::of(&d, 1, 0).unwrap();
        let storage = noise(layout(&d).size as usize);
        let need = g.linear_len(200).unwrap();
        let mut dst = vec![0xEE; need];
        assert_eq!(deswizzle(&image(&d, 1, 0), &storage, &mut dst[..need - 1], 200), Err(Error::Rows));
        assert_eq!(deswizzle(&image(&d, 1, 0), &storage, &mut dst, 199), Err(Error::Pitch));
        let end = g.base as usize + g.extent().unwrap();
        assert_eq!(deswizzle(&image(&d, 1, 0), &storage[..end - 1], &mut dst, 200), Err(Error::Storage));
        assert_eq!(deswizzle(&image(&d, 1, 0), &storage[..10], &mut dst, 200), Err(Error::Storage));
        assert!(dst.iter().all(|&x| x == 0xEE));
        assert_eq!(deswizzle(&image(&d, 1, 0), &storage[..end], &mut dst, 200), Ok(()));
        let mut small = vec![0xEE; end - 1];
        assert_eq!(swizzle(&image(&d, 1, 0), &dst, 200, &mut small), Err(Error::Storage));
        assert_eq!(swizzle(&image(&d, 1, 0), &dst[..need - 1], 200, &mut small), Err(Error::Storage));
        assert!(small.iter().all(|&x| x == 0xEE));
        let mut whole = vec![0; end];
        assert_eq!(swizzle(&image(&d, 1, 0), &dst[..need - 1], 200, &mut whole), Err(Error::Rows));
    }

    #[test]
    fn a_region_is_written_where_the_whole_level_puts_it() {
        for (d, level) in
            [(tex(1, 0x25, 100, 60, 1, 3), 0), (tex(1, 0x25, 100, 60, 1, 3), 2), (tex(2, 0x25, 40, 24, 12, 1), 0), (tex(1, 0x49, 67, 35, 1, 1), 0)]
        {
            let (g, l) = (image(&d, level, 0), layout(&d));
            let pitch = g.row_bytes as usize;
            let mut rows = noise(g.linear_len(pitch).unwrap());
            let (mut whole, mut part) = (vec![0; l.size as usize], vec![0; l.size as usize]);
            swizzle(&g, &rows, pitch, &mut part).unwrap();
            let (x, y, z) = (g.bpb * 3, g.rows / 3, g.slices / 2);
            let (width, n) = ((g.row_bytes - x - g.bpb) as usize, (g.rows - y - 1) as usize);
            let new: Vec<u8> = noise((n - 1) * (width + 5) + width).iter().map(|b| !b).collect();
            for r in 0..n {
                let to = row_at(&g, z, y + r as u32, pitch) + x as usize;
                rows[to..to + width].copy_from_slice(&new[r * (width + 5)..][..width]);
            }
            swizzle(&g, &rows, pitch, &mut whole).unwrap();
            region_in(&g, [x, y, z], (width, n), &new, width + 5, &mut part).unwrap();
            assert!(whole == part);
            let before = part.clone();
            assert_eq!(region_in(&g, [x + g.bpb + 1, y, z], (width, n), &new, width + 5, &mut part), Err(Error::Rows));
            assert_eq!(region_in(&g, [x, y + 2, z], (width, n), &new, width + 5, &mut part), Err(Error::Rows));
            assert_eq!(region_in(&g, [x, y, g.slices], (width, n), &new, width + 5, &mut part), Err(Error::Rows));
            assert_eq!(region_in(&g, [x, y, z], (width, n), &new[1..], width + 5, &mut part), Err(Error::Rows));
            assert_eq!(region_in(&g, [x, y, z], (usize::MAX, n), &new, width + 5, &mut part), Err(Error::Rows));
            let short = g.base as usize + g.extent().unwrap() - 1;
            assert_eq!(region_in(&g, [x, y, z], (width, n), &new, width + 5, &mut part[..short]), Err(Error::Storage));
            assert!(before == part);
            region_in(&g, [x, y, z], (0, 0), &[], 0, &mut part).unwrap();
        }
    }

    #[test]
    fn a_slice_that_starts_inside_the_storage() {
        let d = tex(1, 0x25, 100, 60, 1, 3);
        let storage = noise(layout(&d).size as usize);
        let g = Geom::of(&d, 2, 0).unwrap();
        let (mut whole, mut part) = (vec![0; 100 * 15], vec![0; 100 * 15]);
        deswizzle(&image(&d, 2, 0), &storage, &mut whole, 100).unwrap();
        deswizzle_from(&image(&d, 2, 0), &storage[g.base as usize..], g.base, &mut part, 100).unwrap();
        assert_eq!(whole, part);
        deswizzle_from(&image(&d, 2, 0), &storage[512..], 512, &mut part, 100).unwrap();
        assert_eq!(whole, part);
        assert_eq!(deswizzle_from(&image(&d, 2, 0), &storage, g.base + 1, &mut part, 100), Err(Error::Before));
    }

    #[test]
    fn picks_are_the_blocks_deswizzle_reads() {
        for d in [tex(1, 0x25, 100, 60, 1, 1), tex(1, 0x42, 128, 128, 1, 1), TexDesc { gob_order: 1, ..tex(1, 0x05, 90, 70, 1, 1) }] {
            let g = Geom::of(&d, 0, 0).unwrap();
            let storage = noise(layout(&d).size as usize);
            let (pitch, bpb) = (g.row_bytes as usize, g.bpb as usize);
            let mut rows = vec![0; g.linear_len(pitch).unwrap()];
            deswizzle(&image(&d, 0, 0), &storage, &mut rows, pitch).unwrap();
            let (step, nx, ny) = (7u32, 20u32, 12u32);
            let mut got = vec![0; (nx * ny) as usize * bpb];
            pick(&image(&d, 0, 0), &storage, 0, step, &mut got, nx, ny).unwrap();
            for (k, block) in got.chunks(bpb).enumerate() {
                let (i, j) = (k as u32 % nx, k as u32 / nx);
                let (x, y) = ((i * step + 3).min(g.row_bytes / g.bpb - 1) as usize, (j * step + 3).min(g.rows - 1) as usize);
                assert_eq!(block, &rows[y * pitch + x * bpb..][..bpb], "{d:?} {i} {j}");
            }
            assert_eq!(pick(&image(&d, 0, 0), &storage, 0, 0, &mut got, nx, ny), Err(Error::Unsupported));
            assert_eq!(pick(&image(&d, 0, 0), &storage, 0, step, &mut got[1..], nx, ny), Err(Error::Rows));
            assert_eq!(pick(&image(&d, 0, 0), &storage[..100], 0, step, &mut got, nx, ny), Err(Error::Storage));
            assert_eq!(pick(&image(&d, 0, 0), &storage, 0, step, &mut got, u32::MAX, u32::MAX), Err(Error::Rows));
        }
        let storage = noise(1 << 16);
        assert_eq!(pick(&image(&tex(1, 0x19, 16, 16, 1, 1), 0, 0), &storage, 0, 1, &mut [0; 64], 1, 1), Err(Error::Unsupported)); // 3 bytes
        assert_eq!(pick(&image(&tex(2, 0x25, 16, 16, 4, 1), 0, 0), &storage, 0, 1, &mut [0; 64], 1, 1), Err(Error::Unsupported));
    }

    #[test]
    fn the_tiles_of_a_sparse_level_are_the_level() {
        let d = TexDesc { flags: 0x20, ..tex(1, 0x25, 300, 200, 1, 1) };
        let (l, g) = (layout(&d), Geom::of(&d, 0, 0).unwrap());
        let g0 = g;
        assert_eq!((g.th, g.row_laid), (4, 1536)); // tiles of 8 GOBs by 128 rows: 3 across, 2 down
        let storage = noise(l.size as usize);
        let pitch = g.row_bytes as usize;
        let mut whole = vec![0; g.linear_len(pitch).unwrap()];
        deswizzle(&image(&d, 0, 0), &storage, &mut whole, pitch).unwrap();
        for (k, data) in storage.chunks(0x10000).enumerate() {
            let (tx, ty) = (k as u32 % 3, k as u32 / 3);
            let mut dst = vec![0xEE; 520 * 128];
            let (wb, rows) = tile(&g0, tx, ty, data, &mut dst, 520).unwrap();
            assert_eq!((wb, rows), (if tx == 2 { 1200 - 1024 } else { 512 }, if ty == 1 { 72 } else { 128 }));
            for y in 0..rows as usize {
                let at = (ty as usize * 128 + y) * pitch + tx as usize * 512;
                assert_eq!(dst[y * 520..][..wb as usize], whole[at..][..wb as usize], "tile {tx} {ty} row {y}");
            }
        }
        let mut dst = vec![0xEE; 520 * 128];
        assert_eq!(tile(&g0, 3, 0, &storage, &mut dst, 520), Ok((0, 0)));
        assert_eq!(tile(&g0, 0, 2, &storage, &mut dst, 520), Ok((0, 0)));
        assert_eq!(tile(&g0, 0, 0, &storage, &mut dst, 511), Err(Error::Pitch));
        assert_eq!(tile(&g0, 0, 0, &storage[..0xFFFF], &mut dst, 520), Err(Error::Storage));
        assert_eq!(tile(&g0, 0, 0, &storage, &mut dst[..520 * 127], 520), Err(Error::Rows));
        assert_eq!(tile(&image(&tex(2, 0x25, 64, 64, 16, 1), 0, 0), 0, 0, &storage, &mut dst, 520), Err(Error::Unsupported));
        assert!(dst.iter().all(|&x| x == 0xEE));
    }

    #[test]
    fn without_a_page_map_every_piece_is_read_in_one_run_a_row() {
        for d in [tex(1, 0x25, 100, 60, 1, 2), tex(2, 0x19, 33, 20, 9, 1)] {
            let g = Geom::of(&d, 0, 0).unwrap();
            let storage = noise(layout(&d).size as usize);
            let pitch = g.row_bytes as usize + 8;
            let n = g.linear_len(pitch).unwrap();
            let (mut whole, mut part, mut again, mut runs) = (vec![0xEE; n], vec![0xEE; n], vec![0xEE; n], Vec::new());
            deswizzle(&image(&d, 0, 0), &storage, &mut whole, pitch).unwrap();
            let bytes = written(&image(&d, 0, 0), &storage, 0, None, Some((&mut part, pitch)), |r| runs.push(r)).unwrap();
            assert_eq!(bytes, u64::from(g.row_bytes) * u64::from(g.rows) * u64::from(g.slices));
            assert_eq!(runs.len(), (g.rows * g.slices) as usize);
            assert!(runs.iter().all(|r| r.j0 == 0 && r.n == g.pieces()));
            runs_copy(&image(&d, 0, 0), &storage, 0, &runs, &mut again, pitch).unwrap();
            assert!(whole == part && whole == again);
        }
    }

    #[test]
    fn only_the_pieces_of_written_pages_are_read() {
        let d = tex(1, 0x25, 2048, 64, 1, 1);
        let g = Geom::of(&d, 0, 0).unwrap();
        let storage = noise(layout(&d).size as usize);
        let pitch = g.row_bytes as usize;
        let marks: Vec<u8> = (0..storage.len() / 4096 + 1).map(|p| u8::from(p % 3 == 1)).collect();
        let pages = Pages { written: &marks, base: 0x10_0000, storage: 0x10_0000, shift: 12 };
        let (mut part, mut again, mut whole, mut runs) = (vec![0xEE; pitch * 64], vec![0xEE; pitch * 64], vec![0; pitch * 64], Vec::new());
        deswizzle(&image(&d, 0, 0), &storage, &mut whole, pitch).unwrap();
        let bytes = written(&image(&d, 0, 0), &storage, 0, Some(&pages), Some((&mut part, pitch)), |r| runs.push(r)).unwrap();
        let mut count = 0;
        for y in 0..g.rows {
            for j in 0..g.pieces() {
                let hit = marks[g.piece_offset(0, y, j) as usize / 4096] != 0;
                let at = y as usize * pitch + j as usize * 16;
                assert!(if hit { part[at..at + 16] == whole[at..at + 16] } else { part[at..at + 16] == [0xEE; 16] }, "{y} {j}");
                count += u64::from(hit) * 16;
            }
        }
        assert_eq!(bytes, count);
        assert_eq!(runs.iter().map(|r| u64::from(r.n) * 16).sum::<u64>(), count);
        runs_copy(&image(&d, 0, 0), &storage, 0, &runs, &mut again, pitch).unwrap();
        assert!(part == again);
        // no buffer: the same runs; a map elsewhere: nothing
        let mut counted = Vec::new();
        assert_eq!(written(&image(&d, 0, 0), &storage, 0, Some(&pages), None, |r| counted.push(r)), Ok(count));
        assert_eq!(counted, runs);
        for elsewhere in [Pages { base: 0x20_0000_0000, ..pages }, Pages { storage: 0, base: u64::MAX, ..pages }, Pages { written: &[], ..pages }] {
            assert_eq!(written(&image(&d, 0, 0), &storage, 0, Some(&elsewhere), None, |_| panic!("no run")), Ok(0));
        }
    }

    #[test]
    fn refusals_copy_nothing() {
        let d = tex(1, 0x25, 100, 60, 1, 1);
        let g = Geom::of(&d, 0, 0).unwrap();
        let storage = noise(layout(&d).size as usize);
        let mut dst = vec![0xEE; 400 * 60];
        let none = |_| panic!("no run");
        assert_eq!(written(&image(&d, 0, 0), &storage, 0, None, Some((&mut dst[..400 * 60 - 1], 400)), none), Err(Error::Rows));
        assert_eq!(written(&image(&d, 0, 0), &storage, 0, None, Some((&mut dst, 399)), none), Err(Error::Pitch));
        assert_eq!(written(&image(&d, 0, 0), &storage[..1000], 0, None, None, none), Err(Error::Storage));
        assert_eq!(written(&image(&d, 0, 0), &storage, 1, None, None, none), Err(Error::Before));
        let good = Run { z: 0, y: 59, j0: 0, n: g.pieces() };
        for bad in [Run { z: 1, ..good }, Run { y: 60, ..good }, Run { n: g.pieces() + 1, ..good }, Run { j0: u32::MAX, n: 2, ..good }] {
            assert_eq!(runs_copy(&image(&d, 0, 0), &storage, 0, &[good, bad], &mut dst, 400), Err(Error::Run));
        }
        assert!(dst.iter().all(|&x| x == 0xEE));
        assert_eq!(runs_copy(&image(&d, 0, 0), &storage, 0, &[good], &mut dst, 400), Ok(()));
    }
}
