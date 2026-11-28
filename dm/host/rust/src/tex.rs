//! Tegra block-linear texture storage as NVN lays it out (dm/gfx/nvn/nvn_tex.h): a texture's size and alignment, where each level starts, the block sizes NVN picks, and where the bytes of one image (a level of a layer) lie. The description is the game's: 32-bit sums
//! wrap where NVN's do, and nothing here loops or shifts by a count the game chose. Safe code only: tex_ffi.rs talks to the C.
//!
//! The layout is ported from deko3d source/dk_image.cpp (zlib license, Copyright (C) 2018-2020 fincs).
//!
//! A GOB is 64 bytes by 8 rows, 512 bytes of storage; a block is one GOB wide, 2^th GOBs high and 2^td deep. Blocks follow each other across,
//! then down, then in depth. Inside a GOB the X1 and the Switch 2 order the 16-byte pieces of a row differently.

/// The block of an NVN format: `bpb` bytes for `bw` x `bh` texels. `bpb` is 0 for a format the host does not know.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Format {
    /// Bytes per block.
    pub(crate) bpb: u8,
    /// Texels across a block.
    pub(crate) bw: u8,
    /// Texels down a block.
    pub(crate) bh: u8,
}

const ASTC: [[u8; 2]; 14] = [[4, 4], [5, 4], [5, 5], [6, 5], [6, 6], [8, 5], [8, 6], [8, 8], [10, 5], [10, 6], [10, 8], [10, 10], [12, 10], [12, 12]];

/// (first format, last format, bytes per texel) of the uncompressed formats.
const PLAIN: [(u8, u8, u8); 37] = [
    (0x01, 0x04, 1),
    (0x05, 0x09, 2),
    (0x0A, 0x0C, 4),
    (0x0D, 0x10, 2),
    (0x11, 0x15, 4),
    (0x16, 0x18, 8),
    (0x19, 0x1C, 3),
    (0x1D, 0x21, 6),
    (0x22, 0x24, 12),
    (0x25, 0x28, 4),
    (0x29, 0x2D, 8),
    (0x2E, 0x30, 16),
    (0x31, 0x31, 1),
    (0x32, 0x32, 2),
    (0x33, 0x35, 4),
    (0x36, 0x36, 8),
    (0x37, 0x38, 4),
    (0x39, 0x3C, 2),
    (0x3D, 0x40, 4),
    (0x51, 0x52, 1),
    (0x53, 0x54, 2),
    (0x55, 0x56, 4),
    (0x57, 0x58, 2),
    (0x59, 0x5A, 4),
    (0x5B, 0x5C, 8),
    (0x5D, 0x5E, 3),
    (0x5F, 0x60, 6),
    (0x61, 0x62, 12),
    (0x63, 0x64, 4),
    (0x65, 0x66, 8),
    (0x67, 0x68, 16),
    (0x69, 0x6C, 4),
    (0x6D, 0x70, 4),
    (0x71, 0x75, 8),
    (0x76, 0x78, 16),
    (0x95, 0x98, 2),
    (0x99, 0x9C, 4),
];

/// The block of NVN format `f`.
pub(crate) const fn format(f: i32) -> Format {
    if f >= 0x79 && f <= 0x94 {
        let [bw, bh] = ASTC[((f - 0x79) % 14) as usize];
        return Format { bpb: 16, bw, bh };
    }
    if f >= 0x41 && f <= 0x50 {
        // DXT / RGTC / BPTC: 4x4 blocks, 8 bytes for the one-channel and the DXT1 kinds
        let small = f <= 0x42 || f == 0x45 || f == 0x46 || f == 0x49 || f == 0x4A;
        return Format { bpb: if small { 8 } else { 16 }, bw: 4, bh: 4 };
    }
    let mut i = 0;
    while i < PLAIN.len() {
        let (lo, hi, bpb) = PLAIN[i];
        if f >= lo as i32 && f <= hi as i32 {
            return Format { bpb, bw: 1, bh: 1 };
        }
        i += 1;
    }
    Format { bpb: 0, bw: 1, bh: 1 }
}

/// The offset of byte `x` of row `y` inside its GOB.
const fn gob_offset(x: u32, y: u32, switch2: bool) -> u32 {
    if switch2 {
        (x % 64 / 32) * 256 + (y % 8 / 4) * 128 + (x % 32 / 16) * 64 + (y % 4 / 2) * 32 + (y % 2) * 16 + x % 16
    } else {
        (x % 64 / 32) * 256 + (y % 8 / 2) * 64 + (x % 32 / 16) * 32 + (y % 2) * 16 + x % 16
    }
}

/// Dimensions per level, whether the texture is an array, and its width, height and depth or layers.
#[derive(Clone, Copy)]
struct Shape {
    dims: u32,
    layered: bool,
    w: u32,
    h: u32,
    z: u32,
}

const fn shape(d: &TexDesc) -> Shape {
    let (dims, layered, h, z) = match d.target {
        0 => (1, false, 1, 1),
        3 => (1, true, 1, d.height), // 1D array: the layers are in the height
        2 => (3, false, d.height, d.depth),
        4 | 6 | 9 => (2, true, d.height, d.depth), // a cube array's depth counts layer-faces
        8 => (2, true, d.height, 6),
        _ => (2, false, d.height, 1),
    };
    Shape { dims, layered, w: d.width, h, z: if z == 0 { 1 } else { z } }
}

