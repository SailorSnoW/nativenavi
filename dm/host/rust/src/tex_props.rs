//! Properties of the texture layout and the block-linear copies, over descriptions drawn from a fixed seed: the layout takes any description, an image
//! lies inside its texture's storage and apart from the others, and a copy moves exactly the image's bytes or refuses and moves nothing.

use crate::swizzle::{Error, Pages, Run, deswizzle, deswizzle_from, pick, runs_copy, swizzle, tile, written};
use crate::tex::{Geom, PIECE, TexDesc, layout, level_gobs, level_offset, level_tiles, sparse_tiles, tbuf_rows};

/// Draws of each property; Miri interprets every byte copied
const CASES: usize = if cfg!(miri) { 3 } else { 200 };
/// The storage a test allocates at most.
const LARGEST: u64 = if cfg!(miri) { 96 << 10 } else { 8 << 20 };
/// What a buffer holds where nothing was copied.
const UNTOUCHED: u8 = 0xEE;

/// One format of every block size and shape.
const FORMATS: [i32; 16] = [0x25, 0x25, 0x01, 0x05, 0x16, 0x19, 0x1D, 0x22, 0x2E, 0x42, 0x43, 0x4B, 0x79, 0x7C, 0x86, 0x94];

struct Rng(u64);

impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0.wrapping_mul(0x2545_F491_4F6C_DD1D)
    }

    fn below(&mut self, n: u64) -> u64 {
        self.next() % n
    }

    fn range(&mut self, from: u32, to: u32) -> u32 {
        from + self.below(u64::from(to - from)) as u32
    }

    fn of<T: Copy>(&mut self, all: &[T]) -> T {
        all[self.below(all.len() as u64) as usize]
    }

    /// A small number or any at all.
    fn wide(&mut self, from: i64, to: i64) -> u64 {
        if self.next() & 1 == 0 { (from + self.below((to - from) as u64) as i64) as u64 } else { self.next() }
    }

    /// A dimension a game or a damaged archive could hand over.
    fn size(&mut self) -> u32 {
        match self.below(4) {
            0 => self.below(600) as u32,
            1 => self.next() as u32,
            2 => u32::MAX - self.below(40) as u32,
            _ => 1 << self.below(32),
        }
    }

    /// Any description at all.
    fn any_desc(&mut self) -> TexDesc {
        TexDesc {
            target: self.wide(-1, 12) as i32,
            format: self.wide(0, 0xA0) as i32,
            flags: self.wide(0, 0x400) as i32,
            samples: self.wide(0, 10) as i32,
            width: self.size(),
            height: self.size(),
            depth: self.size(),
            levels: self.wide(0, 40) as u32,
            stride: self.next() as u32,
            pkg_layout: if self.next() & 1 == 0 { 0 } else { self.next() as u16 },
            gob_order: self.below(3) as u16,
        }
    }

    /// A block-linear texture small enough to copy, with the layouts the game's files use: automatic, minimal, sparse and packaged.
    fn desc(&mut self) -> TexDesc {
        let (flags, pkg_layout) = match self.below(10) {
            0..=5 => (0, 0),
            6 | 7 => (0x20, 0),
            8 => (0x200, 0),
            _ => (0, (self.below(5) | self.below(3) << 4 | self.below(4) << 8) as u16 + 1),
        };
        let target = self.of(&[0, 1, 1, 1, 1, 2, 2, 3, 4, 7, 8, 9]);
        let (wide, high) = if cfg!(miri) { (40, 24) } else { (260, 200) };
        let height = self.range(1, high);
        TexDesc {
            target,
            format: self.of(&FORMATS),
            flags,
            width: self.range(1, wide),
            height: if target == 3 { height.min(7) } else { height },
            depth: self.below(if cfg!(miri) { 3 } else { 10 }) as u32,
            levels: self.below(11) as u32,
            pkg_layout,
            gob_order: self.below(2) as u16,
            ..TexDesc::default()
        }
    }
}

/// The draws of one property, each with its own generator.
fn cases(property: u64) -> impl Iterator<Item = Rng> {
    (0..CASES as u64).map(move |k| Rng((property << 32 | k).wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1))
}

