// nn::vi: the display, layer and native window handed to NVN's window builder are host static objects.
#include "../host/hle.h"
#include "nvn/nvn_mtl.h"
#include <pthread.h>
#include <stdarg.h>
#include <stdatomic.h>

static struct { uint32_t magic; } g_display = {0x50534944}, g_layer = {0x5259414c};
static struct { uint32_t magic; void *layer; } g_native = {0x4e49574e, 0};

HLE_FORCE("_ZN2nn2vi10InitializeEv", "display service init; the host has no vi service", void, h_vi_Init, void) {}
HLE_FORCE("_ZN2nn2vi18OpenDefaultDisplayEPPNS0_7DisplayE", "open default display; the host returns a static object", Result, h_vi_OpenDisp, void **out) {
    *out = &g_display; return RES_OK;
}
HLE_FORCE("_ZN2nn2vi11CreateLayerEPPNS0_5LayerEPNS0_7DisplayE", "create layer; the host returns a static object", Result, h_vi_CreateLayer, void **out, void *disp) {
    (void)disp; *out = &g_layer; return RES_OK;
}
HLE_FORCE("_ZN2nn2vi15GetNativeWindowEPPvPNS0_5LayerE", "native window handle, passed to the NVN window builder; the host returns a static object", Result, h_vi_GetNative, void **out, void *layer) {
    (void)layer; *out = &g_native; return RES_OK;
}
HLE_FORCE("_ZN2nn2vi12DestroyLayerEPNS0_5LayerE", "destroy layer; host static object", void, h_vi_DestroyLayer, void *layer) { (void)layer; }
HLE_FORCE("_ZN2nn2vi12CloseDisplayEPNS0_7DisplayE", "close display; host static object", void, h_vi_CloseDisp, void *disp) { (void)disp; }
HLE_FORCE("_ZN2nn2vi8FinalizeEv", "display service shutdown; the host has no vi service", void, h_vi_Fini, void) {}

// Switch 2 HDR / VRR calls: the host has a fixed refresh rate, and vi2 has no layer object here. With DM_HDR set, the HDR status answer and the layer HDR metadata the game
// sets are logged when they change, each at most a line a second with the changes left out since its last line (games call them every frame)
typedef struct { pthread_mutex_t mu; uint32_t v[2]; int seen; uint64_t at_ns; unsigned skipped; } vi_hdr_track;
#define VI_HDR_TRACK {PTHREAD_MUTEX_INITIALIZER, {0}, 0, 0, 0}
__attribute__((format(printf, 4, 5))) static void vi_hdr_log(vi_hdr_track *t, uint32_t a, uint32_t b, const char *fmt, ...) {
    if (!mtl_hdr_requested()) return;
    uint32_t v[2] = {a, b};
    pthread_mutex_lock(&t->mu);
    uint64_t now = now_ns();   // inside the lock: a time read before it could be older than at_ns
    int changed = !t->seen || memcmp(t->v, v, sizeof v), due = !t->at_ns || now - t->at_ns >= 1000000000ull;
    if (changed) { t->seen = 1; memcpy(t->v, v, sizeof v); }
    if (!due || (!changed && !t->skipped)) { t->skipped += (unsigned)changed; pthread_mutex_unlock(&t->mu); return; }
    unsigned skipped = t->skipped - (changed ? 0 : 1);   // an unchanged call that logs reports the last skipped change itself
    t->skipped = 0; t->at_ns = now;
    pthread_mutex_unlock(&t->mu);
    char line[160];
    va_list ap;
    va_start(ap, fmt); vsnprintf(line, sizeof line, fmt, ap); va_end(ap);
    if (skipped) LOG("vi::%s (frame %llu; %u changes not logged since the last line)", line, (unsigned long long)dm_nvn_frame_count(), skipped);
    else LOG("vi::%s (frame %llu)", line, (unsigned long long)dm_nvn_frame_count());
}
// The SDK's DefaultDisplay::QueryHdrStatus writes the format as a u32, the flag as format == 1 and the peak as a u16 in nits. The answer is the present's (mtl_hdr_vi): HDR
// output with Game's HDR on a screen with EDR headroom, so a game that renders HDR does; SDR otherwise. Read at every call: Ocarina of Time asks every frame.
HLE_FORCE("_ZN2nn2vi21QueryDisplayHdrStatusEPbPNS0_15HdrOutputFormatEPtPKNS0_7DisplayE", "display HDR status: HDR with DM_HDR=2 on a screen with EDR headroom, else SDR", Result, h_vi_HdrStatus,
          uint8_t *on, uint32_t *fmt, uint16_t *peak, const void *disp) {
    (void)disp;
    static vi_hdr_track t = VI_HDR_TRACK;
    uint16_t p;
    int hdr = mtl_hdr_vi(&p);
    vi_hdr_log(&t, (uint32_t)hdr, p, "QueryDisplayHdrStatus: %s, format %d, peak %u nits", hdr ? "HDR" : "SDR", hdr, p);
    if (on) *on = (uint8_t)hdr;
    if (fmt) *fmt = (uint32_t)hdr;
    if (peak) *peak = p;
    return RES_OK;
}
HLE_FORCE("_ZN2nn2vi25QueryDisplayHdrPaperWhiteEPtPKNS0_7DisplayE", "display HDR paper white: 203 nits (BT.2408), read while HDR is reported", Result, h_vi_PaperWhite, uint16_t *nits, const void *disp) {
    (void)disp; if (nits) *nits = MTL_HDR_PAPER_WHITE; return RES_OK; }