const fn samples_xy(samples: i32) -> (u32, u32) {
    match samples {
        2 => (2, 1),
        4 => (2, 2),
        8 => (4, 2),
        _ => (1, 1),
    }
}

/// A dimension at mip `level`, never below 1. A level past 31, which the C leaves undefined, is 1.
const fn mip(size: u32, level: u32) -> u32 {
    let s = if level < 32 { size >> level } else { 0 };
    if s == 0 { 1 } else { s }
}

/// `size` texels in blocks of `block`.
const fn blocks(size: u32, block: u8) -> u32 {
    size.wrapping_add(block as u32 - 1) / block as u32
}

const fn pick_tile(gobs: u32) -> u32 {
    match gobs {
        16.. => 4,
        8.. => 3,
        4.. => 2,
        2.. => 1,
        _ => 0,
    }
}

/// A packaged texture's tile width, log2 GOBs (0: none): it pads the tiled levels even without the sparse flag, and aligns layers.
const fn packaged_width_log2(d: &TexDesc) -> u32 {
    if d.pkg_layout == 0 { 0 } else { ((d.pkg_layout as u32 - 1) >> 8) & 0xF }
}

/// The block size of a level whose dimension is `dim`: `shift` halved until the block no longer covers twice the level.
const fn adj_tile(mut shift: u32, unit: u32, dim: u32) -> u32 {
    if shift == 0 {
        return 0;
    }
    let mut x = unit << (shift - 1);
    if x >= dim {
        loop {
            shift -= 1;
            if shift == 0 {
                break;
            }
            x >>= 1;
            if x < dim {
                break;
            }
        }
    }
    shift
}

const fn sparse_of(d: &TexDesc) -> bool {
    d.flags & 0x20 != 0 && d.flags & 0x50 == 0 && d.target != 10
}

/// log2 GOBs of the standard 2D 64 KB tile's height, by bytes per block.
const fn sparse_tile_h(bpb: u8) -> Option<u32> {
    match bpb {
        1 => Some(5),
        2 | 4 => Some(4),
        8 | 16 => Some(3),
        _ => None,
    }
}

/// The standard 3D tile: log2 GOBs high and deep.
const fn sparse_tile_3d(bpb: u8) -> Option<(u32, u32)> {
    match bpb {
        1 | 2 => Some((2, 5)),
        4 => Some((2, 4)),
        8 | 16 => Some((1, 4)),
        _ => None,
    }
}

const fn tile_shape_h(d: &TexDesc, dims: u32, t: Format, tile_h: u32) -> u32 {
    match sparse_tile_h(t.bpb) {
        Some(h) if dims == 2 && d.pkg_layout == 0 => h,
        _ => tile_h,
    }
}

/// One level's dimensions in blocks and bytes.
struct Level {
    row_bytes: u32,
    rows: u32,
    slices: u32,
}

const fn level_dims(d: &TexDesc, s: Shape, t: Format, level: u32) -> Level {
    let (sx, sy) = samples_xy(d.samples);
    Level {
        row_bytes: blocks(mip(s.w.wrapping_mul(sx), level), t.bw).wrapping_mul(t.bpb as u32),
        rows: if s.dims >= 2 { blocks(mip(s.h.wrapping_mul(sy), level), t.bh) } else { 1 },
        slices: if s.dims >= 3 { mip(s.z, level) } else { 1 },
    }
}

/// What a game's TextureBuilder says of a texture (nvn_tex.h nvn_texdesc)
#[repr(C)]
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub(crate) struct TexDesc {
    /// NVN texture target: 0 1D, 1 2D, 2 3D, 3 1D array, 4 2D array, 5 and 6 multisample, 7 rectangle, 8 cube, 9 cube array, 10 buffer.
    pub(crate) target: i32,
    /// NVN format ([`format`]).
    pub(crate) format: i32,
    /// NVN texture flags: 0x10 linear, 0x20 sparse, 0x40 linear render target, 0x200 minimal layout.
    pub(crate) flags: i32,
    /// Samples; 0 or 1 for a single-sampled texture.
    pub(crate) samples: i32,
    /// Width in texels.
    pub(crate) width: u32,
    /// Height in texels (a 1D array's layers).
    pub(crate) height: u32,
    /// Depth of a 3D texture, layers of an array, layer-faces of a cube array.
    pub(crate) depth: u32,
    /// Mip levels; 0 counts as 1.
    pub(crate) levels: u32,
    /// A linear texture's row stride; 0 for the automatic one.
    pub(crate) stride: u32,
    /// A packaged texture's layout bytes plus 1 (byte 0, and the low nibble of byte 1 shifted by 8); 0 for the automatic layout.
    pub(crate) pkg_layout: u16,
    /// GOB order: 0 Tegra X1, 1 Switch 2.
    pub(crate) gob_order: u16,
}

/// A texture's storage as a whole (nvn_tex.h nvn_texlayout)
#[repr(C)]
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub(crate) struct TexLayout {
    /// Bytes of all layers.
    pub(crate) size: u64,
    /// Bytes of one layer.
    pub(crate) layer_size: u64,
    /// Alignment of the storage.
    pub(crate) align: u32,
    /// Layers (1 for a texture that is no array).
    pub(crate) layers: u32,
    /// Bytes per block of the format; 0 when unknown.
    pub(crate) bpb: u32,
    /// log2 of the block height in GOBs.
    pub(crate) tile_h: u32,
    /// log2 of the block depth in GOBs.
    pub(crate) tile_d: u32,
}