/// Every image of a texture, with its level and layer.
fn images(d: &TexDesc) -> Vec<(u32, u32, Geom)> {
    let l = layout(d);
    (0..l.layers).flat_map(|layer| (0..d.levels.max(1)).filter_map(move |level| Geom::of(d, level, layer).map(|g| (level, layer, g)))).collect()
}

/// A texture's storage, when it is small enough to allocate.
fn storage_of(d: &TexDesc, seed: u64) -> Option<Vec<u8>> {
    let size = layout(d).size;
    (size <= LARGEST).then(|| noise(size as usize, seed))
}

fn noise(n: usize, seed: u64) -> Vec<u8> {
    let mut s = seed | 1;
    (0..n)
        .map(|_| {
            s ^= s << 13;
            s ^= s >> 7;
            s ^= s << 17;
            (s >> 24) as u8
        })
        .collect()
}

/// The image at `index`, counted around the texture's images, and what a whole read of it gives.
fn pick_image(d: &TexDesc, storage: &[u8], index: usize, pad: usize) -> Option<(Geom, usize, Vec<u8>)> {
    let all = images(d);
    let g = all.get(index % all.len().max(1))?.2;
    let pitch = g.row_bytes as usize + pad;
    let mut whole = vec![UNTOUCHED; g.linear_len(pitch)?];
    deswizzle(&g, storage, &mut whole, pitch).ok()?;
    Some((g, pitch, whole))
}

/// The pieces of an image in the order a read walks them.
fn pieces(g: &Geom) -> impl Iterator<Item = (u32, u32, u32)> + '_ {
    (0..g.slices).flat_map(move |z| (0..g.rows).flat_map(move |y| (0..g.pieces()).map(move |j| (z, y, j))))
}

/// The layout and the geometry answer for every description, and a copy of an image no buffer can hold is refused.
#[test]
fn any_description_is_answered() {
    for mut r in cases(1) {
        let d = r.any_desc();
        let (level, layer, at, pitch) = (r.wide(0, 40) as u32, r.wide(0, 8) as u32, r.next(), r.below(5000) as usize);
        let xyz = (r.next() as u32, r.next() as u32, r.next() as u32);
        let l = layout(&d);
        let _ = (level_offset(&d, level), level_gobs(&d, level), level_tiles(&d, level), sparse_tiles(&d));
        assert!(l.align != 0 || l.bpb == 0);
        let Some(g) = Geom::of(&d, level, layer) else { continue };
        assert!(level < d.levels.max(1) && layer < l.layers);
        let _ = (g.row_offset(xyz.2, xyz.1), g.byte_offset(xyz.0, xyz.1, xyz.2), g.piece_offset(xyz.2, xyz.1, xyz.0), g.piece_len(xyz.0), g.linear_len(pitch));
        let (storage, mut rows) = (vec![0x5A; 6000], vec![UNTOUCHED; 6000]);
        let fits = g.extent().is_some_and(|n| g.base.checked_add(n as u64).is_some_and(|end| end <= 6000)) && g.linear_len(pitch).is_some_and(|n| n <= 6000);
        assert_eq!(deswizzle(&g, &storage, &mut rows, pitch).is_ok(), fits);
        assert_eq!(written(&g, &storage, 0, None, Some((&mut rows, pitch)), |_| {}).is_ok(), fits);
        let mut target = storage.clone();
        assert_eq!(swizzle(&g, &rows, pitch, &mut target).is_ok(), fits);
        let _ = (
            deswizzle_from(&g, &storage, at, &mut rows, pitch),
            pick(&g, &storage, at, xyz.0, &mut rows, 3, 3),
            tile(&g, xyz.0, xyz.1, &storage, &mut rows, pitch),
        );
        let _ = runs_copy(&g, &storage, at, &[Run { z: xyz.2, y: xyz.1, j0: xyz.0, n: level }], &mut rows, pitch);
    }
}

/// A texture buffer's rows hold its texels, in rows the alignment divides.
#[test]
fn a_texture_buffer_has_rows_for_every_texel() {
    for mut r in cases(2) {
        let (n, bpb, align) = (r.wide(0, 100_000), r.below(17) as u32, r.wide(0, 130) as u32);
        let Some(t) = tbuf_rows(n, bpb, align) else {
            assert!(n == 0 || bpb == 0);
            continue;
        };
        if n <= u64::from(u32::MAX) * 16384 && u64::from(align) < 1 << 16 {
            assert!(u64::from(t.w) * u64::from(t.h) >= n && u64::from(t.row) >= u64::from(t.w) * u64::from(bpb));
            assert_eq!(t.row % align.max(1), 0);
        }
    }
}

