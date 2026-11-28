// Fixture copies for a test whose buffers are a texture's whole storage and a level's rows: the lengths nvn_deswizzle.h asks for, taken from the layout.
// The copies themselves are tested with each buffer's own length in dm/gfx/tex/tests/t_tex.c and the library's tests (dm/host/rust/src/swizzle.rs).
#pragma once
#include "../tex/nvn_deswizzle.h"

static inline size_t t_storage_len(const nvn_texdesc *d) {
    nvn_texlayout L;
    nvn_tex_layout(d, &L);
    return (size_t)L.size;
}
static inline size_t t_rows_len(const nvn_texdesc *d, unsigned level, unsigned layer, size_t pitch) {
    uint32_t row_bytes, rows, slices, bpb;
    uint64_t base;
    unsigned th, td;
    if (nvn_deswizzle_geom(d, level, layer, &row_bytes, &rows, &slices, &base, &th, &td, &bpb) || !rows || !slices) return 0;
    return ((size_t)rows * slices - 1) * pitch + row_bytes;
}
static inline int t_deswizzle(const nvn_texdesc *d, unsigned level, unsigned layer, const void *storage, void *rows, size_t pitch) {
    return nvn_deswizzle(d, level, layer, storage, t_storage_len(d), rows, t_rows_len(d, level, layer, pitch), pitch);
}
static inline int t_swizzle(const nvn_texdesc *d, unsigned level, unsigned layer, const void *rows, size_t pitch, void *storage) {
    return nvn_swizzle(d, level, layer, rows, t_rows_len(d, level, layer, pitch), pitch, storage, t_storage_len(d));
}