/// A sparse texture maps in 64 KB tiles.
const SPARSE_TILE: u64 = 0x10000;
/// Texels in a row of a texture buffer seen as a 2D texture.
const TBUF_ROW: u64 = 16384;

/// The storage of a texture.
pub(crate) fn layout(d: &TexDesc) -> TexLayout {
    let (t, s) = (format(d.format), shape(d));
    let bpb = u32::from(t.bpb);
    let mut o = TexLayout { bpb, layers: if s.layered { s.z } else { 1 }, align: 512, ..TexLayout::default() };
    if bpb == 0 {
        return o;
    }
    if d.target == 10 {
        o.size = u64::from(bpb) * u64::from(d.width);
        o.layer_size = o.size;
        o.align = if bpb == 12 { 4 } else { bpb };
        return o;
    }
    // a linear render target (0x40) is linear without the linear flag (0x10)
    if d.flags & 0x50 != 0 {
        o.align = if d.flags & 0x40 != 0 { 128 } else { 32 };
        let auto = bpb.wrapping_mul(blocks(s.w, t.bw)).wrapping_add(o.align - 1) & !(o.align - 1);
        let stride = if d.stride != 0 { d.stride } else { auto };
        o.size = u64::from(stride) * u64::from(s.h); // the driver counts pixel rows, also for block-compressed formats
        o.layer_size = o.size;
        return o;
    }
    let (sx, sy) = samples_xy(d.samples);
    let (wbytes, hblocks) = (blocks(s.w.wrapping_mul(sx), t.bw).wrapping_mul(bpb), blocks(s.h.wrapping_mul(sy), t.bh));
    let (mut tile_h, mut tile_d) = (0, 0);
    let sparse_2d = sparse_tile_h(t.bpb).filter(|&h| s.dims == 2 && sparse_of(d) && wbytes >= (128 >> h) * 64 && hblocks >= 8 << h);
    let sparse_3d =
        sparse_tile_3d(t.bpb).filter(|&(h, deep)| s.dims == 3 && sparse_of(d) && wbytes >= (128 >> (h + deep)) * 64 && hblocks >= 8 << h && s.z >= 1 << deep);
    if d.pkg_layout != 0 {
        // byte 0: log2 block height, and log2 block depth in the high nibble
        let pl = (u32::from(d.pkg_layout) - 1) & 0xFF;
        if s.dims >= 2 {
            tile_h = pl & 0xF;
        }
        if s.dims == 3 {
            tile_d = pl >> 4;
        }
    } else if let Some(h) = sparse_2d {
        tile_h = h;
    } else if let Some((h, deep)) = sparse_3d {
        (tile_h, tile_d) = (h, deep);
    } else if s.dims == 2 {
        // NVN truncates height in blocks x 1.5 / 8 before picking the power of two
        tile_h = pick_tile(hblocks.wrapping_mul(3) / 16);
    } else if s.dims == 3 {
        tile_d = pick_tile(s.z.wrapping_add(s.z / 2));
    }
    let mut ls = layer_bytes(d, s, tile_h, tile_d, t);
    // minimal layout: 1-GOB blocks unless the automatic ones make the layer no larger; packaged and sparse layouts keep theirs
    if d.flags & 0x200 != 0 && d.pkg_layout == 0 && !sparse_of(d) && (tile_h != 0 || tile_d != 0) {
        let one = layer_bytes(d, s, 0, 0, t);
        if one != ls {
            (tile_h, tile_d, ls) = (0, 0, one);
        }
    }
    o.tile_h = tile_h;
    o.tile_d = tile_d;
    o.layer_size = ls;
    o.size = if s.layered { ls.wrapping_mul(u64::from(s.z)) } else { ls };
    o.align = if sparse_of(d) { SPARSE_TILE as u32 } else { 512 };
    o
}

/// A texture buffer of `n` texels as a linear 2D texture.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct TbufRows {
    /// Texels in a row.
    pub(crate) w: u32,
    /// Rows.
    pub(crate) h: u32,
    /// Bytes from one row to the next.
    pub(crate) row: u32,
    /// The rows lie back to back, as the translator's wrapped address assumes.
    pub(crate) packed: bool,
}

/// A texture buffer of `n` texels of `bpb` bytes as rows of [`TBUF_ROW`] texels; `None` when `n` or `bpb` is 0.
pub(crate) fn tbuf_rows(n: u64, bpb: u32, align: u32) -> Option<TbufRows> {
    if n == 0 || bpb == 0 {
        return None;
    }
    let align = u64::from(align.max(1));
    let w = n.min(TBUF_ROW) as u32;
    let h = (n.wrapping_add(TBUF_ROW - 1) / TBUF_ROW) as u32;
    let row = (u64::from(w) * u64::from(bpb)).div_ceil(align) * align;
    Some(TbufRows { w, h, row: row as u32, packed: h == 1 || row == TBUF_ROW * u64::from(bpb) })
}