/// Every byte of every image has its own place in the texture's storage, below the image's extent, and the images lie one after the other.
#[test]
fn every_byte_has_its_own_place() {
    for mut r in cases(3) {
        let d = r.desc();
        let l = layout(&d);
        if l.size > LARGEST {
            continue;
        }
        let mut used = vec![false; l.size as usize];
        let mut end = 0;
        for (level, layer, g) in images(&d) {
            let extent = g.extent().unwrap() as u64;
            assert!(
                g.base >= end && g.base + extent <= l.size,
                "level {level} of layer {layer} lies at {}..{} after {end} in {}",
                g.base,
                g.base + extent,
                l.size
            );
            assert_eq!(g.base, u64::from(layer) * l.layer_size + level_offset(&d, level));
            assert!(level_gobs(&d, level) * 64 >= g.row_bytes && (g.th, g.td) == level_tiles(&d, level));
            end = g.base + extent;
            let mut last = 0;
            for (z, y, j) in pieces(&g) {
                let at = g.piece_offset(z, y, j);
                assert_eq!(at, g.byte_offset(j * PIECE as u32, y, z));
                let n = g.piece_len(j) as u64;
                assert!(at + n <= extent);
                last = last.max(at + n); // rows interleave in a GOB, so the last piece read is not always the farthest
                for b in at..at + n {
                    assert!(!std::mem::replace(&mut used[(g.base + b) as usize], true), "byte {} of the storage has two texels", g.base + b);
                }
                assert_eq!(g.byte_offset(j * PIECE as u32 + n as u32 - 1, y, z), at + n - 1);
            }
            assert!(last == extent || g.row_bytes == 0);
        }
    }
}

/// What is written is read back, and the write changes no byte of another image or between the rows.
#[test]
fn a_round_trip_keeps_the_image_and_only_it() {
    for mut r in cases(4) {
        let (d, seed, index, pad) = (r.desc(), r.next(), r.next() as usize, r.below(40) as usize);
        let Some(mut storage) = storage_of(&d, seed) else { continue };
        let all = images(&d);
        if all.is_empty() {
            continue;
        }
        let g = all[index % all.len()].2;
        let pitch = g.row_bytes as usize + pad;
        let rows = noise(g.linear_len(pitch).unwrap(), seed ^ 0x9E37_79B9);
        let read = |g: &Geom, storage: &[u8]| {
            let mut out = vec![UNTOUCHED; g.linear_len(g.row_bytes as usize).unwrap()];
            deswizzle(g, storage, &mut out, g.row_bytes as usize).unwrap();
            out
        };
        let others: Vec<Vec<u8>> = all.iter().map(|(_, _, other)| read(other, &storage)).collect();
        let before = storage.clone();
        swizzle(&g, &rows, pitch, &mut storage).unwrap();
        assert!(before.iter().zip(&storage).filter(|(a, b)| a != b).count() <= (g.row_bytes * g.rows * g.slices) as usize);
        let mut back = vec![UNTOUCHED; rows.len()];
        deswizzle(&g, &storage, &mut back, pitch).unwrap();
        for (got, want) in back.chunks(pitch).zip(rows.chunks(pitch)) {
            let n = g.row_bytes as usize;
            assert_eq!(&got[..n], &want[..n]);
            assert!(got[n..].iter().all(|&b| b == UNTOUCHED));
        }
        for ((_, _, other), was) in all.iter().zip(&others).filter(|((_, _, other), _)| other.base != g.base) {
            assert!(&read(other, &storage) == was);
        }
    }
}