HLE_FORCE("_ZN2nn2vi24QueryDisplayVrrSupportedEPbPKNS0_7DisplayE", "display VRR: not supported (fixed refresh rate)", Result, h_vi_VrrSupported, uint8_t *on, const void *disp) {
    (void)disp; if (on) *on = 0; return RES_OK; }
HLE_FORCE("_ZN2nn2vi23SetDisplayVrrCapabilityEPNS0_7DisplayEb", "display VRR capability: the host has no VRR", Result, h_vi_SetVrr, void *disp, unsigned on) {
    (void)disp; (void)on; return RES_OK; }
HLE_FORCE("_ZN2nn2vi28SetLayerExtendedSwapIntervalEPNS0_5LayerEii", "layer extended swap interval: needs VRR, which the host has not; NVN's swap interval stays", Result, h_vi_ExtSwap,
          void *layer, int a, int b) {
    (void)layer;
    static atomic_int once;
    if (!atomic_exchange(&once, 1)) LOG("vi::SetLayerExtendedSwapInterval %d %d: no VRR on the host, the NVN swap interval stays", a, b);
    return RES_OK;
}
HLE_FORCE("_ZN2nn2vi30ClearLayerExtendedSwapIntervalEPNS0_5LayerE", "layer extended swap interval cleared", Result, h_vi_ExtSwapClear, void *layer) { (void)layer; return RES_OK; }
// The layer metadata has nothing to apply: the HDR layer takes none (docs/reference/rendering.md#hdr-output). The luminance ranges are (u16 min, u16 max) in nits.
HLE_FORCE("_ZN2nn2vi35SetLayerNextHdrContentGamutMetadataEPNS0_5LayerENS0_15HdrContentGamutE", "layer HDR metadata: nothing to apply; logged with DM_HDR set", Result, h_vi_HdrGamut, void *layer, uint32_t g) {
    (void)layer;
    static vi_hdr_track t = VI_HDR_TRACK;
    vi_hdr_log(&t, g, 0, "SetLayerNextHdrContentGamutMetadata: gamut %u", g);
    return RES_OK;
}
HLE_FORCE("_ZN2nn2vi39SetLayerNextHdrToSdrToneMappingMetadataEPNS0_5LayerENS0_14HdrToneMappingE", "layer HDR metadata: nothing to apply; logged with DM_HDR set", Result, h_vi_HdrToneMap, void *layer, uint32_t m) {
    (void)layer;
    static vi_hdr_track t = VI_HDR_TRACK;
    vi_hdr_log(&t, m, 0, "SetLayerNextHdrToSdrToneMappingMetadata: tone mapping %u", m);
    return RES_OK;
}
HLE_FORCE("_ZN2nn2vi52SetLayerNextHdrExtendedContentLuminanceRangeMetadataEPNS0_5LayerEtt", "layer HDR metadata: nothing to apply; logged with DM_HDR set", Result, h_vi_HdrExtLum,
          void *layer, uint32_t lo, uint32_t hi) {
    (void)layer;
    static vi_hdr_track t = VI_HDR_TRACK;
    vi_hdr_log(&t, lo & 0xffff, hi & 0xffff, "SetLayerNextHdrExtendedContentLuminanceRangeMetadata: min %u, max %u nits", lo & 0xffff, hi & 0xffff);
    return RES_OK;
}
HLE_FORCE("_ZN2nn2vi52SetLayerNextHdrStandardContentLuminanceRangeMetadataEPNS0_5LayerEtt", "layer HDR metadata: nothing to apply; logged with DM_HDR set", Result, h_vi_HdrStdLum,
          void *layer, uint32_t lo, uint32_t hi) {
    (void)layer;
    static vi_hdr_track t = VI_HDR_TRACK;
    vi_hdr_log(&t, lo & 0xffff, hi & 0xffff, "SetLayerNextHdrStandardContentLuminanceRangeMetadata: min %u, max %u nits", lo & 0xffff, hi & 0xffff);
    return RES_OK;
}