/// The offset of `level` in a layer, and the GOB columns the level is laid out with.
fn level_walk(d: &TexDesc, level: u32, s: Shape, tile_h: u32, tile_d: u32, t: Format) -> (u64, u32) {
    let sh = tile_shape_h(d, s.dims, t, tile_h);
    let pw = packaged_width_log2(d);
    // GOB columns of a tile
    let tw = if pw != 0 { 1 << pw } else { (128u32 >> (sh + tile_d)).max(1) };
    let mut tiled = sparse_of(d) || pw != 0;
    let mut off = 0u64;
    for i in 0.. {
        let l = level_dims(d, s, t, i);
        let (th, td) = (adj_tile(tile_h, 8, l.rows), adj_tile(tile_d, 1, l.slices));
        let (mut wg, hg) = (l.row_bytes.wrapping_add(63) / 64, l.rows.wrapping_add(7) / 8);
        tiled = tiled && l.row_bytes >= tw * 64 && l.rows >= 8 << sh && l.slices >= 1 << tile_d;
        if tiled {
            wg = wg.wrapping_add(tw - 1) / tw * tw;
        }
        if i == level {
            return (off, wg);
        }
        let ht = hg.wrapping_add((1 << th) - 1) >> th;
        let dt = l.slices.wrapping_add((1 << td) - 1) >> td;
        let bytes = u64::from(wg).wrapping_mul(u64::from(ht)).wrapping_mul(u64::from(dt)) << (9 + th + td);
        if i == 32 {
            // from here every level is one block of one texel: the same bytes each, so the walk can end
            return (off.wrapping_add(bytes.wrapping_mul(u64::from(level - 32))), wg);
        }
        off = off.wrapping_add(bytes);
    }
    unreachable!("the walk returns at its level")
}

fn layer_bytes(d: &TexDesc, s: Shape, tile_h: u32, tile_d: u32, t: Format) -> u64 {
    let mut ls = level_walk(d, d.levels.max(1), s, tile_h, tile_d, t).0;
    if sparse_of(d) {
        ls = ls.wrapping_add(SPARSE_TILE - 1) & !(SPARSE_TILE - 1);
    }
    if s.layered {
        let hh = blocks(s.h, t.bh);
        let (mut th, mut td) = (tile_h, tile_d);
        while th != 0 && hh <= 8 << (th - 1) {
            th -= 1;
        }
        while td != 0 && s.z <= 1 << (td - 1) {
            td -= 1;
        }
        let pw = packaged_width_log2(d);
        let sh = if pw != 0 { pw + tile_h + tile_d + 9 } else { th + td + 9 };
        let g = ls >> sh;
        if ls != g << sh {
            ls = g.wrapping_add(1) << sh;
        }
    }
    ls
}

/// Where a level lies in its layer and how it is laid out.
struct LevelPlace {
    offset: u64,
    gobs: u32,
    th: u32,
    td: u32,
}

/// The place of `level` in a block-linear texture whose layout is `l`: one walk of the chain, where the four public functions
/// each make the layout again.
fn level_place(d: &TexDesc, l: &TexLayout, level: u32) -> LevelPlace {
    let (t, s) = (format(d.format), shape(d));
    let (offset, gobs) = level_walk(d, level, s, l.tile_h, l.tile_d, t);
    let dims = level_dims(d, s, t, level);
    LevelPlace { offset, gobs, th: adj_tile(l.tile_h, 8, dims.rows), td: adj_tile(l.tile_d, 1, dims.slices) }
}

/// Whether the texture is block-linear with a known format: the others have no levels to walk.
fn block_linear(d: &TexDesc) -> bool {
    format(d.format).bpb != 0 && d.flags & 0x50 == 0 && d.target != 10
}

/// The offset of `level` from the start of its layer; 0 for a texture that is not block-linear.
pub(crate) fn level_offset(d: &TexDesc, level: u32) -> u64 {
    if !block_linear(d) {
        return 0;
    }
    let l = layout(d);
    level_walk(d, level, shape(d), l.tile_h, l.tile_d, format(d.format)).0
}

/// The width of `level` in GOBs as it is laid out: padded to whole tiles in a sparse or packaged texture's tiled levels.
pub(crate) fn level_gobs(d: &TexDesc, level: u32) -> u32 {
    if !block_linear(d) {
        return 0;
    }
    let l = layout(d);
    level_walk(d, level, shape(d), l.tile_h, l.tile_d, format(d.format)).1
}

/// log2 of the block height and depth of `level`, which shrink with the level.
pub(crate) fn level_tiles(d: &TexDesc, level: u32) -> (u32, u32) {
    let (l, dims) = (layout(d), level_dims(d, shape(d), format(d.format), level));
    (adj_tile(l.tile_h, 8, dims.rows), adj_tile(l.tile_d, 1, dims.slices))
}

/// A sparse texture's tiled levels (those before the mip tail) and one 64 KB tile in texels.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub(crate) struct SparseTiles {
    /// How many levels are tiled.
    pub(crate) levels: u32,
    /// A tile's width in texels.
    pub(crate) tw: u32,
    /// A tile's height in texels.
    pub(crate) th: u32,
    /// A tile's depth in texels.
    pub(crate) td: u32,
}