/// The smallest buffers that hold the image are enough, and one byte less of either is refused before anything is copied.
#[test]
fn a_short_buffer_is_refused_whole() {
    for mut r in cases(5) {
        let (d, seed, index, pad) = (r.desc(), r.next(), r.next() as usize, r.below(40) as usize);
        let Some(storage) = storage_of(&d, seed) else { continue };
        let Some((g, pitch, whole)) = pick_image(&d, &storage, index, pad) else { continue };
        if whole.is_empty() {
            continue;
        }
        let end = g.base as usize + g.extent().unwrap();
        let exact = &storage[..end];
        let mut rows = vec![UNTOUCHED; whole.len()];
        assert_eq!(deswizzle(&g, exact, &mut rows, pitch), Ok(()));
        assert!(rows == whole);
        assert_eq!(deswizzle_from(&g, &exact[g.base as usize..], g.base, &mut rows, pitch), Ok(()));
        let mut target = exact.to_vec();
        assert_eq!(swizzle(&g, &whole, pitch, &mut target), Ok(()));
        assert!(target[..] == *exact);

        let mut runs = Vec::new();
        assert_eq!(written(&g, exact, 0, None, None, |r| runs.push(r)), Ok(u64::from(g.row_bytes) * u64::from(g.rows) * u64::from(g.slices)));
        let (short, mut clean) = (&storage[..end - 1], vec![UNTOUCHED; whole.len()]);
        assert_eq!(deswizzle(&g, short, &mut clean, pitch), Err(Error::Storage));
        assert_eq!(runs_copy(&g, short, 0, &runs, &mut clean, pitch), Err(Error::Storage));
        let mut gave = 0;
        assert_eq!(written(&g, short, 0, None, Some((&mut clean, pitch)), |_| gave += 1), Err(Error::Storage));
        assert_eq!(swizzle(&g, &whole, pitch, &mut target[..end - 1]), Err(Error::Storage));
        let last = whole.len() - 1;
        assert_eq!(deswizzle(&g, exact, &mut clean[..last], pitch), Err(Error::Rows));
        assert_eq!(runs_copy(&g, exact, 0, &runs, &mut clean[..last], pitch), Err(Error::Rows));
        assert_eq!(written(&g, exact, 0, None, Some((&mut clean[..last], pitch)), |_| gave += 1), Err(Error::Rows));
        assert_eq!(swizzle(&g, &whole[..last], pitch, &mut target), Err(Error::Rows));
        assert_eq!(deswizzle(&g, exact, &mut clean, g.row_bytes as usize - 1), Err(Error::Pitch));
        assert_eq!(swizzle(&g, &whole, g.row_bytes as usize - 1, &mut target), Err(Error::Pitch));
        assert_eq!(deswizzle_from(&g, exact, g.base + 1, &mut clean, pitch), Err(Error::Before));
        assert!(gave == 0 && clean.iter().all(|&b| b == UNTOUCHED) && target[..] == *exact);
    }
}

/// A partial read copies the pieces whose first byte lies in a written page and no other, counts their bytes, and gives them as the longest runs;
/// copying the runs again gives the same rows.
#[test]
fn a_partial_read_follows_the_page_map() {
    for mut r in cases(6) {
        let (d, seed, index, pad, shift) = (r.desc(), r.next(), r.next() as usize, r.below(40) as usize, r.of(&[12u32, 14]));
        let marks: Vec<u8> = (0..r.below(40)).map(|_| if r.below(4) == 0 { r.range(1, 256) as u8 } else { 0 }).collect();
        let (lead, lag, inside, from) = (r.below(3), r.below(3), r.below(0x4000), r.next());
        let Some(storage) = storage_of(&d, seed) else { continue };
        let Some((g, pitch, whole)) = pick_image(&d, &storage, index, pad) else { continue };
        let at = from % (g.base + 1);
        let part = &storage[at as usize..];
        // the map starts `lead` pages before the slice's page or `lag` pages after it
        let address = 0x1_0000_0000 + inside;
        let pages = Pages { written: &marks, base: ((address >> shift) + lag - lead) << shift, storage: address, shift };
        let marked = |z, y, j| {
            let byte = address + (g.base - at) + g.piece_offset(z, y, j);
            byte.checked_sub(pages.base).and_then(|o| marks.get((o >> shift) as usize)).is_some_and(|&m| m != 0)
        };
        let (mut rows, mut runs) = (vec![UNTOUCHED; whole.len()], Vec::new());
        let bytes = written(&g, part, at, Some(&pages), Some((&mut rows, pitch)), |r| runs.push(r)).unwrap();

        let (mut want, mut want_bytes, mut read) = (vec![UNTOUCHED; whole.len()], 0, Vec::new());
        for (z, y, j) in pieces(&g).filter(|&(z, y, j)| marked(z, y, j)) {
            let start = (z as usize * g.rows as usize + y as usize) * pitch + j as usize * PIECE;
            let n = g.piece_len(j);
            want[start..start + n].copy_from_slice(&whole[start..start + n]);
            want_bytes += n as u64;
            read.push((z, y, j));
        }
        assert_eq!(bytes, want_bytes);
        assert!(rows == want);
        let given: Vec<_> = runs.iter().flat_map(|r| (r.j0..r.j0 + r.n).map(|j| (r.z, r.y, j))).collect();
        assert!(given == read);
        assert!(runs.iter().all(|r| r.n != 0) && runs.windows(2).all(|w| (w[0].z, w[0].y, w[0].j0 + w[0].n) != (w[1].z, w[1].y, w[1].j0)));

        let (mut again, mut counted) = (vec![UNTOUCHED; whole.len()], Vec::new());
        assert_eq!(written(&g, part, at, Some(&pages), None, |r| counted.push(r)), Ok(bytes));
        assert!(counted == runs);
        runs_copy(&g, part, at, &runs, &mut again, pitch).unwrap();
        assert!(again == want);
    }
}

