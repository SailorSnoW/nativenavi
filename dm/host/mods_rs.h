// Rust half of hle_mods.c (rust/src/mods.rs): reads a mod's patch files and checks each patch against the image.
#pragma once
#include <stddef.h>
#include <stdint.h>

// off: as the file gives it, from the NSO's 0x100-byte header; the bytes: data[at..at + len), or with fill (an IPS run-length record) data[at], len times
typedef struct { uint64_t off, len, at, fill; } dm_mods_rec;
// A module's image up to its key page; changed: <name>.changed.tsv's runs (offset, length) in order, changed_ok: the list is of this build;
// k18_off: byte offset of the K18 thread slot from tpidrro_el0 (0 disables load-time x18 trampolines)
typedef struct {
    const uint8_t *base; uint64_t len, text_end, ro_off;
    const uint32_t (*changed)[2]; size_t nchanged; int changed_ok;
    uint32_t k18_off;
} dm_mods_image;
_Static_assert(sizeof(dm_mods_rec) == 32 && sizeof(dm_mods_image) == 56, "mods.rs RecOut and mods_ffi.rs Image are these sizes");

// The records of a .pchtxt, or of an IPS / IPS32 file when ips: their count, -1 for an IPS file that is not whole; *data_len: the bytes kept for all of them (one for a run-length record).
// Those that fit whole are written to recs[0..cap) and data[0..data_cap), both initialized (calloc): call it once with no room to size them.
long dm_mods_parse(int ips, const uint8_t *file, size_t n, dm_mods_rec *recs, size_t cap, uint8_t *data, size_t data_cap, uint64_t *data_len);
// Why the patch cannot be made in the running image, NULL when it can. When tramp_off is non-null, rewritable x18 load/store words reserve 28 bytes each up to tramp_end.
// A refusal sets *at, the image offset it is about, and *final: no rewrite of the module makes it possible.
const char *dm_mods_refusal(const dm_mods_image *im, uint64_t off, const uint8_t *data, uint64_t len, int fill, uint64_t *tramp_off, uint64_t tramp_end, uint64_t *at, int *final);
// Writes a patch into base[0..image_len); 0, with nothing written, when it does not lie there.
int dm_mods_apply(uint8_t *base, uint64_t image_len, uint64_t off, const uint8_t *data, uint64_t len, int fill);
// Rewrites rewritable x18 load/store words touched by a record in [0, code_end) to branch into tramp_off..tramp_end inside base[0..size); returns count >= 0, or -1 on error.
int dm_mods_rewrite_x18(uint8_t *base, uint64_t size, uint64_t code_end, uint64_t off, uint64_t len, uint32_t k18_off, uint64_t *tramp_off, uint64_t tramp_end);
// id: a build ID as a patch file names it, with its trailing zeros cut or whole; build: a module's 32 digits
int dm_mods_bid_matches(const char *id, const char *build);