/// The tiles of a sparse texture; all zero for one that is not sparse.
pub(crate) fn sparse_tiles(d: &TexDesc) -> SparseTiles {
    let (t, s) = (format(d.format), shape(d));
    if !sparse_of(d) || t.bpb == 0 {
        return SparseTiles::default();
    }
    let (sx, sy) = samples_xy(d.samples);
    let l = layout(d);
    let sh = tile_shape_h(d, s.dims, t, l.tile_h);
    let gw = (128u32 >> (sh + l.tile_d)).max(1); // as level_walk
    let tiled = |level: &u32| {
        let dims = level_dims(d, s, t, *level);
        dims.row_bytes >= gw * 64 && dims.rows >= 8 << sh && dims.slices >= 1 << l.tile_d
    };
    SparseTiles {
        levels: (0..d.levels.max(1)).take_while(tiled).count() as u32,
        tw: gw * 64 / u32::from(t.bpb) * u32::from(t.bw) / sx,
        th: if s.dims >= 2 { (8 << sh) * u32::from(t.bh) / sy } else { 1 },
        td: if s.dims >= 3 { 1 << l.tile_d } else { 1 },
    }
}

/// Bytes in the pieces a row is copied in: 16 bytes of a row are contiguous in a GOB in both orders.
pub(crate) const PIECE: usize = 16;

/// An image's rows and its storage.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Geom {
    /// Bytes in a block row.
    pub(crate) row_bytes: u32,
    /// Block rows.
    pub(crate) rows: u32,
    /// Slices of a 3D level, else 1.
    pub(crate) slices: u32,
    /// Where the image starts in the texture's storage.
    pub(crate) base: u64,
    /// log2 of this level's block height in GOBs.
    pub(crate) th: u32,
    /// log2 of this level's block depth in GOBs.
    pub(crate) td: u32,
    /// Bytes per block.
    pub(crate) bpb: u32,
    /// Bytes of a row as it is laid out: padded to whole tiles in a sparse or packaged texture's tiled levels.
    pub(crate) row_laid: u32,
    /// The Switch 2's GOB order.
    pub(crate) switch2: bool,
}

/// Offsets of a row's four 16-byte pieces in a GOB.
pub(crate) const KOX: [[u64; 4]; 2] = [[0, 32, 256, 288], [0, 64, 256, 320]];
/// Offsets of a GOB's eight rows.
pub(crate) const KOY: [[u64; 8]; 2] = [[0, 16, 64, 80, 128, 144, 192, 208], [0, 16, 32, 48, 128, 144, 160, 176]];

impl Geom {
    /// The image at `level` of `layer`; `None` for a multisample, linear or buffer texture, an unknown format, and a level or layer the
    /// texture does not have.
    pub(crate) fn of(d: &TexDesc, level: u32, layer: u32) -> Option<Self> {
        if matches!(d.target, 5 | 6 | 10) || d.flags & 0x50 != 0 || d.samples > 1 {
            return None;
        }
        let t = format(d.format);
        let l = layout(d);
        if t.bpb == 0 || level >= d.levels.max(1) || layer >= l.layers {
            return None;
        }
        let one_d = matches!(d.target, 0 | 3);
        let row_bytes = blocks(mip(d.width, level), t.bw).wrapping_mul(u32::from(t.bpb));
        let place = level_place(d, &l, level);
        Some(Self {
            row_bytes,
            rows: blocks(if one_d { 1 } else { mip(d.height, level) }, t.bh),
            slices: if d.target == 2 { mip(d.depth.max(1), level) } else { 1 },
            base: u64::from(layer).wrapping_mul(l.layer_size).wrapping_add(place.offset),
            th: place.th,
            td: place.td,
            bpb: u32::from(t.bpb),
            row_laid: place.gobs.wrapping_mul(64).max(row_bytes),
            switch2: d.gob_order != 0,
        })
    }

    /// One slice of a level `row_laid` bytes wide as laid out and `rows` high, for [`Geom::byte_offset`] alone; `None` for block sizes no layout has
    pub(crate) fn laid(row_laid: u32, rows: u32, th: u32, td: u32, switch2: bool) -> Option<Self> {
        (th <= 15 && td <= 15).then_some(Self { row_bytes: row_laid, rows, slices: 1, base: 0, th, td, bpb: 1, row_laid, switch2 })
    }

    /// Bytes of a block.
    pub(crate) const fn block(&self) -> u64 {
        512 << (self.th + self.td)
    }

    const fn gobs_x(&self) -> u64 {
        (self.row_laid as u64 + 63) >> 6
    }

    const fn blocks_y(&self) -> u64 {
        (self.rows as u64 + (8 << self.th) - 1) >> (3 + self.th)
    }

    /// The offset from the image's start of the first byte of block row `y` of slice `z`. It is exact for every row of an image
    /// whose [`Geom::extent`] exists; past that the 64-bit sums wrap, as the C's.
    pub(crate) const fn row_offset(&self, z: u32, y: u32) -> u64 {
        let (z, y, bh) = (z as u64, y as u64, 1u64 << self.th);
        let deep = (z >> self.td).wrapping_mul(self.gobs_x()).wrapping_mul(self.blocks_y()).wrapping_mul(self.block());
        let down = (y >> (3 + self.th)).wrapping_mul(self.gobs_x()).wrapping_mul(self.block());
        let inside = ((z & ((1 << self.td) - 1)) * bh + ((y & (8 * bh - 1)) >> 3)) * 512 + KOY[self.switch2 as usize][(y & 7) as usize];
        deep.wrapping_add(down).wrapping_add(inside)
    }