/// A run outside the image is refused with every other run of its list.
#[test]
fn a_run_outside_the_image_copies_nothing() {
    for mut r in cases(7) {
        let (d, seed, index, which, over, big) = (r.desc(), r.next(), r.next() as usize, r.below(4), r.below(3) as u32, r.next() as u32);
        let Some(storage) = storage_of(&d, seed) else { continue };
        let Some((g, pitch, whole)) = pick_image(&d, &storage, index, 0) else { continue };
        let bad = match which {
            0 => Run { z: g.slices + over, y: 0, j0: 0, n: 1 },
            1 => Run { z: 0, y: g.rows + over, j0: 0, n: 1 },
            2 => Run { z: 0, y: 0, j0: g.pieces() - over.min(g.pieces()), n: over + 1 },
            _ => Run { z: 0, y: 0, j0: u32::MAX - over, n: big.max(over + 1) },
        };
        let good = Run { z: 0, y: 0, j0: 0, n: g.pieces() };
        let mut rows = vec![UNTOUCHED; whole.len()];
        assert_eq!(runs_copy(&g, &storage, 0, &[good, bad], &mut rows, pitch), Err(Error::Run));
        assert!(rows.iter().all(|&b| b == UNTOUCHED));
        assert_eq!(runs_copy(&g, &storage, 0, &[good], &mut rows, pitch), Ok(()));
        assert_eq!(&rows[..g.row_bytes as usize], &whole[..g.row_bytes as usize]);
    }
}

/// A picked cell is the block in the middle of the cell, or the level's last block when the cell lies past it; a slice from the image's own bytes
/// on gives the same.
#[test]
fn a_pick_is_the_middle_of_its_cell() {
    for mut r in cases(8) {
        let (d, seed, index, step, nx, ny) = (r.desc(), r.next(), r.next() as usize, r.range(1, 70), r.below(12) as u32, r.below(12) as u32);
        let Some(storage) = storage_of(&d, seed) else { continue };
        let Some((g, pitch, whole)) = pick_image(&d, &storage, index, 0) else { continue };
        let bpb = g.bpb as usize;
        let mut cells = vec![UNTOUCHED; (nx * ny) as usize * bpb];
        if g.slices != 1 || !matches!(g.bpb, 1 | 2 | 4 | 8 | 16) {
            assert_eq!(pick(&g, &storage, 0, step, &mut cells, nx, ny), Err(Error::Unsupported));
            continue;
        }
        assert_eq!(pick(&g, &storage, 0, step, &mut cells, nx, ny), Ok(()));
        for (k, cell) in cells.chunks(bpb).enumerate() {
            let (i, j) = (k as u32 % nx, k as u32 / nx);
            let (x, y) = ((i * step + step / 2).min(g.row_bytes / g.bpb - 1) as usize, (j * step + step / 2).min(g.rows - 1) as usize);
            assert_eq!(cell, &whole[y * pitch + x * bpb..][..bpb]);
        }
        let mut again = vec![UNTOUCHED; cells.len()];
        assert_eq!(pick(&g, &storage[g.base as usize..], g.base, step, &mut again, nx, ny), Ok(()));
        assert!(again == cells);
        assert_eq!(pick(&g, &storage, g.base + 1, step, &mut again, nx, ny), Err(Error::Before));
        if !cells.is_empty() {
            let short = cells.len() - 1;
            assert_eq!(pick(&g, &storage, 0, step, &mut cells[..short], nx, ny), Err(Error::Rows));
        }
        assert_eq!(pick(&g, &storage, 0, 0, &mut cells, nx, ny), Err(Error::Unsupported));
    }
}

