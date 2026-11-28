// nvn_deswizzle_written's run list: the host's Rust library has no allocator, so it hands each run back here (dm/host/rust/src/tex_ffi.rs dm_tex_written)
#include "nvn_deswizzle.h"
#include <stdlib.h>
#include <unistd.h>

int dm_tex_written(const nvn_texdesc *d, unsigned level, unsigned layer, const uint8_t *src, size_t src_len, uint64_t src_at,
                   const uint8_t *wpg, uintptr_t wpg_base, size_t wpg_n, unsigned page_shift, uint8_t *dst, size_t dst_len, size_t dst_pitch,
                   int (*give)(void *ctx, nvn_dwr_t run), void *ctx, uint64_t *nbytes);

typedef struct { nvn_dwr_t **runs; unsigned *n, *cap; } dwr_list;
static int dwr_append(void *ctx, nvn_dwr_t r) {
    dwr_list *l = ctx;
    if (*l->n == *l->cap) {
        unsigned nc = *l->cap ? *l->cap * 2 : 64;
        nvn_dwr_t *g = realloc(*l->runs, nc * sizeof *g);
        if (!g) return -1;
        *l->runs = g; *l->cap = nc;
    }
    (*l->runs)[(*l->n)++] = r;
    return 0;
}
int nvn_deswizzle_written(const nvn_texdesc *d, unsigned level, unsigned layer, const void *src, size_t src_len, uint64_t src_at,
                          const uint8_t *wpg, uintptr_t wpg_base, unsigned wpg_n, void *dst, size_t dst_len, size_t dst_pitch,
                          nvn_dwr_t **runs, unsigned *nruns, unsigned *cap, uint64_t *nbytes) {
    dwr_list l = {runs, nruns, cap};
    uint64_t nb = 0;
    if (dm_tex_written(d, level, layer, src, src_len, src_at, wpg, wpg_base, wpg_n, (unsigned)__builtin_ctzl((unsigned long)getpagesize()), dst, dst_len, dst_pitch,
                       dwr_append, &l, &nb)) return -1;
    if (nbytes) *nbytes = nb;
    return 0;
}