    /// The offset from the image's start of byte `x` of block row `y` of slice `z`: the reference formula, which the piece
    /// offsets hoist.
    pub(crate) const fn byte_offset(&self, x: u32, y: u32, z: u32) -> u64 {
        let (bh, bd) = (1u64 << self.th, 1u64 << self.td);
        let (xw, yw, zw) = (x as u64, y as u64, z as u64);
        let deep = (zw / bd).wrapping_mul(self.gobs_x()).wrapping_mul(self.blocks_y()).wrapping_mul(self.block());
        let down = (yw / (8 * bh)).wrapping_mul(self.gobs_x()).wrapping_mul(self.block());
        let inside = ((zw % bd) * bh + (yw % (8 * bh)) / 8) * 512 + gob_offset(x, y, self.switch2) as u64;
        deep.wrapping_add(down).wrapping_add((xw / 64).wrapping_mul(self.block())).wrapping_add(inside)
    }

    /// The offset from the image's start of 16-byte piece `j` of block row `y` of slice `z`.
    #[cfg(test)]
    pub(crate) const fn piece_offset(&self, z: u32, y: u32, j: u32) -> u64 {
        self.row_offset(z, y).wrapping_add(self.piece_in_row(j as usize))
    }

    /// The offset of piece `j` from its row's first byte.
    pub(crate) const fn piece_in_row(&self, j: usize) -> u64 {
        ((j >> 2) as u64).wrapping_mul(self.block()) + KOX[self.switch2 as usize][j & 3]
    }

    /// How many pieces a row has, the last one perhaps shorter than 16 bytes.
    pub(crate) const fn pieces(&self) -> u32 {
        self.row_bytes.div_ceil(PIECE as u32)
    }

    /// Bytes of piece `j`: 16, or what is left of the row; 0 past it.
    pub(crate) const fn piece_len(&self, j: u32) -> usize {
        let left = (self.row_bytes as usize).saturating_sub(j as usize * PIECE);
        if left < PIECE { left } else { PIECE }
    }

    /// Bytes of the rows in a buffer whose rows are `pitch` bytes apart; `None` when `pitch` is shorter than a row or the size
    /// does not fit.
    pub(crate) fn linear_len(&self, pitch: usize) -> Option<usize> {
        if pitch < self.row_bytes as usize {
            return None;
        }
        match (self.rows as usize).checked_mul(self.slices as usize)? {
            0 => Some(0),
            rows => (rows - 1).checked_mul(pitch)?.checked_add(self.row_bytes as usize),
        }
    }

