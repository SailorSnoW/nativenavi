// The present (swapchain texture to the CAMetalLayer), screenshots, texture dumps, presentation times and upscaling in the present.
static id<MTLSamplerState> g_blit_samp;
static uint64_t g_present_n;
static uint64_t g_present_ser;   // serial of the texture present_now last showed (tests: which of a present's pictures the display link showed)
// screenshot requests, checked at every present
#define SHOTQ_MAX 8
static struct { uint64_t frame; char path[1024]; } g_shotq[SHOTQ_MAX];
static int g_nshotq;
static pthread_mutex_t g_shotq_mu = PTHREAD_MUTEX_INITIALIZER;
static int present_encode(id<MTLCommandBuffer> cb, id<MTLTexture> src, id<MTLTexture> dst, const int crop[4]);
static int present_crop_rect(id<MTLTexture> src, const int crop[4], NSUInteger r[4]);
static double g_present_shape[2];
enum { PRESENT_FAILED, PRESENT_STANDARD, PRESENT_METALFX };
static int present_offscreen_m4_ex(id<MTLTexture> src, const int crop[4], id<MTLTexture> out, int use_fx, void (^done)(int));
static int present_offscreen_m4(id<MTLTexture> src, const int crop[4], id<MTLTexture> out, void (^done)(int));
static int present_offscreen_wait(id<MTLTexture> src, const int crop[4], id<MTLTexture> out);
// Native game picture size for a clean screenshot: the valid cropped rectangle from src, expanded along one axis when the game draws anamorphically
// so the picture keeps its presented aspect without downscaling either axis or letterboxing into the backing texture's shape.
static int present_capture_size(id<MTLTexture> src, const int crop[4], size_t *out_w, size_t *out_h) {
    NSUInteger r[4]; if (!present_crop_rect(src, crop, r)) return 0;
    double sw = g_present_shape[0], sh = g_present_shape[1];
    size_t w = r[2], h = r[3];
    if (sw > 0 && sh > 0) {
        double want = sw / sh, have = (double)w / (double)h;
        if (fabs(have / want - 1.0) >= 0.01) {
            if (have < want) w = (size_t)llround((double)h * want);
            else h = (size_t)llround((double)w / want);
        }
    }
    if (!w || !h) return 0;
    *out_w = w; *out_h = h;
    return 1;
}
static void grab_present_into(id<MTLTexture> src, const int crop[4], size_t w, size_t h, int use_fx, void (^cb)(CGImageRef)) {
    size_t row = w * 4;
    MTLTextureDescriptor *d = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatBGRA8Unorm width:w height:h mipmapped:NO];
    d.usage = MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead; d.storageMode = MTLStorageModePrivate;
    id<MTLTexture> out = w && h ? [g_dev newTextureWithDescriptor:d] : nil;
    id<MTLBuffer> buf = out ? [g_dev newBufferWithLength:row * h options:MTLResourceStorageModeShared] : nil;
    if (!buf) {
        MLOG("[RED] screenshot capture: cannot create output (%zux%zu)", w, h);
        cb(NULL);
        return;
    }
    // Each capture owns its scaler and textures until completion.
    void (^readback)(int) = ^(int ok) {
        if (!ok) { cb(NULL); return; }
        id<MTLCommandBuffer> cb2 = q_cb();
        id<MTLBlitCommandEncoder> b = [cb2 blitCommandEncoder];
        [b copyFromTexture:out sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0, 0, 0) sourceSize:MTLSizeMake(w, h, 1) toBuffer:buf destinationOffset:0 destinationBytesPerRow:row destinationBytesPerImage:row * h];
        [b endEncoding];
        [cb2 addCompletedHandler:^(id<MTLCommandBuffer> c) {
            CGImageRef img = NULL;
            if (c.status == MTLCommandBufferStatusCompleted) {
                CGColorSpaceRef cs = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
                CGContextRef ctx = CGBitmapContextCreate(buf.contents, w, h, 8, row, cs, kCGImageAlphaNoneSkipFirst | kCGBitmapByteOrder32Little);
                img = ctx ? CGBitmapContextCreateImage(ctx) : NULL;
                CGContextRelease(ctx);
                CGColorSpaceRelease(cs);
            }
            cb(img);
            CGImageRelease(img);
        }];
        [cb2 commit];
    };
    if (g_q4) { if (!present_offscreen_m4_ex(src, crop, out, use_fx, readback)) cb(NULL); }
    else {
        id<MTLCommandBuffer> draw = q_cb();
        if (!present_encode(draw, src, out, crop)) { cb(NULL); return; }
        [draw addCompletedHandler:^(id<MTLCommandBuffer> c) { readback(c.status == MTLCommandBufferStatusCompleted); }];
        [draw commit];
    }
}
// The whole-window screenshot: the present thread draws the next frame into an offscreen texture of the view's size. Under g_shotq_mu.
static void (^g_grab_cb)(CGImageRef img);
void mtl_grab_next_present(void (^cb)(CGImageRef img)) { pthread_mutex_lock(&g_shotq_mu); g_grab_cb = [cb copy]; pthread_mutex_unlock(&g_shotq_mu); }
static void grab_present(id<MTLTexture> src, const int crop[4], CGSize sz) {
    pthread_mutex_lock(&g_shotq_mu);
    void (^cb)(CGImageRef) = g_grab_cb;
    g_grab_cb = nil;
    pthread_mutex_unlock(&g_shotq_mu);
    if (!cb) return;
    grab_present_into(src, crop, (size_t)sz.width, (size_t)sz.height, 1, cb);
}
// Async clean screenshot of the next presented frame at the game's cropped presented size (dm.h dm_gfx_capture_next): skips MetalFX / screen scaling and, for SDR games,
// skips the inverse tone map (BGRA8Unorm -> ROUTE_COPY); PQ HDR games decode to SDR (ROUTE_PQ_SDR). Every non-NULL callback runs once with a CGImageRef or NULL.
static void (*g_cap_cb)(void *, void *); static void *g_cap_ctx; static uint64_t g_cap_id;
static _Atomic int g_cap_pending;
uint64_t dm_gfx_capture_next(void (*cb)(void *cgimage, void *ctx), void *ctx) {
    pthread_mutex_lock(&g_shotq_mu);
    void (*prev_cb)(void *, void *) = g_cap_cb; void *prev_ctx = g_cap_ctx;
    uint64_t id = cb ? ++g_cap_id : 0;
    g_cap_cb = cb; g_cap_ctx = cb ? ctx : NULL;
    atomic_store_explicit(&g_cap_pending, cb != NULL, memory_order_release);
    pthread_mutex_unlock(&g_shotq_mu);
    if (prev_cb) prev_cb(NULL, prev_ctx);
    return id;
}
void dm_gfx_capture_cancel(uint64_t id) {
    pthread_mutex_lock(&g_shotq_mu);
    void (*prev_cb)(void *, void *) = NULL; void *prev_ctx = NULL;
    if (g_cap_cb && (!id || g_cap_id == id)) {
        prev_cb = g_cap_cb; prev_ctx = g_cap_ctx; g_cap_cb = NULL; g_cap_ctx = NULL;
        atomic_store_explicit(&g_cap_pending, 0, memory_order_release);
    }
    pthread_mutex_unlock(&g_shotq_mu);
    if (prev_cb) prev_cb(NULL, prev_ctx);
}
static void grab_capture(id<MTLTexture> src, const int crop[4]) {
    pthread_mutex_lock(&g_shotq_mu);
    void (*cb)(void *, void *) = g_cap_cb; void *ctx = g_cap_ctx; g_cap_cb = NULL; g_cap_ctx = NULL;
    atomic_store_explicit(&g_cap_pending, 0, memory_order_release);
    pthread_mutex_unlock(&g_shotq_mu);
    if (!cb) return;
    size_t w = 0, h = 0;
    if (!present_capture_size(src, crop, &w, &h)) { cb(NULL, ctx); return; }
    grab_present_into(src, crop, w, h, 0, ^(CGImageRef img) { cb((void *)img, ctx); });
}
void dm_gfx_shot_at(long k, const char *path) {
    pthread_mutex_lock(&g_shotq_mu);
    if (g_nshotq < SHOTQ_MAX) {
        g_shotq[g_nshotq].frame = g_present_n + (uint64_t)(k > 0 ? k : 0);
        strlcpy(g_shotq[g_nshotq].path, path, sizeof g_shotq[0].path);
        g_nshotq++;
    }
    else MLOG("[RED] more than %d screenshot requests; dropping %s", SHOTQ_MAX, path);
    pthread_mutex_unlock(&g_shotq_mu);
}
// A window of 8-bit channels: its bytes are what a screenshot saves, and what the SDR present shows as they are
static int present_fmt_8bit(MTLPixelFormat pf) {
    return pf == MTLPixelFormatRGBA8Unorm || pf == MTLPixelFormatRGBA8Unorm_sRGB || pf == MTLPixelFormatBGRA8Unorm || pf == MTLPixelFormatBGRA8Unorm_sRGB;
}
// DM_NVN_SHOT_OUT=WIDTHxHEIGHT: the shot is the picture upscaled to that size by the present pass. Without it, a cropped window is captured the same way at its own size:
// outside the crop the texture holds stale texels that differ from run to run. A window of another format (a PQ window) is drawn the same way through its route into 8 bits.
static void shot(id<MTLTexture> src, const char *path, int screen, const int crop[4]) {
    static int out_w = -1, out_h;
    if (out_w < 0) {
        out_w = 0;
        const char *e = getenv("DM_NVN_SHOT_OUT");
        int w = 0, h = 0;
        char sep = 0, extra = 0;
        if (e && sscanf(e, "%d%c%d%c", &w, &sep, &h, &extra) == 3 && sep == 'x' && w > 0 && h > 0) { out_w = w; out_h = h; }
    }
    id<MTLTexture> read = src;
    NSUInteger r[4]; int cropped = screen && !out_w && present_crop_rect(src, crop, r) && (r[0] || r[1] || r[2] != src.width || r[3] != src.height);
    if ((out_w || cropped || !present_fmt_8bit(src.pixelFormat)) && screen) {
        NSUInteger ow = out_w ? (NSUInteger)out_w : src.width, oh = out_w ? (NSUInteger)out_h : src.height;
        MTLTextureDescriptor *d = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatBGRA8Unorm width:ow height:oh mipmapped:NO];
        d.usage = MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead; d.storageMode = MTLStorageModePrivate;
        id<MTLTexture> out = [g_dev newTextureWithDescriptor:d];
        if (!out) { MLOG("[RED] cannot create the screenshot output texture %lux%lu", (unsigned long)ow, (unsigned long)oh); return; }
        if (g_q4) { if (!present_offscreen_wait(src, crop, out)) return; }
        else {
            id<MTLCommandBuffer> cb = q_cb();
            if (!present_encode(cb, src, out, crop)) return;
            [cb commit];
            [cb waitUntilCompleted];
        }
        read = out;
    }
    if (!present_fmt_8bit(read.pixelFormat)) {
        MLOG("[RED] screenshot does not support format %lu", (unsigned long)read.pixelFormat);
        return;
    }
    size_t w = read.width, h = read.height, row = w * 4;
    id<MTLBuffer> buf = [g_dev newBufferWithLength:row * h options:MTLResourceStorageModeShared];
    id<MTLCommandBuffer> cb = q_cb();
    id<MTLBlitCommandEncoder> b = [cb blitCommandEncoder];
    [b copyFromTexture:read sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0, 0, 0) sourceSize:MTLSizeMake(w, h, 1)
              toBuffer:buf destinationOffset:0 destinationBytesPerRow:row destinationBytesPerImage:row * h];
    [b endEncoding]; [cb commit]; [cb waitUntilCompleted];
    if (cb.status != MTLCommandBufferStatusCompleted) { MLOG("[RED] screenshot %s: Metal readback did not complete", path); return; }
    if (screen && read == src && atomic_load_explicit(&g_origin_ll, memory_order_relaxed)) {   // the window image is stored bottom-up (g_origin_ll)
        uint8_t *p = buf.contents, *tmp = malloc(row);
        if (tmp) {
            for (size_t y = 0; y < h / 2; y++) {
                memcpy(tmp, p + y * row, row);
                memcpy(p + y * row, p + (h - 1 - y) * row, row);
                memcpy(p + (h - 1 - y) * row, tmp, row);
            }
            free(tmp);
        }
    }
    int bgra = read.pixelFormat == MTLPixelFormatBGRA8Unorm || read.pixelFormat == MTLPixelFormatBGRA8Unorm_sRGB;
    CGColorSpaceRef cs = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    CGBitmapInfo bi = bgra ? (kCGImageAlphaNoneSkipFirst | kCGBitmapByteOrder32Little) : (CGBitmapInfo)kCGImageAlphaNoneSkipLast;
    CGContextRef ctx = CGBitmapContextCreate(buf.contents, w, h, 8, row, cs, bi);
    CGImageRef img = ctx ? CGBitmapContextCreateImage(ctx) : NULL;
    CFURLRef url = CFURLCreateFromFileSystemRepresentation(NULL, (const UInt8 *)path, strlen(path), false);
    CGImageDestinationRef dst = url ? CGImageDestinationCreateWithURL(url, (__bridge CFStringRef)UTTypePNG.identifier, 1, NULL) : NULL;
    int ok = 0;
    if (!ctx || !img || !dst) MLOG("[RED] screenshot %s failed: %s", path, !ctx ? "cannot create the bitmap context" : !img ? "cannot get the image" : "cannot write (directory missing or not writable)");
    else { CGImageDestinationAddImage(dst, img, NULL); ok = CGImageDestinationFinalize(dst); }
    if (dst) CFRelease(dst);
    if (url) CFRelease(url);
    CGImageRelease(img);
    CGContextRelease(ctx);
    CGColorSpaceRelease(cs);
    MLOG("screenshot %zux%zu format %lu → %s %s", w, h, (unsigned long)read.pixelFormat, path, ok ? "ok" : "failed");
}
// DM_NVN_TEXDUMP=frame:path (%d: index*100 + mip level): that frame's colour render targets as PNG, drawn into RGBA8 (float formats clamped to [0,1]).
static long g_td_frame = -2;
static const char *g_td_path;
static NSMutableArray *g_td_list;
static int g_td_done;
// DM_NVN_TEXDUMP=layers=<n>:path: the first frame with at least n draws into single layers of small (<= 64x64) array or cube levels
static int g_td_layers, g_td_lcount;
static long g_td_lframe = -1;
static void td_layer_count(id<MTLTexture> t, NSUInteger lv) {
    if (t && (t.textureType == MTLTextureType2DArray || t.textureType == MTLTextureTypeCube) && MAX(t.width >> lv, 1ul) <= 64) g_td_lcount++;
}
static void td_dump(void);
// DM_NVN_TEXDUMP=size=WxH:path: the first frame with a pass whose first colour attachment level is WxH
static unsigned g_td_w, g_td_h;
void td_note(MTL4RenderPassDescriptor *pd, NSUInteger nc) {
    if (g_td_frame == -2) {
        const char *e = getenv("DM_NVN_TEXDUMP"), *c = e ? strchr(e, ':') : NULL;
        g_td_frame = c ? atol(e) : -1;
        g_td_path = c ? c + 1 : NULL;
        g_td_list = [NSMutableArray array];
        if (c && !strncmp(e, "size=", 5) && sscanf(e + 5, "%ux%u", &g_td_w, &g_td_h) == 2) g_td_frame = LONG_MAX;
        if (c && !strncmp(e, "layers=", 7)) { g_td_layers = atoi(e + 7); g_td_frame = (long)atomic_load(&g_cur_frame); }
    }
    if (g_td_frame < 0 || g_td_done) return;
    long f = (long)atomic_load(&g_cur_frame);
    if (g_td_layers) {
        if (f != g_td_lframe) {
            if (g_td_lframe >= 0 && g_td_lcount >= g_td_layers) {
                MLOG("[texdump] frame %ld: %d draws into small array / cube layers", g_td_lframe, g_td_lcount);
                g_td_frame = g_td_lframe;
                td_dump();
                return;
            }
            g_td_lframe = f; g_td_frame = f; g_td_lcount = 0;
            [g_td_list removeAllObjects];
        }
        if (nc) td_layer_count(pd.colorAttachments[0].texture, pd.colorAttachments[0].level);
    }
    if (g_td_frame == LONG_MAX) {
        id<MTLTexture> t0 = nc ? pd.colorAttachments[0].texture : nil;
        NSUInteger lv = pd.colorAttachments[0].level;
        if (t0 && MAX(t0.width >> lv, 1ul) == g_td_w && MAX(t0.height >> lv, 1ul) == g_td_h) {
            g_td_frame = f;
            MLOG("[texdump] first %ux%u render target at frame %ld: dumping this frame", g_td_w, g_td_h, f);
        }
    }
    if (f > g_td_frame) { td_dump(); return; }
    if (f != g_td_frame) return;
    for (NSUInteger i = 0; i < nc && i < 8; i++) {
        id<MTLTexture> t = pd.colorAttachments[i].texture;
        if (!t) continue;
        uint64_t ser = i < (NSUInteger)R.rt.n && R.rt.color[i] ? R.rt.color[i]->serial : 0;
        NSUInteger lv = pd.colorAttachments[i].level, sl = t.textureType == MTLTextureType2DArray ? pd.colorAttachments[i].slice : 0;
        BOOL seen = NO;
        for (NSArray *e in g_td_list)
            if (e.count < 5 && [e[1] unsignedLongLongValue] == ser && [e[2] unsignedIntegerValue] == lv && [e[3] unsignedIntegerValue] == sl) seen = YES;
        if (!seen) [g_td_list addObject:@[t, @(ser), @(lv), @(sl)]];
    }
}
void td_note_layer(id<MTLTexture> t, uint64_t ser, NSUInteger lv, NSUInteger sl) {
    if (g_td_frame < 0 || g_td_done || g_td_frame == LONG_MAX || (long)atomic_load(&g_cur_frame) != g_td_frame || !t) return;
    if (g_td_layers) td_layer_count(t, lv);
    if (t.textureType != MTLTextureType2DArray) sl = 0;
    for (NSArray *e in g_td_list) if (e.count < 5 && [e[1] unsignedLongLongValue] == ser && [e[2] unsignedIntegerValue] == lv && [e[3] unsignedIntegerValue] == sl) return;
    [g_td_list addObject:@[t, @(ser), @(lv), @(sl)]];
}
// Level 0 of every slice of the texture behind a serial, raw (header: width height Metal format bytes per row [slices]).
void dm_gfx_texraw(uint64_t serial, const char *path) {
    __unsafe_unretained id o = tex_get(serial);
    if ([o isKindOfClass:[NvPkg class]]) o = ((NvPkg *)o)->tex;   // a texture from the game's files
    if (!o || ![o conformsToProtocol:@protocol(MTLTexture)]) { MLOG("[texraw] ser=%llu: no host texture", (unsigned long long)serial); return; }
    id<MTLTexture> t = o;
    mtl_finish_gpu();
    if (t.storageMode == MTLStorageModeMemoryless || t.pixelFormat == MTLPixelFormatInvalid) return;
    NSUInteger w = t.width, h = t.height, row = w * 16, sz = row * h;   // 16 bytes a texel: a multiple of every uncompressed texel size
    int d3 = t.textureType == MTLTextureType3D;
    NSUInteger ns = d3 ? MAX(t.depth, 1u) : (t.textureType == MTLTextureTypeCube || t.textureType == MTLTextureTypeCubeArray ? 6 : 1) * MAX(t.arrayLength, 1u);
    id<MTLBuffer> buf = [g_dev newBufferWithLength:sz * ns options:MTLResourceStorageModeShared];
    id<MTLCommandBuffer> cb = q_cb();
    id<MTLBlitCommandEncoder> b = [cb blitCommandEncoder];
    MTLBlitOption bo = t.pixelFormat == MTLPixelFormatDepth32Float_Stencil8 ? MTLBlitOptionDepthFromDepthStencil : MTLBlitOptionNone;
    for (NSUInteger s = 0; s < ns; s++)
        [b copyFromTexture:t sourceSlice:d3 ? 0 : s sourceLevel:0 sourceOrigin:MTLOriginMake(0, 0, d3 ? s : 0) sourceSize:MTLSizeMake(w, h, 1) toBuffer:buf destinationOffset:sz * s destinationBytesPerRow:row destinationBytesPerImage:sz options:bo];
    [b endEncoding]; [cb commit]; [cb waitUntilCompleted];
    FILE *f = fopen(path, "wb");
    if (f) {
        fprintf(f, "%lu %lu %lu %lu", (unsigned long)w, (unsigned long)h, (unsigned long)t.pixelFormat, (unsigned long)row);
        if (ns > 1) fprintf(f, " %lu", (unsigned long)ns);
        fputc('\n', f);
        fwrite(buf.contents, 1, sz * ns, f);
        fclose(f);
    }
    const uint8_t *p = buf.contents;
    MLOG("[texraw] ser=%llu %lux%lu format %lu type %lu → %s; first bytes %02x %02x %02x %02x %02x %02x %02x %02x", (unsigned long long)serial, (unsigned long)w, (unsigned long)h, (unsigned long)t.pixelFormat, (unsigned long)t.textureType, path, p[0], p[1], p[2], p[3], p[4], p[5], p[6], p[7]);
}
// 2 = 3D
void dm_gfx_texlist(int target) {
    os_unfair_lock_lock(&g_rmu);
    for (int i = 1; i < g_ntreg; i++) {
        const tex_t *t = &g_treg[i].t;
        if (!g_treg[i].ok || t->d.target != target) continue;
        MLOG("[texlist] tid=%d ser=%llu target %d %ux%ux%u format %#x levels %u flags %#x storage %p size %#llx block height/depth log2 %u/%u", i, (unsigned long long)t->serial, t->d.target,
             t->d.width, t->d.height, t->d.depth, t->d.format, t->d.levels, t->d.flags, (void *)t->mem, (unsigned long long)t->L.size, t->L.tileH, t->L.tileD);
    }
    os_unfair_lock_unlock(&g_rmu);
}
// For the crash dump: read without the locks; g_pools and g_treg are only reallocated, so a change may print nonsense but never faults.
void dm_gfx_addr_note(uint64_t a, char *note, size_t n) {
    size_t k = 0; note[0] = 0;
    #define NOTE(...) do { if (k < n) { int w = snprintf(note + k, n - k, __VA_ARGS__); if (w > 0) k += (size_t)w; } } while (0)
    const pool_ent *pl = g_pools; int np = g_npool;
    for (int i = 0; pl && i < np; i++)
        if (a >= pl[i].lo && a < pl[i].hi) { NOTE(" memory pool %#lx..%#lx (+%#llx)", (unsigned long)pl[i].lo, (unsigned long)pl[i].hi, (unsigned long long)(a - pl[i].lo)); break; }
    const treg_t *tr = g_treg;
    int nt = g_ntreg, shown = 0;
    for (int i = 1; tr && i < nt && shown < 2; i++) {
        const tex_t *t = &tr[i].t;
        uint64_t m = (uint64_t)(uintptr_t)t->mem;
        if (tr[i].ok && m && a >= m && a < m + t->L.size) {
            NOTE(" texture ser=%llu %ux%u format %#x storage +%#llx", (unsigned long long)t->serial, t->d.width, t->d.height, t->d.format, (unsigned long long)(a - m));
            shown++;
        }
    }
    uint64_t pg = a >> 12, done = atomic_load(&g_done);
    const gw_set *s = &g_gwx[gw_slot(pg)];
    uint64_t wf = 0; int shared = 0;
    for (int w = 0; w < GW_WAYS; w++) if (s->page[w] == pg && s->fence[w] > wf) wf = s->fence[w];
    if (g_um) { const um_ent *m = &g_um[um_slot(pg)]; if (m->page == pg && m->fence > wf) wf = m->fence; }
    if (s->over_fence > wf) { wf = s->over_fence; shared = 1; }
    if (wf) NOTE(" GPU write recorded on the page%s: fence %llu (completed %llu, last %llu)", shared ? " (shared set)" : "", (unsigned long long)wf, (unsigned long long)done, (unsigned long long)mtl_last_fence());
    for (int i = 0; i < GWW_N; i++) if (g_gww[i].fence && a >= g_gww[i].lo && a < g_gww[i].hi) NOTE(" in a large GPU write %#llx..%#llx: fence %llu", (unsigned long long)g_gww[i].lo, (unsigned long long)g_gww[i].hi, (unsigned long long)g_gww[i].fence);
    id<MTLBuffer> gm = g_gmem_buf;
    if (gm) {
        const uint64_t *t = (const uint64_t *)gm.contents;
        int hit = 0;
        for (int k = 1; k < DMSH_GMEM_MAP_ENTRIES && t[(size_t)k * (DMSH_GMEM_MAP_ENTRY / 8)] != ~0ull; k++) {
            const uint64_t *e = t + (size_t)k * (DMSH_GMEM_MAP_ENTRY / 8);
            if (a >= e[0] && a < e[1]) { hit = k; break; }
        }
        if (hit) NOTE(" raw memory table entry %d", hit);
        else NOTE(" in no raw memory table entry (a raw load reads 0, a store is dropped)%s", addr_meets((uintptr_t)a, (uintptr_t)a + 1) ? "" : "; no pool address given in it");
    }
    { char vn[200]; void nvn_vpool_note(uint64_t, char *, size_t); nvn_vpool_note(a, vn, sizeof vn); NOTE("%s", vn); }
    #undef NOTE
}
void dm_gfx_texdump_next(const char *path) {
    if (g_td_frame == -2) td_note(nil, 0);   // read DM_NVN_TEXDUMP first, so it does not override the request
    g_td_path = strdup(path);
    g_td_list = [NSMutableArray array];
    g_td_done = 0;
    g_td_frame = (long)atomic_load(&g_cur_frame) + 1;
}
static void td_dump(void) {
    g_td_done = 1;
    rp_end(); if (g_blit) { enc_b_end(g_blit); g_blit = nil; }
    mtl_finish_gpu();
    static id<MTLRenderPipelineState> ps;
    static id<MTLSamplerState> sp;
    if (!ps) {
        static const char *src_msl =
            "#include <metal_stdlib>\nusing namespace metal;\n"
            "struct V { float4 p [[position]]; float2 uv; };\n"
            "vertex V vs(uint id [[vertex_id]]) { float2 uv = float2((id << 1) & 2, id & 2); V o; o.p = float4(uv * float2(2, -2) + float2(-1, 1), 0, 1); o.uv = uv; return o; }\n"
            "fragment float4 fs(V in [[stage_in]], texture2d<float> t [[texture(0)]], sampler s [[sampler(0)]]) { float4 c = t.sample(s, in.uv); return float4(c.rgb, 1); }\n";
        NSError *e = nil; id<MTLLibrary> lib = dev_lib(@(src_msl), &e);
        MTLRenderPipelineDescriptor *d = [MTLRenderPipelineDescriptor new];
        d.vertexFunction = [lib newFunctionWithName:@"vs"]; d.fragmentFunction = [lib newFunctionWithName:@"fs"];
        d.colorAttachments[0].pixelFormat = MTLPixelFormatRGBA8Unorm;
        ps = dev_rps(d, &e);
        MTLSamplerDescriptor *sd = [MTLSamplerDescriptor new];
        sp = [g_dev newSamplerStateWithDescriptor:sd];
        if (!ps) { MLOG("[RED] TEXDUMP pipeline failed %s", e.localizedDescription.UTF8String); return; }
    }
    MLOG("[texdump] frame %ld: %lu color targets", g_td_frame, (unsigned long)g_td_list.count);
    // DM_NVN_TEXRAW=serial,...: %d in the path is the serial, suffix .raw; header: width height depth format bytes per row
    for (const char *q = getenv("DM_NVN_TEXRAW"); q && *q; q = strchr(q, ',') ? strchr(q, ',') + 1 : q + strlen(q)) {
        if (!strncmp(q, "info", 4)) {
            static char buf[256];
            size_t o = 0;
            for (int i = 0; i < g_texinfo_n; i++) o += snprintf(buf + o, sizeof buf - o, "%s%llu", i ? "," : "", (unsigned long long)g_texinfo_ser[i]);
            if (!o) continue;
            static char env[300];
            snprintf(env, sizeof env, "%s", buf);
            setenv("DM_NVN_TEXRAW", env, 1);
            q = getenv("DM_NVN_TEXRAW");
            MLOG("[texraw] info → %s", q);
        }
        uint64_t ser = (uint64_t)atoll(q);
        id o = tex_get(ser);
        id<MTLTexture> t = [o isKindOfClass:[NvPkg class]] ? ((NvPkg *)o)->tex : o;
        if (!t) { MLOG("[texraw] ser=%llu not in the serial table", ser); continue; }
        NSUInteger w = t.width, h = t.height, dz = t.depth;
        size_t bpp = mtl_pf_bytes(t.pixelFormat); if (!bpp) bpp = 4;   // 0 for depth formats: their 32-bit depth plane
        size_t row = w * bpp, img = row * h;
        id<MTLBuffer> buf = [g_dev newBufferWithLength:img * dz options:MTLResourceStorageModeShared];
        id<MTLCommandBuffer> cb = q_cb();
        id<MTLBlitCommandEncoder> b = [cb blitCommandEncoder];
        MTLBlitOption bo = t.pixelFormat == MTLPixelFormatDepth32Float_Stencil8 ? MTLBlitOptionDepthFromDepthStencil : MTLBlitOptionNone;   // depth-stencil: the 32-bit float depth plane only
        [b copyFromTexture:t sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0, 0, 0) sourceSize:MTLSizeMake(w, h, dz) toBuffer:buf destinationOffset:0 destinationBytesPerRow:row destinationBytesPerImage:img options:bo];
        [b endEncoding]; [cb commit]; [cb waitUntilCompleted];
        char path[1024];
        snprintf(path, sizeof path, g_td_path, (int)ser);
        strlcat(path, ".raw", sizeof path);
        FILE *f = fopen(path, "wb");
        if (f) {
            fprintf(f, "%lu %lu %lu %lu %zu\n", (unsigned long)w, (unsigned long)h, (unsigned long)dz, (unsigned long)t.pixelFormat, row);
            fwrite(buf.contents, 1, img * dz, f);
            fclose(f);
        }
        MLOG("[texraw] ser=%llu %lux%lux%lu format %lu → %s", ser, (unsigned long)w, (unsigned long)h, (unsigned long)dz, (unsigned long)t.pixelFormat, path);
    }
    for (NSArray *e in g_td_list) {
        id<MTLTexture> t = e[0];
        uint64_t ser = [e[1] unsignedLongLongValue];
        NSUInteger lv = [e[2] unsignedIntegerValue], sl = [e[3] unsignedIntegerValue];
        // file index ser*100 + layer*10 + level; layer 0 named like 2D
        if (t.textureType != MTLTextureType2D && t.textureType != MTLTextureType2DArray) { MLOG("[texdump] ser=%llu type %lu skipped", ser, (unsigned long)t.textureType); continue; }
        if (getenv("DM_NVN_SNAPRAW")) {   // an HDR target loses range in an 8-bit image
            NSUInteger rw = MAX(t.width >> lv, 1u), rh = MAX(t.height >> lv, 1u);
            size_t bpp = t.pixelFormat == MTLPixelFormatRGBA16Float ? 8 : t.pixelFormat == MTLPixelFormatRGBA32Float ? 16 : t.pixelFormat == MTLPixelFormatR16Float || t.pixelFormat == MTLPixelFormatR16Unorm ? 2 : 4;
            id<MTLBuffer> rb = [g_dev newBufferWithLength:rw * rh * bpp options:MTLResourceStorageModeShared];
            id<MTLCommandBuffer> rc = q_cb();
            id<MTLBlitCommandEncoder> bb = [rc blitCommandEncoder];
            [bb copyFromTexture:t sourceSlice:0 sourceLevel:lv sourceOrigin:MTLOriginMake(0, 0, 0) sourceSize:MTLSizeMake(rw, rh, 1) toBuffer:rb destinationOffset:0 destinationBytesPerRow:rw * bpp destinationBytesPerImage:rw * rh * bpp];
            [bb endEncoding]; [rc commit]; [rc waitUntilCompleted];
            char rp_[1024]; snprintf(rp_, sizeof rp_, g_td_path, (int)(ser * 100 + lv));
            if (e.count > 4) { char tail[64]; snprintf(tail, sizeof tail, "_s%03d", [e[4] intValue]); strlcat(rp_, tail, sizeof rp_); }
            strlcat(rp_, ".raw", sizeof rp_);
            FILE *f = fopen(rp_, "wb");
            if (f) {
                fprintf(f, "%lu %lu %lu %zu\n", (unsigned long)rw, (unsigned long)rh, (unsigned long)t.pixelFormat, rw * bpp);
                fwrite(rb.contents, 1, rw * rh * bpp, f);
                fclose(f);
            }
        }
        id<MTLTexture> v = [t newTextureViewWithPixelFormat:t.pixelFormat textureType:MTLTextureType2D levels:NSMakeRange(lv, 1) slices:NSMakeRange(sl, 1)];
        NSUInteger w = MAX(t.width >> lv, 1u), h = MAX(t.height >> lv, 1u);
        MTLTextureDescriptor *od = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatRGBA8Unorm width:w height:h mipmapped:NO];
        od.usage = MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead; od.storageMode = MTLStorageModePrivate;
        id<MTLTexture> o = [g_dev newTextureWithDescriptor:od];
        id<MTLCommandBuffer> cb = q_cb();
        MTLRenderPassDescriptor *rp = [MTLRenderPassDescriptor renderPassDescriptor];
        rp.colorAttachments[0].texture = o; rp.colorAttachments[0].loadAction = MTLLoadActionDontCare; rp.colorAttachments[0].storeAction = MTLStoreActionStore;
        id<MTLRenderCommandEncoder> en = [cb renderCommandEncoderWithDescriptor:rp];
        [en setRenderPipelineState:ps];
        [en setFragmentTexture:v atIndex:0];
        [en setFragmentSamplerState:sp atIndex:0];
        [en drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
        [en endEncoding];
        [cb commit];
        [cb waitUntilCompleted];
        char path[1024];
        snprintf(path, sizeof path, g_td_path, (int)(ser * 100 + sl * 10 + lv));
        if (e.count > 4) {
            snprintf(path, sizeof path, g_td_path, 0);
            char *dot = strrchr(path, '.');
            char ext[16] = "";
            if (dot) { strlcpy(ext, dot, sizeof ext); *dot = 0; }
            char tail[64];
            snprintf(tail, sizeof tail, "_s%03d_%llu_%lu%s", [e[4] intValue], (unsigned long long)ser, (unsigned long)lv, ext);
            strlcat(path, tail, sizeof path);
        }
        MLOG("[texdump] ser=%llu lv=%lu layer %lu format %lu %lux%lu", ser, (unsigned long)lv, (unsigned long)sl, (unsigned long)t.pixelFormat, (unsigned long)w, (unsigned long)h);
        shot(o, path, 0, NULL);
    }
    [g_td_list removeAllObjects];
}
// DM_NVN_TEXSNAP=in-frame index,...: those passes' colour attachments copied as each ends (a target is often reused within a frame), saved with the end-of-frame dump
static int g_ts_idx[64], g_ts_n = -1, g_ts_on;
static uint64_t g_ts_first, g_ts_curf = ~0ull;
static __strong id<MTLTexture> g_ts_att[8];
static uint64_t g_ts_ser[8];
static NSUInteger g_ts_lv[8];
static int g_ts_na;
void ts_note(MTL4RenderPassDescriptor *pd, NSUInteger nc) {
    if (g_ts_n < 0) {
        g_ts_n = 0;
        const char *e = getenv("DM_NVN_TEXSNAP");
        for (const char *q = e; q && *q && g_ts_n < 64; q = strchr(q, ',') ? strchr(q, ',') + 1 : q + strlen(q)) g_ts_idx[g_ts_n++] = atoi(q);
    }
    g_ts_on = 0;
    if (!g_ts_n || g_td_frame < 0 || g_td_done) return;
    uint64_t f = atomic_load(&g_cur_frame);
    if (f != g_ts_curf) { g_ts_curf = f; g_ts_first = g_stat_pass; }
    if ((long)f != g_td_frame) return;
    int idx = (int)(g_stat_pass - g_ts_first);
    for (int i = 0; i < g_ts_n; i++) if (g_ts_idx[i] == idx) g_ts_on = idx + 1;
    g_ts_na = 0;
    if (!g_ts_on) return;
    for (NSUInteger i = 0; i < nc && i < 8; i++) {
        id<MTLTexture> t = pd.colorAttachments[i].texture;
        if (!t) continue;
        g_ts_att[g_ts_na] = t; g_ts_ser[g_ts_na] = R.rt.color[i] ? R.rt.color[i]->serial : 0; g_ts_lv[g_ts_na] = pd.colorAttachments[i].level;
        g_ts_na++;
    }
}
void ts_after(void) {
    if (!g_ts_on) return;
    // The copy goes into the replay stream: a classic-queue command buffer committed here would run before the Metal 4 one that holds the pass.
    for (int i = 0; i < g_ts_na; i++) {
        id<MTLTexture> t = g_ts_att[i];
        if (t.textureType != MTLTextureType2D && t.textureType != MTLTextureType2DArray) continue;
        MTLTextureDescriptor *d = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:t.pixelFormat width:t.width height:t.height mipmapped:t.mipmapLevelCount > 1];
        d.usage = MTLTextureUsageShaderRead; d.storageMode = MTLStorageModePrivate; d.mipmapLevelCount = t.mipmapLevelCount;
        id<MTLTexture> c = [g_dev newTextureWithDescriptor:d];
        res_add(c);
        NSUInteger lv = g_ts_lv[i], w = MAX((NSUInteger)1, t.width >> lv), h = MAX((NSUInteger)1, t.height >> lv);
        enc_b_copy_texture(blit_tex(t, c), t, 0, lv, MTLOriginMake(0, 0, 0), MTLSizeMake(w, h, 1), c, 0, lv, MTLOriginMake(0, 0, 0));
        [g_td_list addObject:@[c, @(g_ts_ser[i]), @(g_ts_lv[i]), @0, @(g_ts_on - 1)]];   // saved as <path with %d = 0>_s<index>_<serial>_<level>.png
    }
    g_ts_on = 0;
}
// presentedTime in seconds; -1 = dropped by the system
#define PRING NVN_PRESENT_HISTORY_CAP
static nvn_present_history g_present_history = NVN_PRESENT_HISTORY_INIT;
// 0 not ready or overwritten, -1 dropped
double mtl_presented_time(uint64_t n) { return nvn_present_history_get(&g_present_history, n); }
void mtl_frame_pacing_times(uint64_t n, uint64_t since, double *a, double *b) { nvn_present_history_pacing(&g_present_history, n, since, a, b); }
// By ticket: when the game queued the present (CACurrentMediaTime) and the newest ticket reported shown or dropped (the presented handler, a system thread).
static double g_pres_tin[PRING];
static _Atomic uint64_t g_pres_seen, g_sdw_n, g_sdw_ns, g_sdw_to;
static int g_sdw_depth = -1;
static uint64_t g_pres_frm[PRING];
static _Atomic uint64_t g_rec_frame, g_seen_frame;   // written on the game's thread / the presented handler
void mtl_present_recorded(uint64_t frame) {
    uint64_t w = atomic_load(&g_rec_frame);
    while (frame > w && !atomic_compare_exchange_weak(&g_rec_frame, &w, frame)) {}
}
static void pres_sort(double *v, int n) {
    for (int i = 1; i < n; i++) {
        double x = v[i];
        int j = i - 1;
        while (j >= 0 && v[j] > x) { v[j + 1] = v[j]; j--; }
        v[j + 1] = x;
    }
}
static void pres_seen(uint64_t pn, double tt) {
    uint64_t was = atomic_load(&g_pres_seen);
    while (pn > was && !atomic_compare_exchange_weak(&g_pres_seen, &was, pn)) {}
    {
        uint64_t fr = g_pres_frm[pn % PRING], w = atomic_load(&g_seen_frame);
        while (fr > w && !atomic_compare_exchange_weak(&g_seen_frame, &w, fr)) {}
    }
    pthread_mutex_lock(&g_pq_mu); pthread_cond_broadcast(&g_pq_cv); pthread_mutex_unlock(&g_pq_mu);
    double lagms = tt > 0 ? (CACurrentMediaTime() - tt) * 1e3 : -1;
    double tin = g_pres_tin[pn % PRING];
    if (!(tt > 0) || !(tin > 0) || tt < tin) return;
    static pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
    static double lat[300], lag[300];
    static int n;
    static uint64_t n0, ns0, to0;
    pthread_mutex_lock(&mu);
    lag[n] = lagms; lat[n++] = (tt - tin) * 1e3;
    if (n == 300) {
        pres_sort(lat, n);
        pres_sort(lag, n);
        uint64_t wn = atomic_load(&g_sdw_n), wns = atomic_load(&g_sdw_ns), wto = atomic_load(&g_sdw_to);
        MLOG("present: game enqueue to screen p50 %.1f ms, p95 %.1f, max %.1f over 300 frames shown (ticket %llu); waits for the screen at acquire (DM_PRESENT_DEPTH %d): %llu, %.2f ms a frame, %llu timed out; presented handlers run %.1f ms (p50) / %.1f (p95) after the frame reached the screen",
             lat[149], lat[284], lat[299], (unsigned long long)pn, g_sdw_depth, (unsigned long long)(wn - n0), (wns - ns0) / 1e6 / 300, (unsigned long long)(wto - to0), lag[149], lag[284]);
        n0 = wn; ns0 = wns; to0 = wto; n = 0;
    }
    pthread_mutex_unlock(&mu);
}
// Written on the display-link callback thread, read 8 presents later; target in seconds (CACurrentMediaTime base).
int mtl_link_tick(uint64_t n, double *target, double *lead_ms, int *ticks, double *gap_ms) {
    nvn_link_time e;
    if (!nvn_link_history_get(&g_present_history, n, &e)) return 0;
    *target = e.target; *lead_ms = e.lead_ms; *ticks = e.ticks; *gap_ms = e.gap_ms;
    return 1;
}
int mtl_present_queue_ms(uint64_t n, double *ms) { return nvn_queue_history_get(&g_present_history, n, ms); }
static _Atomic uint64_t g_drawable_ns;
uint64_t mtl_drawable_ns_take(void) { return atomic_exchange(&g_drawable_ns, 0); }
// CoreGraphics' display modes: thread-safe, read on the game thread
int mtl_display_hz(void) {
    if (!front_metal_layer()) return 0;
    CGDisplayModeRef m = CGDisplayCopyDisplayMode(CGMainDisplayID());
    double hz = m ? CGDisplayModeGetRefreshRate(m) : 0;
    if (m) CGDisplayModeRelease(m);
    return (int)(hz + 0.5);
}
static _Atomic uint64_t g_present_stall_ns;   // unit tests only
void mtl_present_test_stall(uint64_t ns) { g_present_stall_ns = ns; }
// unit tests only: a drawable the display has not released yet; set between presents only
static id<MTLSharedEvent> g_present_hold;
static _Atomic uint64_t g_present_hold_v;
void mtl_present_test_hold(id<MTLSharedEvent> ev, uint64_t v) {
    if (!ev) { atomic_store(&g_present_hold_v, 0); g_present_hold = nil; return; }
    g_present_hold = ev; atomic_store(&g_present_hold_v, v);
}
// ---------- HDR output (DM_HDR=2, Game's HDR): docs/reference/rendering.md#hdr-output ----------
// The route by the window's format, the drawable's, and vi's answer when the game queued the frame: a 10-bit window queued after an HDR answer holds PQ BT.2100.
enum { ROUTE_COPY, ROUTE_SRGB_LINEAR, ROUTE_PQ_LINEAR, ROUTE_PQ_SDR, ROUTE_N };
static const char *const k_route_fn[ROUTE_N] = {"fs", "fs_srgb_linear", "fs_pq_linear", "fs_pq_to_sdr"};
enum { HDR_LAYER_SDR, HDR_LAYER_HDR };   // front_layer_hdr's modes
// DM_HDR as launched until a front end's menu or DM_CTL sets it (no setenv while other threads read it); -1 until read
static _Atomic int g_hdr_req = -1;
static int hdr_mode_parse(const char *e) {
    if (!e || !*e || !strcmp(e, "0")) return 0;
    if (!strcmp(e, "2")) return 2;
    MLOG("[RED] DM_HDR=%s: 0 (Off) or 2 (Game's HDR); upstream's 1 (BT.2446, an inverse tone map of the SDR picture) is not in this host: Off", e);
    return 0;
}
static int hdr_mode(void) {
    int m = atomic_load_explicit(&g_hdr_req, memory_order_relaxed);
    if (m >= 0) return m;
    int was = -1;
    atomic_compare_exchange_strong(&g_hdr_req, &was, hdr_mode_parse(getenv("DM_HDR")));
    return atomic_load(&g_hdr_req);
}
int mtl_hdr_requested(void) { return hdr_mode(); }
void mtl_hdr_set_requested(int mode) { atomic_store(&g_hdr_req, mode == 2 ? 2 : 0); }
__attribute__((weak)) int dm_game_imports(const char *prefix) { (void)prefix; return 0; }   // loader.c; graphics tests have no modules
static _Atomic int g_hdr_game_native = -1;   // the modules are loaded before the first present and the front end's menu
int mtl_hdr_game_native(void) {
    int v = atomic_load(&g_hdr_game_native);
    if (v >= 0) return v;
    int was = -1;
    atomic_compare_exchange_strong(&g_hdr_game_native, &was, dm_game_imports("_ZN2nn2vi21QueryDisplayHdrStatus") != 0);
    return atomic_load(&g_hdr_game_native);
}
// vi's last answer, read on the game's thread when it queues a present (nvn_queue_present) and carried with the frame (pq_item.vi_hdr) to present_now, which sets
// t_present_vi: a frame still queued when the answer changes keeps the decode it was rendered for. Another thread takes the last answer.
static _Atomic int g_hdr_vi_on;
static __thread int t_present_vi = -1;
int mtl_hdr_vi_answer(void) { return atomic_load_explicit(&g_hdr_vi_on, memory_order_relaxed); }
static int present_vi_hdr(void) { return t_present_vi >= 0 ? t_present_vi : atomic_load_explicit(&g_hdr_vi_on, memory_order_relaxed); }
static int present_src_pq(MTLPixelFormat pf) { return (pf == MTLPixelFormatRGB10A2Unorm || pf == MTLPixelFormatBGR10A2Unorm) && present_vi_hdr(); }
static int present_route(MTLPixelFormat src, MTLPixelFormat dst) {
    int pq = present_src_pq(src);
    static atomic_int f16_told;
    if (src == MTLPixelFormatRGBA16Float && hdr_mode() && !atomic_exchange(&f16_told, 1)) MLOG("[RED] present: an RGBA16Float window (scRGB) is shown as 8-bit values in HDR");
    if (dst == MTLPixelFormatRGBA16Float) return pq ? ROUTE_PQ_LINEAR : ROUTE_SRGB_LINEAR;
    return pq ? ROUTE_PQ_SDR : ROUTE_COPY;
}
// The screen's EDR headroom (mtl_present_edr, pushed by the front end): potential, the most it can show (above 1 on an EDR screen), and live, what it shows now (on the Mac
// above 1 only while a layer wants extended range content). Under g_hdr_mu.
static pthread_mutex_t g_hdr_mu = PTHREAD_MUTEX_INITIALIZER;
static float g_edr_pot, g_edr_live;
static int g_edr_pushed;
static int g_hdr_cap = -1, g_hdr_cap_raw;   // whether the screen has EDR headroom, debounced: a change counts once it has held for a second
static uint64_t g_hdr_cap_since;
static double g_hdr_s;   // the live headroom smoothed (hdr_headroom_locked), and when
static uint64_t g_hdr_s_at;
void mtl_present_edr(float potential, float live) {
    pthread_mutex_lock(&g_hdr_mu);
    int changed = !g_edr_pushed || (potential > 1.0f) != (g_edr_pot > 1.0f);
    g_edr_pot = potential; g_edr_live = live; g_edr_pushed = 1;
    pthread_mutex_unlock(&g_hdr_mu);
    if (changed && hdr_mode()) MLOG("HDR: the screen's EDR headroom is %.2f at most, %.2f now", potential, live);
}
static int hdr_capable_locked(uint64_t now) {
    if (!g_edr_pushed) return 0;   // no window (headless, or before it opens): SDR
    int raw = g_edr_pot > 1.0f;
    if (g_hdr_cap < 0) { g_hdr_cap = g_hdr_cap_raw = raw; g_hdr_cap_since = now; return raw; }
    if (raw != g_hdr_cap_raw) { g_hdr_cap_raw = raw; g_hdr_cap_since = now; }
    if (raw != g_hdr_cap && now - g_hdr_cap_since >= 1000000000ull) {
        g_hdr_cap = raw;
        MLOG("HDR: the screen %s EDR headroom (%.2f at most)", raw ? "has" : "has no", g_edr_pot);
    }
    return g_hdr_cap;
}
// The live headroom as vi reports it: a fall at once (the screen clips above it), a rise over about half a second (exponential, 0.125 s), in steps of 5 % rounded down so
// the game's peak does not follow every small change; 1 at least
static double hdr_headroom_locked(uint64_t now) {
    double live = g_edr_live > 1.0f ? g_edr_live : 1.0;
    if (!g_hdr_s_at || live <= g_hdr_s) g_hdr_s = live;
    else {
        g_hdr_s += (live - g_hdr_s) * (1 - exp(-(double)(now - g_hdr_s_at) / 1e9 / 0.125));
        if (live - g_hdr_s < live * 0.005) g_hdr_s = live;
    }
    g_hdr_s_at = now;
    double q = pow(1.05, floor(log(g_hdr_s) / log(1.05) + 1e-9));
    static uint64_t logged_at;
    static double logged = -1;
    if (q != logged && now - logged_at >= 1000000000ull && hdr_mode()) { MLOG("HDR: headroom taken as %.2f (the screen's now %.2f)", q, live); logged = q; logged_at = now; }
    return q;
}
static int hdr_capable(void) { pthread_mutex_lock(&g_hdr_mu); int c = hdr_capable_locked(now_ns()); pthread_mutex_unlock(&g_hdr_mu); return c; }
// HDR output with DM_HDR=2 on a screen with EDR headroom, the peak being the live headroom x the paper white (at most PQ's 10000 nits), so the game's own tone map
// targets the range the screen shows now; SDR otherwise
int mtl_hdr_vi(uint16_t *peak) {
    *peak = 0;
    int edr = 0;
    double nits = 0;
    if (hdr_mode() == 2) {
        pthread_mutex_lock(&g_hdr_mu);
        uint64_t now = now_ns();
        edr = hdr_capable_locked(now);
        if (edr) nits = hdr_headroom_locked(now) * MTL_HDR_PAPER_WHITE;
        pthread_mutex_unlock(&g_hdr_mu);
    }
    atomic_store_explicit(&g_hdr_vi_on, edr, memory_order_relaxed);
    if (edr) *peak = (uint16_t)fmin(fmax(round(nits), 1), 10000);
    return edr;
}
// The present pass's constants (present.metal Crop): the crop rectangle of tex and its edges clamped to texel centres (r: x, y, w, h), flipped for the lower-left origin;
// the paper white the PQ routes divide by
static void present_uniforms(float u[PRESENT_UNIFORMS], id<MTLTexture> tex, const NSUInteger r[4], int flipped) {
    NSUInteger tw = tex.width, th = tex.height, cx = r[0], cy = r[1], cw = r[2], ch = r[3];
    memset(u, 0, sizeof(float) * PRESENT_UNIFORMS);
    u[0] = (float)cx / tw; u[1] = (float)cy / th; u[2] = (float)cw / tw; u[3] = (float)ch / th;
    u[4] = (cx + 0.5f) / tw; u[5] = (cy + 0.5f) / th; u[6] = (cx + cw - 0.5f) / tw; u[7] = (cy + ch - 0.5f) / th;
    if (flipped) { u[1] += u[3]; u[3] = -u[3]; }   // the window image is stored bottom-up
    u[8] = MTL_HDR_PAPER_WHITE;
}
static int hdr_layer_want(void) { return hdr_mode() == 2 && hdr_capable() ? HDR_LAYER_HDR : HDR_LAYER_SDR; }
void front_layer_hdr(int mode);
void front_edr_poll(void);
__attribute__((weak)) void front_layer_hdr(int mode) { (void)mode; }   // front_mac.m; graphics tests have no front end
__attribute__((weak)) void front_edr_poll(void) {}
// At each present (the present thread): with Game's HDR the screen's headroom is asked for every 32 presents, and a new layer is asked for once it is wanted at two
// presents in a row; Off asks for the SDR layer again. One HDR layer for both HDR routes, so a game that changes its window's format does not change the layer.
static void hdr_layer_update(MTLPixelFormat src) {
    static int asked = HDR_LAYER_SDR, last = HDR_LAYER_SDR, sdr_told, native_told, route_was = -1;
    static unsigned polls;
    static uint32_t native_8bit;
    int on = hdr_mode() == 2;
    if (on && polls++ % 32 == 0) front_edr_poll();
    if (on && !native_told) {
        native_told = 1;
        int v = mtl_hdr_game_native();
        MLOG("HDR: Game's HDR; the game %s nn::vi::QueryDisplayHdrStatus%s", v ? "imports" : "does not import", v ? "" : ": it never asks, and its SDR picture is shown as it is");
    }
    native_8bit = on && present_vi_hdr() && present_fmt_8bit(src) ? native_8bit + 1 : 0;
    if (native_8bit == 600 && !sdr_told) { sdr_told = 1; MLOG("HDR: the game still presents an 8-bit window 600 presents after vi reported HDR: shown as SDR"); }
    int want = on ? hdr_layer_want() : HDR_LAYER_SDR, again = want == last;
    last = want;
    int route = want == HDR_LAYER_HDR ? present_route(src, MTLPixelFormatRGBA16Float) : -1;
    if (route != route_was && route >= 0) MLOG("HDR: the window (format %lu) takes %s", (unsigned long)src, route == ROUTE_PQ_LINEAR ? "the PQ route (PQ decoded, BT.2020 to BT.709)" : "the SDR route (sRGB decoded)");
    route_was = route;
    if (want == asked || !again) return;
    MLOG("HDR: the layer %s (window format %lu)", want == HDR_LAYER_HDR ? "RGBA16Float, extended range, extended linear sRGB" : "BGRA8, SDR", (unsigned long)src);
    asked = want;
    front_layer_hdr(want);
}
// By drawable format and route, made once each and kept: the present thread, the display link's, screenshots and whole-window captures all draw through them
static pthread_mutex_t g_present_pso_mu = PTHREAD_MUTEX_INITIALIZER;
static NSMutableDictionary<NSNumber *, id<MTLRenderPipelineState>> *g_present_pso;
static uint64_t g_present_pso_made;   // t_present_crop
static id<MTLRenderPipelineState> present_pipeline(MTLPixelFormat format, int route) {
    NSNumber *key = @((uint64_t)format << 8 | (uint64_t)route);
    pthread_mutex_lock(&g_present_pso_mu);
    id<MTLRenderPipelineState> ps = g_present_pso[key];
    if (!ps) {
        NSError *e = nil;
        id<MTLLibrary> lib = host_lib("present", &e);
        if (!lib) MDIE("present shader compile failed %s", e.localizedDescription.UTF8String);
        MTLRenderPipelineDescriptor *pd = [MTLRenderPipelineDescriptor new];
        pd.vertexFunction = [lib newFunctionWithName:@"vs"]; pd.fragmentFunction = [lib newFunctionWithName:@(k_route_fn[route])];
        pd.colorAttachments[0].pixelFormat = format;
        ps = dev_rps(pd, &e);
        if (!ps) MDIE("present pipeline %s for format %lu failed %s", k_route_fn[route], (unsigned long)format, e.localizedDescription.UTF8String);
        if (!g_present_pso) g_present_pso = [NSMutableDictionary dictionary];
        g_present_pso[key] = ps;
        g_present_pso_made++;
        if (!g_blit_samp) {
            MTLSamplerDescriptor *sd = [MTLSamplerDescriptor new]; sd.minFilter = sd.magFilter = MTLSamplerMinMagFilterLinear; sd.supportArgumentBuffers = YES;
            g_blit_samp = [g_dev newSamplerStateWithDescriptor:sd];
        }
    }
    pthread_mutex_unlock(&g_present_pso_mu);
    return ps;
}
// The present samples only NVN's valid source rectangle, clamped to texel centres so bilinear filtering reads nothing outside. It samples the raw swapchain bytes as the
// Switch's scan-out does: an sRGB source gets a non-sRGB view, else the picture comes out dark. A replaced view is released after the submissions that used it complete.
static id<MTLTexture> present_raw_src(id<MTLTexture> src) {
    MTLPixelFormat pf = src.pixelFormat == MTLPixelFormatRGBA8Unorm_sRGB ? MTLPixelFormatRGBA8Unorm : src.pixelFormat == MTLPixelFormatBGRA8Unorm_sRGB ? MTLPixelFormatBGRA8Unorm : MTLPixelFormatInvalid;
    if (pf == MTLPixelFormatInvalid) return src;
    static __strong id<MTLTexture> views[4];
    static int next;
    static pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
    pthread_mutex_lock(&mu);
    id<MTLTexture> v = nil;
    for (int i = 0; i < 4 && !v; i++) if (views[i] && views[i].parentTexture == src) v = views[i];
    if (!v && (v = [src newTextureViewWithPixelFormat:pf])) {
        if (views[next]) defer_obj_unref(views[next]);
        views[next] = v;
        next = (next + 1) & 3;
    }
    pthread_mutex_unlock(&mu);
    if (!v) {
        RED_ONCE(69, "present: cannot create a non-sRGB view of the sRGB swapchain texture (format %lu); presenting the decoded values", (unsigned long)src.pixelFormat);
        return src;
    }
    return v;
}
// Aspect ratio kept and centred with black bars; ratios within 1 % take the whole canvas (a game width rounded to a multiple of 8).
static MTLViewport present_viewport(double pw, double ph, double dw, double dh) {
    double s = fmin(dw / pw, dh / ph), w = round(pw * s), h = round(ph * s);   // centred on the rounded size: pw * s can land a hair over the canvas, and floor of half the negative rest gave x = -1
    MTLViewport vp = {floor((dw - w) / 2), floor((dh - h) / 2), w, h, 0, 1};
    if (fabs((dw / dh) / (pw / ph) - 1) < 0.01) vp = (MTLViewport){0, 0, dw, dh, 0, 1};
    return vp;
}
// The Switch's compositor stretches a buffer's crop to the layer, 16:9: a crop only picks texels. Only square-canvas graphics tests write this.
static double g_present_shape[2] = {1920, 1080};
static MTLViewport present_fit(double dw, double dh) { return present_viewport(g_present_shape[0], g_present_shape[1], dw, dh); }
// crop: x, y, width, height (zero = the whole texture); 0 when it lies outside the texture
static int present_crop_rect(id<MTLTexture> src, const int crop[4], NSUInteger r[4]) {
    r[0] = 0; r[1] = 0; r[2] = src.width; r[3] = src.height;
    if (!crop || !(crop[2] || crop[3])) return 1;
    if (crop[0] < 0 || crop[1] < 0 || crop[2] <= 0 || crop[3] <= 0 ||
        (uint64_t)crop[0] + crop[2] > src.width || (uint64_t)crop[1] + crop[3] > src.height) {
        MLOG("[RED] present crop out of bounds: %d,%d %dx%d / source texture %lux%lu", crop[0], crop[1], crop[2], crop[3], (unsigned long)src.width, (unsigned long)src.height);
        return 0;
    }
    r[0] = crop[0]; r[1] = crop[1]; r[2] = crop[2]; r[3] = crop[3];
    return 1;
}
static int present_encode(id<MTLCommandBuffer> cb, id<MTLTexture> src, id<MTLTexture> dst, const int crop[4]) {
    NSUInteger r[4];
    if (!present_crop_rect(src, crop, r)) return 0;
    NSUInteger cx = r[0], cy = r[1], cw = r[2], ch = r[3];
    static uint64_t last_crop[8];
    uint64_t meta[8] = {src.width, src.height, cx, cy, cw, ch, dst.width, dst.height};
    if (memcmp(meta, last_crop, sizeof meta)) {
        memcpy(last_crop, meta, sizeof meta);
        MLOG("present crop: source texture %lux%lu, valid %lu,%lu %lux%lu → target %lux%lu", (unsigned long)src.width, (unsigned long)src.height,
             (unsigned long)cx, (unsigned long)cy, (unsigned long)cw, (unsigned long)ch, (unsigned long)dst.width, (unsigned long)dst.height);
    }
    int route = present_route(src.pixelFormat, dst.pixelFormat);
    id<MTLRenderPipelineState> ps = present_pipeline(dst.pixelFormat, route);
    MTLRenderPassDescriptor *rp = [MTLRenderPassDescriptor renderPassDescriptor];
    double dw = dst.width, dh = dst.height;
    MTLViewport vp = present_fit(dw, dh);
    int full = vp.originX == 0 && vp.originY == 0 && vp.width == dw && vp.height == dh;
    static double last_vp[4];
    if (memcmp(last_vp, &vp, sizeof last_vp)) {
        memcpy(last_vp, &vp, sizeof last_vp);
        MLOG("present viewport %.0f,%.0f %.0fx%.0f / canvas %.0fx%.0f (game image %lux%lu)", vp.originX, vp.originY, vp.width, vp.height, dw, dh, (unsigned long)src.width, (unsigned long)src.height);
    }
    rp.colorAttachments[0].texture = dst; rp.colorAttachments[0].loadAction = full ? MTLLoadActionDontCare : MTLLoadActionClear;
    rp.colorAttachments[0].clearColor = MTLClearColorMake(0, 0, 0, 1);
    rp.colorAttachments[0].storeAction = MTLStoreActionStore;
    id<MTLRenderCommandEncoder> en = [cb renderCommandEncoderWithDescriptor:rp];
    [en setViewport:vp];
    [en setRenderPipelineState:ps];
    [en setFragmentTexture:present_raw_src(src) atIndex:0];
    [en setFragmentSamplerState:g_blit_samp atIndex:0];
    float uv[PRESENT_UNIFORMS];
    present_uniforms(uv, src, r, atomic_load_explicit(&g_origin_ll, memory_order_relaxed));
    [en setFragmentBytes:uv length:sizeof uv atIndex:0];
    [en drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
    [en endEncoding];
    return 1;
}
// DM_PRESENT_UPSCALE: opt-in MetalFX spatial scaling of the valid content to its viewport, in perceptual mode (present_raw_src gives gamma bytes); in place (DM_FX_INPLACE)
// or into the canvas (DM_FX_DIRECT) when the shapes allow. Replacing the scaler waits for earlier presents and is throttled while a window resizes.
#define FX_REMAKE_PRESENTS 30
// in_place_n, direct_n: presents that read the presented texture, wrote the canvas
typedef struct { id<MTL4FXSpatialScaler> sc; id<MTLTexture> in, out; uint64_t made_at, in_place_n, direct_n; int made; NSUInteger refused[6]; } fx_state;
static fx_state g_fx_present;   // only the present thread encodes or replaces the scaler
static id<MTL4Compiler> g_fx_comp;
static int g_fx_mode = -1;   // 1 = metalfx, 0 = off
static int fg_on(void); static double fg_fixed_scale(void);
static int fx_mode(void) {
    if (g_fx_mode >= 0) return g_fx_mode;
    const char *e = getenv("DM_PRESENT_UPSCALE"); int v = 0;
    if (e && (!strcmp(e, "metalfx") || !strcmp(e, "1"))) v = 1;
    else if (e && (!strcmp(e, "off") || !strcmp(e, "0"))) v = 0;
    else if (e && *e) MLOG("[RED] DM_PRESENT_UPSCALE=%s: metalfx or off; keeping %s", e, v ? "metalfx" : "off");
    if (!v && fg_on() && fg_fixed_scale() > 0 && fg_fixed_scale() < 1.0) { v = 1; MLOG("present upscaling: metalfx, as frame generation scales its frames below shown size (DM_FRAMEGEN_SCALE)"); }
    if (v && !(g_q4 && [MTLFXSpatialScalerDescriptor supportsMetal4FX:g_dev])) {
        MLOG("present upscaling: this GPU has no Metal 4 MetalFX spatial scaler; the present scales bilinearly");
        v = 0;
    }
    MLOG("present upscaling (DM_PRESENT_UPSCALE): %s", v ? "metalfx, MetalFX's spatial scaler where the picture is shown larger than the game renders it" : "off, bilinear");
    return g_fx_mode = v;
}
// at least as large in both directions and larger in one
static int fx_wanted(MTLViewport vp, NSUInteger cw, NSUInteger ch) {
    NSUInteger w = (NSUInteger)vp.width, h = (NSUInteger)vp.height;
    return cw && ch && w >= cw && h >= ch && (w > cw || h > ch);
}
static id<MTLTexture> fx_tex(__strong id<MTLTexture> *slot, MTLPixelFormat pf, NSUInteger w, NSUInteger h, MTLTextureUsage usage, NSString *label) {
    if (*slot) return *slot;
    MTLTextureDescriptor *td = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:pf width:w height:h mipmapped:NO];
    td.storageMode = MTLStorageModePrivate; td.usage = usage;
    id<MTLTexture> t = [g_dev newTextureWithDescriptor:td];
    if (!t) {
        MLOG("[RED] present upscaling: cannot create the %s (%lux%lu format %lu)", label.UTF8String, (unsigned long)w, (unsigned long)h, (unsigned long)pf);
        return nil;
    }
    t.label = label; res_add(t); res_commit();
    return *slot = t;
}
// Returns the scaled picture for a 1:1 draw, the canvas (*wrote = 1: no pass), or nil (the bilinear pass).
// remake_wait: presents still on the GPU may read fx's textures: a new scaler waits for them and for FX_REMAKE_PRESENTS presents since the last.
static id<MTLTexture> fx_encode(fx_state *fx, id<MTL4CommandBuffer> cb, id<MTLTexture> raw, const NSUInteger r[4], MTLViewport vp, MTLPixelFormat out_pf, int remake_wait, id<MTLTexture> canvas, int *wrote) {
    NSUInteger cw = r[2], ch = r[3], ow = (NSUInteger)vp.width, oh = (NSUInteger)vp.height;
    if (fx_mode() != 1 || !fx_wanted(vp, cw, ch)) return nil;
    NSUInteger key[6] = {cw, ch, raw.pixelFormat, ow, oh, out_pf};
    id<MTL4FXSpatialScaler> sc = fx->sc;
    if (!sc || sc.inputWidth != cw || sc.inputHeight != ch || sc.colorTextureFormat != raw.pixelFormat || sc.outputWidth != ow || sc.outputHeight != oh || sc.outputTextureFormat != out_pf) {
        if (!memcmp(key, fx->refused, sizeof key)) return nil;
        if (remake_wait && fx->made && g_present_n < fx->made_at + FX_REMAKE_PRESENTS) return nil;
        if (remake_wait) {
            pthread_mutex_lock(&g_pq_mu);
            while (g_pq_inflight) pthread_cond_wait(&g_pq_cv, &g_pq_mu);
            pthread_mutex_unlock(&g_pq_mu);
        }
        res_remove(fx->in); res_remove(fx->out); fx->sc = nil; fx->in = fx->out = nil;
        uint64_t t0 = now_ns(); NSError *e = nil;
        if (!g_fx_comp) g_fx_comp = [g_dev newCompilerWithDescriptor:[MTL4CompilerDescriptor new] error:&e];
        MTLFXSpatialScalerDescriptor *d = [MTLFXSpatialScalerDescriptor new];
        d.colorTextureFormat = raw.pixelFormat; d.outputTextureFormat = out_pf; d.inputWidth = cw; d.inputHeight = ch; d.outputWidth = ow; d.outputHeight = oh;
        d.colorProcessingMode = MTLFXSpatialScalerColorProcessingModePerceptual;
        sc = g_fx_comp ? [d newSpatialScalerWithDevice:g_dev compiler:g_fx_comp] : nil;
        fx->made_at = g_present_n; fx->made++;
        if (!sc) {
            memcpy(fx->refused, key, sizeof key);
            MLOG("present upscaling: MetalFX makes no spatial scaler for %lux%lu format %lu → %lux%lu format %lu%s; this size is scaled bilinearly", (unsigned long)cw, (unsigned long)ch, (unsigned long)raw.pixelFormat,
                 (unsigned long)ow, (unsigned long)oh, (unsigned long)out_pf, g_fx_comp ? "" : " (no Metal 4 compiler)");
            return nil;
        }
        fx->sc = sc;
        MLOG("present upscaling: MetalFX spatial scaler %lux%lu → %lux%lu (format %lu → %lu, scaler #%d, made in %.1f ms)", (unsigned long)cw, (unsigned long)ch, (unsigned long)ow, (unsigned long)oh,
             (unsigned long)raw.pixelFormat, (unsigned long)out_pf, fx->made, (now_ns() - t0) / 1e6);
    }
    static int in_place_ok = -1;
    if (in_place_ok < 0) { const char *e = getenv("DM_FX_INPLACE"); in_place_ok = !(e && !strcmp(e, "0")); }
    int in_place = in_place_ok && !r[0] && !r[1] && raw.width == cw && raw.height == ch && (raw.usage & sc.colorTextureUsage) == sc.colorTextureUsage && raw.storageMode == MTLStorageModePrivate;
    int direct = canvas && canvas.width == ow && canvas.height == oh && canvas.pixelFormat == out_pf && (canvas.usage & sc.outputTextureUsage) == sc.outputTextureUsage;
    id<MTLTexture> in = in_place ? raw : fx_tex(&fx->in, raw.pixelFormat, cw, ch, sc.colorTextureUsage | MTLTextureUsageShaderRead, @"present upscale input");
    id<MTLTexture> out = direct ? canvas : fx_tex(&fx->out, out_pf, ow, oh, sc.outputTextureUsage | MTLTextureUsageShaderRead, @"present upscale output");
    if (!in || !out) { memcpy(fx->refused, key, sizeof key); return nil; }
    // the copy of the crop, or one word when reading in place (mfx_order)
    mfx_order(cb, raw, MTLOriginMake(r[0], r[1], 0), MTLSizeMake(cw, ch, 1), in_place ? nil : in);
    sc.colorTexture = in; sc.inputContentWidth = cw; sc.inputContentHeight = ch; sc.outputTexture = out;
    [sc encodeToCommandBuffer:cb];
    if (in_place && !fx->in_place_n++ && remake_wait) MLOG("present upscaling: MetalFX reads the presented texture itself (%lux%lu), no copy (DM_FX_INPLACE=0 copies it)", (unsigned long)cw, (unsigned long)ch);
    if (direct && !fx->direct_n++ && remake_wait) MLOG("present upscaling: MetalFX writes the drawable itself (%lux%lu), no present pass after it (DM_FX_DIRECT=0 keeps the pass)", (unsigned long)ow, (unsigned long)oh);
    *wrote = direct;
    return out;
}