/// The tiles of a level laid out in whole tiles are the level cut in rectangles: each read alone gives its part of a whole read.
#[test]
fn the_tiles_of_a_level_are_its_rectangles() {
    for mut r in cases(9).take(CASES.div_ceil(4)) {
        let (wide, high) = if cfg!(miri) { (300, 100) } else { (1500, 700) };
        let (format, target, width, height) = (r.of(&[0x25, 0x01, 0x05, 0x16, 0x2E, 0x42, 0x4B, 0x7C]), r.of(&[1, 1, 4]), r.range(1, wide), r.range(1, high));
        let (depth, levels, gob_order, seed, pad) = (r.range(1, 3), r.range(1, 5), r.below(2) as u16, r.next(), r.below(24) as usize);
        let d = TexDesc { target, format, flags: 0x20, width, height, depth, levels, gob_order, ..TexDesc::default() };
        let Some(storage) = storage_of(&d, seed) else { continue };
        for (level, _, g) in images(&d) {
            let (tile_bytes, tile_rows) = ((128u32 >> g.th) * 64, 8u32 << g.th);
            if level >= sparse_tiles(&d).levels {
                continue;
            }
            assert!(g.td == 0 && g.row_laid % tile_bytes == 0, "a tiled level is laid out in whole tiles");
            let mut whole = vec![UNTOUCHED; g.linear_len(g.row_bytes as usize).unwrap()];
            deswizzle(&g, &storage, &mut whole, g.row_bytes as usize).unwrap();
            let (across, down) = (g.row_bytes.div_ceil(tile_bytes), g.rows.div_ceil(tile_rows));
            let pitch = tile_bytes as usize + pad;
            for (tx, ty) in (0..=down).flat_map(|ty| (0..=across).map(move |tx| (tx, ty))) {
                let mut part = vec![UNTOUCHED; pitch * tile_rows as usize];
                if tx == across || ty == down {
                    assert_eq!(tile(&g, tx, ty, &[], &mut part, pitch), Ok((0, 0)));
                    continue;
                }
                let start = g.base as usize + (ty as usize * (g.row_laid / tile_bytes) as usize + tx as usize) * 0x10000;
                let data = storage.get(start..start + 0x10000).unwrap_or_else(|| panic!("tile ({tx}, {ty}) of level {level} lies outside the storage"));
                let (w, h) = tile(&g, tx, ty, data, &mut part, pitch).unwrap();
                assert_eq!((w, h), ((g.row_bytes - tx * tile_bytes).min(tile_bytes), (g.rows - ty * tile_rows).min(tile_rows)));
                for y in 0..h as usize {
                    let from = ((ty * tile_rows) as usize + y) * g.row_bytes as usize + (tx * tile_bytes) as usize;
                    assert_eq!(&part[y * pitch..][..w as usize], &whole[from..from + w as usize]);
                    assert!(part[y * pitch + w as usize..][..pitch - w as usize].iter().all(|&b| b == UNTOUCHED) || y + 1 == tile_rows as usize);
                }
                if tile_bytes > w || tile_rows > h {
                    // a tile at the level's edge needs only the rows inside the level
                    let exact = (h as usize - 1) * pitch + w as usize;
                    assert_eq!(tile(&g, tx, ty, data, &mut part[..exact], pitch), Ok((w, h)));
                    assert_eq!(tile(&g, tx, ty, data, &mut part[..exact - 1], pitch), Err(Error::Rows));
                }
            }
        }
    }
}