    /// Bytes of storage, from the image's start, up to the last byte of the image: what a copy reads or writes lies below it.
    /// The offset grows with the slice, the row and the piece, so this is the end of the last piece of the last row. `None`
    /// when it does not fit.
    pub(crate) fn extent(&self) -> Option<usize> {
        let (Some(z), Some(y), Some(j)) = (self.slices.checked_sub(1), self.rows.checked_sub(1), self.pieces().checked_sub(1)) else {
            return Some(0);
        };
        // the widest product is 2^32 slices x 2^26 GOBs x 2^29 block rows x 2^39 bytes: it fits 128 bits
        let (z, y, bh, block) = (u128::from(z), u128::from(y), 1u128 << self.th, u128::from(self.block()));
        let (gobs_x, blocks_y) = (u128::from(self.gobs_x()), u128::from(self.blocks_y()));
        let deep = (z >> self.td) * gobs_x * blocks_y * block + (z & ((1 << self.td) - 1)) * bh * 512;
        let down = (y >> (3 + self.th)) * gobs_x * block + ((y & (8 * bh - 1)) >> 3) * 512 + u128::from(KOY[self.switch2 as usize][(y & 7) as usize]);
        let across = u128::from(j >> 2) * block + u128::from(KOX[self.switch2 as usize][(j & 3) as usize]) + self.piece_len(j) as u128;
        usize::try_from(deep + down + across).ok()
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    #[test]
    fn every_known_format_has_a_block() {
        let known = (0x01..=0x9C).filter(|&f| format(f).bpb != 0).count();
        assert_eq!(known, 0x9C); // every format from 1 to 0x9C
        for f in [-1, 0, 0x9D, 0x1000, i32::MIN, i32::MAX] {
            assert_eq!(format(f), Format { bpb: 0, bw: 1, bh: 1 });
        }
        assert_eq!(format(0x94), Format { bpb: 16, bw: 12, bh: 12 }); // the last sRGB ASTC
        assert_eq!((format(0x43).bpb, format(0x45).bpb, format(0x4B).bpb), (16, 8, 16));
        assert_eq!((format(0x19).bpb, format(0x22).bpb), (3, 12));
    }

    #[test]
    fn a_gob_is_a_permutation_of_its_512_bytes() {
        for switch2 in [false, true] {
            let mut seen = [false; 512];
            for y in 0..8 {
                for x in 0..64 {
                    let at = gob_offset(x, y, switch2) as usize;
                    assert!(!seen[at], "{x} {y}");
                    seen[at] = true;
                }
            }
            assert!(seen.iter().all(|&s| s));
        }
    }

    #[test]
    fn the_two_orders_differ_only_in_bits_5_and_6() {
        for y in 0..8 {
            for x in 0..64 {
                let (a, b) = (gob_offset(x, y, false), gob_offset(x, y, true));
                let swapped = (a & !0x60) | ((a & 0x20) << 1) | ((a & 0x40) >> 1);
                assert_eq!(b, swapped, "{x} {y}");
            }
        }
    }

    fn tex(target: i32, format: i32, width: u32, height: u32, depth: u32, levels: u32) -> TexDesc {
        TexDesc { target, format, width, height, depth, levels, ..TexDesc::default() }
    }

    #[test]
    fn kinds_that_are_not_block_linear() {
        let unknown = layout(&tex(1, 0, 64, 64, 1, 1));
        assert_eq!((unknown.size, unknown.align, unknown.bpb, unknown.layers), (0, 512, 0, 1));
        let buffer = layout(&tex(10, 0x22, 100, 1, 1, 1)); // 12 bytes a texel aligns to 4
        assert_eq!((buffer.size, buffer.align), (1200, 4));
        let linear = layout(&TexDesc { flags: 0x10, ..tex(1, 0x25, 100, 10, 1, 1) });
        assert_eq!((linear.size, linear.align), (416 * 10, 32));
        let target = layout(&TexDesc { flags: 0x40, stride: 1000, ..tex(1, 0x25, 100, 10, 1, 1) });
        assert_eq!((target.size, target.align), (10_000, 128));
        for d in [tex(1, 0, 64, 64, 1, 1), tex(10, 0x25, 64, 1, 1, 1), TexDesc { flags: 0x10, ..tex(1, 0x25, 64, 64, 1, 1) }] {
            assert_eq!((level_offset(&d, 3), level_gobs(&d, 0)), (0, 0));
        }
    }

    #[test]
    fn arrays_cubes_and_volumes() {
        assert_eq!(layout(&tex(8, 0x25, 64, 64, 0, 1)).layers, 6);
        assert_eq!(layout(&tex(4, 0x25, 64, 64, 5, 1)).layers, 5);
        assert_eq!(layout(&tex(3, 0x25, 64, 7, 0, 1)).layers, 7); // a 1D array's layers are its height
        assert_eq!(layout(&tex(0, 0x25, 64, 7, 9, 1)).layers, 1);
        let cube = layout(&tex(8, 0x25, 64, 64, 0, 1));
        assert_eq!(cube.size, cube.layer_size * 6);
        let volume = layout(&tex(2, 0x25, 64, 64, 16, 1));
        assert_eq!((volume.tile_h, volume.tile_d, volume.layers), (0, 4, 1));
        assert_eq!(level_tiles(&tex(2, 0x25, 64, 64, 16, 5), 3), (0, 1)); // 2 slices left: blocks 2 deep
    }

    #[test]
    fn minimal_layout_takes_one_gob_blocks_when_they_are_smaller() {
        let d = tex(1, 0x25, 64, 40, 1, 1);
        assert_eq!((layout(&d).tile_h, layout(&TexDesc { flags: 0x200, ..d }).tile_h), (2, 0));
        assert!(layout(&TexDesc { flags: 0x200, ..d }).size < layout(&d).size);
    }

    #[test]
    fn texture_buffers() {
        assert_eq!(tbuf_rows(100, 4, 0), Some(TbufRows { w: 100, h: 1, row: 400, packed: true }));
        assert_eq!(tbuf_rows(16385, 3, 16), Some(TbufRows { w: 16384, h: 2, row: 49152, packed: true }));
        assert_eq!(tbuf_rows(16385, 3, 4096).map(|r| r.packed), Some(true));
        assert_eq!(tbuf_rows(16385, 3, 5000).map(|r| r.packed), Some(false));
        assert_eq!(tbuf_rows(5, 0, 1), None);
    }

    #[test]
    fn sparse_and_packaged_levels_are_padded_to_tiles() {
        let sparse = TexDesc { flags: 0x20, ..tex(1, 0x25, 1000, 1000, 1, 10) };
        let l = layout(&sparse);
        assert_eq!((l.align, l.tile_h, l.size % SPARSE_TILE), (0x10000, 4, 0));
        assert_eq!(level_gobs(&sparse, 0), 64); // 4000 bytes are 63 GOBs, padded to tiles of 8
        assert_eq!(level_gobs(&TexDesc { flags: 0, ..sparse }, 0), 63);
        assert_eq!(sparse_tiles(&sparse), SparseTiles { levels: 3, tw: 128, th: 128, td: 1 });
        assert_eq!(sparse_tiles(&TexDesc { flags: 0, ..sparse }), SparseTiles::default());
        let packaged = TexDesc { pkg_layout: (2 | 3 << 8) + 1, ..tex(1, 0x25, 1000, 1000, 1, 1) };
        assert_eq!((layout(&packaged).tile_h, level_gobs(&packaged, 0)), (2, 64));
    }

    #[test]
    fn a_level_far_past_the_chain_does_not_walk_forever() {
        let d = tex(1, 0x25, 256, 256, 1, 9);
        let (at_32, at_33) = (level_offset(&d, 32), level_offset(&d, 33));
        assert_eq!(at_33 - at_32, 512); // one GOB a level
        assert_eq!(level_offset(&d, u32::MAX), at_32 + 512 * u64::from(u32::MAX - 32));
        assert_eq!(level_tiles(&d, u32::MAX), (0, 0));
        let _ = layout(&TexDesc { levels: u32::MAX, ..d });
    }

    #[test]
    fn refusals() {
        let d = tex(1, 0x25, 64, 64, 1, 2);
        assert!(Geom::of(&d, 0, 0).is_some());
        for bad in
            [TexDesc { target: 5, ..d }, TexDesc { target: 6, ..d }, TexDesc { target: 10, ..d }, TexDesc { flags: 0x10, ..d }, TexDesc { flags: 0x40, ..d }]
        {
            assert!(Geom::of(&bad, 0, 0).is_none());
        }
        assert!(Geom::of(&TexDesc { samples: 2, ..d }, 0, 0).is_none() && Geom::of(&TexDesc { samples: 1, ..d }, 0, 0).is_some());
        assert!(Geom::of(&TexDesc { format: 0, ..d }, 0, 0).is_none());
        assert!(Geom::of(&d, 2, 0).is_none() && Geom::of(&d, 1, 0).is_some() && Geom::of(&TexDesc { levels: 0, ..d }, 0, 0).is_some());
        assert!(Geom::of(&tex(8, 0x25, 64, 64, 0, 1), 0, 5).is_some() && Geom::of(&tex(8, 0x25, 64, 64, 0, 1), 0, 6).is_none());
    }

    #[test]
    fn pieces_agree_with_the_byte_offsets() {
        let cases =
            [tex(1, 0x25, 100, 60, 1, 1), tex(2, 0x25, 70, 50, 20, 1), tex(1, 0x19, 77, 33, 1, 1), TexDesc { gob_order: 1, ..tex(1, 0x25, 100, 60, 1, 1) }];
        for d in cases {
            let g = Geom::of(&d, 0, 0).unwrap();
            for z in [0, g.slices - 1] {
                for y in 0..g.rows {
                    for j in 0..g.pieces() {
                        assert_eq!(g.piece_offset(z, y, j), g.byte_offset(j * 16, y, z), "{d:?} {z} {y} {j}");
                    }
                }
            }
            assert_eq!(g.piece_len(g.pieces()), 0);
            assert_eq!((0..g.pieces()).map(|j| g.piece_len(j)).sum::<usize>(), g.row_bytes as usize);
        }
    }

    #[test]
    fn blocks_follow_each_other_across_down_and_deep() {
        // 3 GOBs across, 2 block rows of 2 GOBs, blocks 2 deep
        let g = Geom { row_bytes: 192, rows: 32, slices: 4, base: 0, th: 1, td: 1, bpb: 4, row_laid: 192, switch2: false };
        let block = 512 * 2 * 2;
        assert_eq!(g.byte_offset(64, 0, 0), block);
        assert_eq!(g.byte_offset(0, 16, 0), 3 * block);
        assert_eq!(g.byte_offset(0, 8, 0), 512); // the second GOB of the block's first slice
        assert_eq!(g.byte_offset(0, 0, 1), 2 * 512); // the block's second slice
        assert_eq!(g.byte_offset(0, 0, 2), 3 * 2 * block); // the next layer of blocks
        let huge = Geom { row_bytes: u32::MAX, rows: u32::MAX, slices: u32::MAX, th: 15, td: 15, row_laid: u32::MAX, switch2: true, ..g };
        assert_eq!(huge.byte_offset(u32::MAX, u32::MAX, u32::MAX) % 16, 15); // extremes wrap, they do not panic
    }

    #[test]
    fn linear_sizes() {
        let g = Geom::of(&tex(2, 0x25, 10, 4, 3, 1), 0, 0).unwrap();
        assert_eq!((g.linear_len(40), g.linear_len(64), g.linear_len(39)), (Some(480), Some(11 * 64 + 40), None));
        assert_eq!(g.linear_len(usize::MAX), None);
    }

    #[test]
    fn the_extent_is_the_end_of_the_last_byte() {
        let cases =
            [tex(1, 0x25, 100, 60, 1, 1), tex(2, 0x25, 70, 50, 20, 1), tex(1, 0x19, 77, 33, 1, 1), TexDesc { gob_order: 1, ..tex(1, 0x01, 100, 61, 1, 1) }];
        for d in cases {
            let g = Geom::of(&d, 0, 0).unwrap();
            let mut end = 0;
            for z in 0..g.slices {
                for y in 0..g.rows {
                    for j in 0..g.pieces() {
                        end = end.max(g.piece_offset(z, y, j) as usize + g.piece_len(j));
                    }
                }
            }
            assert_eq!(g.extent(), Some(end), "{d:?}");
        }
        // a width that wraps to no block at all, and a size no storage has
        assert_eq!(Geom::of(&tex(1, 0x42, u32::MAX, 8, 1, 1), 0, 0).unwrap().extent(), Some(0));
        let huge = Geom { row_bytes: u32::MAX, rows: u32::MAX, slices: u32::MAX, base: 0, th: 15, td: 15, bpb: 16, row_laid: u32::MAX, switch2: false };
        assert_eq!(huge.extent(), None);
    }
}
