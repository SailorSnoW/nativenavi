// Relaxed draw-pass alias-barrier tracking (DM_NVN_ALIAS_TRACK), SSBO-range deferred ORDER_INDIRECT_DATA barriers (DM_NVN_IND_BAR_RANGE),
// and compute hoisting across read-only SSBOs and samples-passed / conditional-render ops (DM_NVN_CSH_OCC).
#include "../nvn/nvn_mtl.m"
void *front_metal_layer(void) { return NULL; }
module_t *module_of(const void *p) { (void)p; return NULL; }
module_t *g_mod; int g_nmod;
void svc_thread_dump(void) {}
uint64_t now_ns(void) { return bp_now(); }

static int checks, failed;
#define CHECK(c, label) do { checks++; if (!(c)) { failed++; fprintf(stderr, "FAIL: %s\n", label); } } while (0)
#define EXPECT(label, want, got) do { checks++; long long w_ = (long long)(want), g_ = (long long)(got); if (w_ != g_) { failed++; fprintf(stderr, "FAIL: %s: expected %lld, got %lld\n", label, w_, g_); } } while (0)

static const char *k_msl =
    "#include <metal_stdlib>\nusing namespace metal;\n"
    "struct VOut { float4 pos [[position]]; };\n"
    "struct WrArgs { device uint *buf [[id(0)]]; constant uint *c0 [[id(1)]]; };\n"
    "struct SampleArgs { texture2d<float> tex [[id(0)]]; sampler smp [[id(1)]]; };\n"
    "struct CsSampArgs { texture2d<float> tex [[id(0)]]; sampler smp [[id(1)]]; device uint *out [[id(2)]]; };\n"
    "struct RoArgs { device const uint *buf [[id(0)]]; };\n"
    "static float4 tri(uint vid) { float2 p[3] = {float2(-1,-1), float2(3,-1), float2(-1,3)}; return float4(p[vid % 3], 0, 1); }\n"
    "vertex VOut vs_plain(uint vid [[vertex_id]]) { return {tri(vid)}; }\n"
    "vertex VOut vs_write_ind(uint vid [[vertex_id]], constant WrArgs &a [[buffer(0)]]) {\n"
    "    if (vid == 0) { a.buf[0] = 3u; a.buf[1] = 1u; a.buf[2] = 0u; a.buf[3] = 0u; }\n"
    "    return {tri(vid)};\n"
    "}\n"
    "vertex VOut vs_read_ro(uint vid [[vertex_id]], constant RoArgs &a [[buffer(0)]]) {\n"
    "    float z = a.buf[0] == 999999u ? 0.5f : 0.0f;\n"
    "    float4 p = tri(vid); p.z = z; return {p};\n"
    "}\n"
    "fragment float4 fs_red() { return float4(1, 0, 0, 1); }\n"
    "fragment float4 fs_green() { return float4(0, 1, 0, 1); }\n"
    "fragment float4 fs_blue() { return float4(0, 0, 1, 1); }\n"
    "fragment float4 fs_sample(constant SampleArgs &a [[buffer(0)]]) {\n"
    "    return a.tex.sample(a.smp, float2(0.5, 0.5));\n"
    "}\n"
    "kernel void cs_write(constant WrArgs &a [[buffer(0)]], uint3 p [[thread_position_in_grid]]) {\n"
    "    if (!any(p != uint3(0))) a.buf[0] = 0x12345678u;\n"
    "}\n"
    "kernel void cs_write_ind(constant WrArgs &a [[buffer(0)]], uint3 p [[thread_position_in_grid]]) {\n"
    "    if (!any(p != uint3(0))) { a.buf[0] = 1u; a.buf[1] = 1u; a.buf[2] = 1u; }\n"
    "}\n"
    "kernel void cs_sample(constant CsSampArgs &a [[buffer(0)]], uint3 p [[thread_position_in_grid]]) {\n"
    "    if (!any(p != uint3(0))) {\n"
    "        float4 c = a.tex.sample(a.smp, float2(0.5, 0.5));\n"
    "        a.out[0] = (uint(c.r * 255.0f + 0.5f)) | (uint(c.g * 255.0f + 0.5f) << 8) | (uint(c.b * 255.0f + 0.5f) << 16) | (uint(c.a * 255.0f + 0.5f) << 24);\n"
    "    }\n"
    "}\n";

static NvShader *mk_sh(id<MTLLibrary> lib, NSString *name, int stage, int has_args) {
    NvShader *s = [NvShader new];
    s->stage = stage;
    s->fn = [lib newFunctionWithName:name];
    if (has_args) s->ae = [s->fn newArgumentEncoderWithBufferIndex:0];
    snprintf(s->key, sizeof s->key, "%s", name.UTF8String);
    return s;
}

static void mk_tex(tex_t *t, pool_t *pool, uint8_t *mem, uint64_t off, uint64_t ser, uint32_t w, uint32_t h) {
    memset(t, 0, sizeof *t);
    t->magic = MAGIC('T', 'E', 'X', 0);
    t->serial = ser;
    t->pool = pool;
    t->mem = mem + off;
    t->off = off;
    t->d.target = NVN_TEXTURE_TARGET_2D;
    t->d.format = NVN_FORMAT_RGBA8;
    t->d.width = w;
    t->d.height = h;
    t->d.depth = 1;
    t->d.levels = 1;
    t->d.flags = NVN_TEXTURE_FLAGS_COMPRESSIBLE;
    nvn_tex_layout(&t->d, &t->L);
}

static uint32_t read_px(id<MTLTexture> mt) {
    uint32_t px = 0;
    id<MTLBuffer> dst = [g_dev newBufferWithLength:256 options:MTLResourceStorageModeShared];
    if (!mt || !dst) return 0;
    id<MTLCommandBuffer> cb = cl_cb();
    id<MTLBlitCommandEncoder> be = [cb blitCommandEncoder];
    [be copyFromTexture:mt sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0, 0, 0) sourceSize:MTLSizeMake(1, 1, 1) toBuffer:dst destinationOffset:0 destinationBytesPerRow:256 destinationBytesPerImage:256];
    [be endEncoding]; [cb commit]; [cb waitUntilCompleted];
    memcpy(&px, dst.contents, 4);
    return px;
}

static void begin_sub(void) { mtl_sub_begin(); state_reset(); memset(&R, 0, sizeof R); R.rt.n = 1; R.has_rt = 1; }
static void end_sub(const char *what) { uint64_t f = mtl_sub_commit(); CHECK(mtl_wait(f, 5000000000ull), what); mtl_drain(); CHECK(!mtl_last_commit_error(), "no GPU error"); }

int main(void) { @autoreleasepool {
    mtl_init();
    NSError *err = nil;
    id<MTLLibrary> lib = [g_dev newLibraryWithSource:@(k_msl) options:nil error:&err];
    CHECK(lib != nil, "test shaders compile");
    if (!lib) return 1;

    NvShader *vs_plain = mk_sh(lib, @"vs_plain", 0, 0);
    NvShader *vs_wr = mk_sh(lib, @"vs_write_ind", 0, 1);
    vs_wr->rf.nb = 2; vs_wr->rf.drv_read[0] = 1;
    vs_wr->rf.b[0] = (nvn_rbind){.kind = NVN_RB_SBUFP, .rw = 1, .reg = 0, .aid = 0};
    vs_wr->rf.b[1] = (nvn_rbind){.kind = NVN_RB_DRV0, .aid = 1};
    NvShader *vs_ro = mk_sh(lib, @"vs_read_ro", 0, 1);
    vs_ro->rf.nb = 1;
    vs_ro->rf.b[0] = (nvn_rbind){.kind = NVN_RB_SBUFP, .rw = 0, .reg = 0, .aid = 0};
    NvShader *fs_red = mk_sh(lib, @"fs_red", 1, 0); fs_red->rf.color_known = 1; fs_red->rf.color_mask = 1;
    NvShader *fs_green = mk_sh(lib, @"fs_green", 1, 0); fs_green->rf.color_known = 1; fs_green->rf.color_mask = 1;
    NvShader *fs_blue = mk_sh(lib, @"fs_blue", 1, 0); fs_blue->rf.color_known = 1; fs_blue->rf.color_mask = 1;
    NvShader *fs_samp = mk_sh(lib, @"fs_sample", 1, 1); fs_samp->rf.color_known = 1; fs_samp->rf.color_mask = 1;
    fs_samp->rf.nb = 2;
    fs_samp->rf.b[0] = (nvn_rbind){.kind = NVN_RB_TEX, .reg = 0, .aid = 0, .dtt = MTLTextureType2D, .dpf = NVN_DPF_FLOAT};
    fs_samp->rf.b[1] = (nvn_rbind){.kind = NVN_RB_SAMP, .reg = 0, .aid = 1};
    NvShader *cs_wr = mk_sh(lib, @"cs_write", 5, 1);
    cs_wr->rf.tg[0] = cs_wr->rf.tg[1] = cs_wr->rf.tg[2] = 1;
    cs_wr->rf.nb = 2; cs_wr->rf.drv_read[0] = 1;
    cs_wr->rf.b[0] = (nvn_rbind){.kind = NVN_RB_SBUFP, .rw = 1, .reg = 0, .aid = 0};
    cs_wr->rf.b[1] = (nvn_rbind){.kind = NVN_RB_DRV0, .aid = 1};
    NvShader *cs_ind = mk_sh(lib, @"cs_write_ind", 5, 1);
    cs_ind->rf.tg[0] = cs_ind->rf.tg[1] = cs_ind->rf.tg[2] = 1;
    cs_ind->rf.nb = 2; cs_ind->rf.drv_read[0] = 1;
    cs_ind->rf.b[0] = (nvn_rbind){.kind = NVN_RB_SBUFP, .rw = 1, .reg = 0, .aid = 0};
    cs_ind->rf.b[1] = (nvn_rbind){.kind = NVN_RB_DRV0, .aid = 1};
    NvShader *cs_samp = mk_sh(lib, @"cs_sample", 5, 1);
    cs_samp->rf.tg[0] = cs_samp->rf.tg[1] = cs_samp->rf.tg[2] = 1;
    cs_samp->rf.nb = 3;
    cs_samp->rf.b[0] = (nvn_rbind){.kind = NVN_RB_TEX, .reg = 0, .aid = 0, .dtt = MTLTextureType2D, .dpf = NVN_DPF_FLOAT};
    cs_samp->rf.b[1] = (nvn_rbind){.kind = NVN_RB_SAMP, .reg = 0, .aid = 1};
    cs_samp->rf.b[2] = (nvn_rbind){.kind = NVN_RB_SBUFP, .rw = 1, .reg = 0, .aid = 2};

    prog_t p_red = {.serial = 980001}, p_green = {.serial = 980002}, p_blue = {.serial = 980003};
    prog_t p_samp = {.serial = 980004}, p_wr = {.serial = 980005}, p_ro = {.serial = 980006}, p_cs = {.serial = 980007};
    prog_t p_cs_ind = {.serial = 980008}, p_cs_samp = {.serial = 980009};
    NvProg *np_red = [NvProg new]; np_red->sh[0] = vs_plain; np_red->sh[1] = fs_red; serial_put(p_red.serial, np_red);
    NvProg *np_green = [NvProg new]; np_green->sh[0] = vs_plain; np_green->sh[1] = fs_green; serial_put(p_green.serial, np_green);
    NvProg *np_blue = [NvProg new]; np_blue->sh[0] = vs_plain; np_blue->sh[1] = fs_blue; serial_put(p_blue.serial, np_blue);
    NvProg *np_samp = [NvProg new]; np_samp->sh[0] = vs_plain; np_samp->sh[1] = fs_samp; serial_put(p_samp.serial, np_samp);
    NvProg *np_wr = [NvProg new]; np_wr->sh[0] = vs_wr; np_wr->sh[1] = fs_green; serial_put(p_wr.serial, np_wr);
    NvProg *np_ro = [NvProg new]; np_ro->sh[0] = vs_ro; np_ro->sh[1] = fs_green; serial_put(p_ro.serial, np_ro);
    NvProg *np_cs = [NvProg new]; np_cs->sh[5] = cs_wr; serial_put(p_cs.serial, np_cs);
    NvProg *np_cs_ind = [NvProg new]; np_cs_ind->sh[5] = cs_ind; serial_put(p_cs_ind.serial, np_cs_ind);
    NvProg *np_cs_samp = [NvProg new]; np_cs_samp->sh[5] = cs_samp; serial_put(p_cs_samp.serial, np_cs_samp);

    size_t page = (size_t)getpagesize(), sz = 16 * page;
    uint8_t *buf = NULL, *imgmem = NULL, *cmds = NULL;
    if (posix_memalign((void **)&buf, page, sz) || posix_memalign((void **)&imgmem, page, sz) || posix_memalign((void **)&cmds, page, sz)) return 1;
    memset(buf, 0, sz); memset(imgmem, 0, sz); memset(cmds, 0, sz);
    mtl_pool_add(buf, sz); mtl_pool_add(cmds, sz);
    pool_t gpool = {.magic = MAGIC('P', 'O', 'O', 'L'), .mem = imgmem, .size = sz, .flags = NVN_MEMORY_POOL_FLAGS_CPU_NO_ACCESS | NVN_MEMORY_POOL_FLAGS_GPU_CACHED};

    // Two textures at the same pool offset with different sizes form an NvImageHeap resolution family; a third at another offset is an unrelated render target.
    tex_t t1, t2, t_out;
    mk_tex(&t1, &gpool, imgmem, 0, 981001, 32, 32);
    mk_tex(&t2, &gpool, imgmem, 0, 981002, 16, 16);
    mk_tex(&t_out, &gpool, imgmem, 8 * page, 981003, 16, 16);
    mtl_tex_init(&t1); mtl_tex_init(&t2); mtl_tex_init(&t_out);
    mtl_reg_tex(10, &t1, NULL); mtl_reg_tex(11, &t2, NULL); mtl_reg_tex(12, &t_out, NULL);
    samp_par sp = {0}; mtl_reg_samp(1, &sp);

    size_t used = 0;
    #define EMIT(OP, X) do { size_t z_ = (8 + sizeof(X) + 7) & ~7ull; op_hdr h_ = {OP, (uint32_t)z_}; memcpy(cmds + used, &h_, 8); memcpy(cmds + used + 8, &(X), sizeof(X)); used += z_; } while (0)
    #define RUN() do { op_hdr e_ = {OP_END, 8}; memcpy(cmds + used, &e_, 8); mtl_exec(cmds); used = 0; } while (0)

    // 1. Alias-barrier tracking under DM_NVN_BARRIER=game:
    //    (a) Writing T1 on an NvImageHeap then sampling T1 in the next relaxed pass needs no alias flush when DM_NVN_ALIAS_TRACK=1.
    //    (b) Sampling T2 (a different texture on the same NvImageHeap) triggers the alias flush and reads T1's colour bytes.
    //    (c) A shader write in a relaxed pass marks g_alias_any_dirty so the next relaxed pass flushes aliases.
    if (barrier_game()) {
        int track = alias_track_on();
        p_set_rt rt1 = {.n = 1, .color = {&t1}}, rt_out = {.n = 1, .color = {&t_out}};
        p_bind_program bp_green = {.prog = &p_green, .stages = 3}, bp_red = {.prog = &p_red, .stages = 3}, bp_blue = {.prog = &p_blue, .stages = 3}, bp_samp = {.prog = &p_samp, .stages = 3}, bp_wr = {.prog = &p_wr, .stages = 3};
        p_bind_tex1 bt1 = {.stage = 1, .slot = 0, .h = 10u | (1u << 20)}, bt2 = {.stage = 1, .slot = 0, .h = 11u | (1u << 20)};
        p_draw tri = {.prim = 4, .count = 3, .instances = 1};
        p_bind_buf ssbo0 = {.stage = 0, .index = 0, .addr = (uint64_t)buf, .size = 64};

        // 1a: Pass 1 writes T1 (green); Pass 2 renders to t_out sampling T1 (same MTLTexture).
        begin_sub();
        EMIT(OP_SET_RT, rt1); EMIT(OP_BIND_PROGRAM, bp_green); EMIT(OP_DRAW, tri);
        EMIT(OP_SET_RT, rt_out); EMIT(OP_BIND_PROGRAM, bp_samp); EMIT(OP_BIND_TEX1, bt1); EMIT(OP_DRAW, tri);
        RUN();
        CHECK(resource_vis() & MTL4VisibilityOptionResourceAlias, "image family heap turns on ResourceAlias globally");
        if (track) CHECK(g_alias_heap_n > 0, "DM_NVN_ALIAS_TRACK=1: sampling the same image-heap texture keeps the alias flush skipped");
        else EXPECT("DM_NVN_ALIAS_TRACK=0: relaxed entry flushed aliases unconditionally", 0, g_alias_heap_n);
        end_sub("1a completes");
        EXPECT("1a: sampling T1 reads green", 0xff00ff00u, read_px(tex_mtl_replay(&t_out)));

        // 1b: Pass 1 writes T1 (red); Pass 2 renders to t_out sampling T2 (different MTLTexture on the same NvImageHeap).
        begin_sub();
        EMIT(OP_SET_RT, rt1); EMIT(OP_BIND_PROGRAM, bp_red); EMIT(OP_DRAW, tri);
        EMIT(OP_SET_RT, rt_out); EMIT(OP_BIND_PROGRAM, bp_samp); EMIT(OP_BIND_TEX1, bt2); EMIT(OP_DRAW, tri);
        RUN();
        EXPECT("1b: sampling a different texture on the written image heap flushes aliases", 0, g_alias_heap_n);
        end_sub("1b completes");
        EXPECT("1b: sampling T2 sees T1's red bytes", 0xff0000ffu, read_px(tex_mtl_replay(&t_out)));

        // 1c: Pass 1 performs a shader write (g_pass_swrite=1); Pass 2 opens relaxed and flushes aliases.
        begin_sub();
        EMIT(OP_SET_RT, rt_out); EMIT(OP_BIND_PROGRAM, bp_wr); EMIT(OP_BIND_SSBO, ssbo0); EMIT(OP_DRAW, tri);
        EMIT(OP_SET_RT, rt1); EMIT(OP_BIND_PROGRAM, bp_blue); EMIT(OP_DRAW, tri);
        RUN();
        EXPECT("1c: g_alias_any_dirty cleared by the relaxed pass following a shader write", 0, g_alias_any_dirty);
        end_sub("1c completes");
        EXPECT("1c: pass 2 drew blue", 0xffff0000u, read_px(tex_mtl_replay(&t1)));
    }

    // 2. SSBO-range deferred ORDER_INDIRECT_DATA barrier:
    //    (a) Disjoint SSBO write + ORDER_INDIRECT_DATA + indirect draw keeps one render pass when DM_NVN_IND_BAR_RANGE=1.
    //    (b) Overlapping SSBO write (writing the indirect draw args) + ORDER_INDIRECT_DATA + indirect draw splits and draws.
    {
        int range_on = ind_bar_range_on();
        uint32_t *ind_disjoint = (uint32_t *)(buf + 4096);
        ind_disjoint[0] = 3; ind_disjoint[1] = 1; ind_disjoint[2] = 0; ind_disjoint[3] = 0;
        uint32_t *ind_overlap = (uint32_t *)buf;
        memset(ind_overlap, 0, 64);

        p_set_rt rt_out = {.n = 1, .color = {&t_out}};
        p_clear_color clr = {.index = 0, .mask = 0xf, .rgba = {0, 0, 0, 1}};
        p_bind_program bp_wr = {.prog = &p_wr, .stages = 3}, bp_blue = {.prog = &p_blue, .stages = 3};
        p_bind_buf ssbo0 = {.stage = 0, .index = 0, .addr = (uint64_t)buf, .size = 64};
        p_draw tri = {.prim = 4, .count = 3, .instances = 1};
        p_draw ind_b = {.prim = 4, .ind = (uint64_t)ind_disjoint};
        p_draw ind_a = {.prim = 4, .ind = (uint64_t)ind_overlap};
        int32_t bar_ind = NVN_BARRIER_ORDER_INDIRECT_DATA_BIT | NVN_BARRIER_INVALIDATE_SHADER_BIT;

        // 2a: disjoint (after a full barrier so no earlier relaxed pass's shader writes are pending)
        g_last_end_relaxed = 0;
        begin_sub();
        uint64_t p0 = g_stat_pass;
        EMIT(OP_SET_RT, rt_out); EMIT(OP_CLEAR_COLOR, clr);
        EMIT(OP_BIND_PROGRAM, bp_wr); EMIT(OP_BIND_SSBO, ssbo0); EMIT(OP_DRAW, tri);
        EMIT(OP_BARRIER, bar_ind);
        EMIT(OP_BIND_PROGRAM, bp_blue); EMIT(OP_DRAW, ind_b);
        RUN();
        EXPECT("2a: disjoint ORDER_INDIRECT_DATA pass count", range_on ? 1 : 2, g_stat_pass - p0);
        end_sub("2a completes");
        EXPECT("2a: disjoint indirect draw drew blue", 0xffff0000u, read_px(tex_mtl_replay(&t_out)));

        // 2b: overlapping (vs_wr writes {3,1,0,0} into ind_overlap, then ind_a draws from ind_overlap!)
        memset(ind_overlap, 0, 64);
        begin_sub();
        p0 = g_stat_pass;
        EMIT(OP_SET_RT, rt_out); EMIT(OP_CLEAR_COLOR, clr);
        EMIT(OP_BIND_PROGRAM, bp_wr); EMIT(OP_BIND_SSBO, ssbo0); EMIT(OP_DRAW, tri);
        EMIT(OP_BARRIER, bar_ind);
        EMIT(OP_BIND_PROGRAM, bp_blue); EMIT(OP_DRAW, ind_a);
        RUN();
        EXPECT("2b: overlapping ORDER_INDIRECT_DATA splits the pass", 2, g_stat_pass - p0);
        end_sub("2b completes");
        EXPECT("2b: overlapping indirect draw saw GPU-written vertexCount=3 and drew blue", 0xffff0000u, read_px(tex_mtl_replay(&t_out)));
    }

    // 3. Compute hoisting across read-only SSBOs and samples-passed / conditional-render ops (DM_NVN_CSH_OCC):
    {
        int occ_on = csh_occ_on();
        uint32_t *ro_buf = (uint32_t *)(buf + 8192);
        uint32_t *cs_out = (uint32_t *)(buf + 12288);
        uint64_t *rep_dst = (uint64_t *)(buf + 16384);
        ro_buf[0] = 0; cs_out[0] = 0; rep_dst[0] = 0; rep_dst[1] = 0;

        p_set_rt rt_out = {.n = 1, .color = {&t_out}};
        p_bind_program bp_ro = {.prog = &p_ro, .stages = 3}, bp_red = {.prog = &p_red, .stages = 3}, bp_cs = {.prog = &p_cs, .stages = 0x20};
        p_bind_buf ssbo_ro = {.stage = 0, .index = 0, .addr = (uint64_t)ro_buf, .size = 64};
        p_bind_buf ssbo_cs = {.stage = 5, .index = 0, .addr = (uint64_t)cs_out, .size = 64};
        p_bind_buf ssbo_cs_hit = {.stage = 5, .index = 0, .addr = (uint64_t)ro_buf, .size = 64};
        p_draw tri = {.prim = 4, .count = 3, .instances = 1};
        p_dispatch dp = {.x = 1, .y = 1, .z = 1};
        uint64_t reset_sp = NVN_COUNTER_TYPE_SAMPLES_PASSED;
        struct { uint64_t type, addr; } rep_sp = {NVN_COUNTER_TYPE_SAMPLES_PASSED, (uint64_t)rep_dst};
        p_render_cond rc_on = {.mode = 2, .addr = 0};

        // Prime g_vis_on = 1 before the pass (as a real frame with occlusion queries has).
        begin_sub();
        EMIT(OP_RESET_COUNTER, reset_sp);
        RUN();
        end_sub("prime vis_on");

        // 3a: disjoint compute dispatch hoisted ahead of pass
        begin_sub();
        uint64_t m0 = g_csh_moved, p0 = g_stat_pass;
        EMIT(OP_SET_RT, rt_out);
        EMIT(OP_BIND_PROGRAM, bp_ro); EMIT(OP_BIND_SSBO, ssbo_ro); EMIT(OP_DRAW, tri);
        EMIT(OP_REPORT_COUNTER, rep_sp); EMIT(OP_RESET_COUNTER, reset_sp); EMIT(OP_RENDER_COND, rc_on);
        EMIT(OP_BIND_PROGRAM, bp_cs); EMIT(OP_BIND_SSBO, ssbo_cs); EMIT(OP_DISPATCH, dp);
        EMIT(OP_BIND_PROGRAM, bp_red); EMIT(OP_DRAW, tri);
        RUN();
        EXPECT("3a: hoisted dispatch count", occ_on ? 1 : 0, g_csh_moved - m0);
        EXPECT("3a: pass count", occ_on ? 1 : 2, g_stat_pass - p0);
        end_sub("3a completes");
        EXPECT("3a: compute dispatch wrote its SSBO", 0x12345678u, cs_out[0]);
        EXPECT("3a: second draw painted red", 0xff0000ffu, read_px(tex_mtl_replay(&t_out)));

        // 3b: compute dispatch writing the read-only SSBO that draw 1 reads must NOT be hoisted
        ro_buf[0] = 0;
        begin_sub();
        m0 = g_csh_moved; p0 = g_stat_pass;
        EMIT(OP_SET_RT, rt_out);
        EMIT(OP_BIND_PROGRAM, bp_ro); EMIT(OP_BIND_SSBO, ssbo_ro); EMIT(OP_DRAW, tri);
        EMIT(OP_REPORT_COUNTER, rep_sp); EMIT(OP_RESET_COUNTER, reset_sp); EMIT(OP_RENDER_COND, rc_on);
        EMIT(OP_BIND_PROGRAM, bp_cs); EMIT(OP_BIND_SSBO, ssbo_cs_hit); EMIT(OP_DISPATCH, dp);
        EMIT(OP_BIND_PROGRAM, bp_red); EMIT(OP_DRAW, tri);
        RUN();
        EXPECT("3b: conflicting dispatch is not hoisted", 0, g_csh_moved - m0);
        EXPECT("3b: conflicting dispatch keeps 2 passes", 2, g_stat_pass - p0);
        end_sub("3b completes");
        EXPECT("3b: compute dispatch wrote after draw 1", 0x12345678u, ro_buf[0]);
    }

    // 4. Unified alias tracking across full draw passes and compute encoders (DM_NVN_ALIAS_TRACK):
    {
        int track = alias_track_on();
        uint32_t *cs_out = (uint32_t *)(buf + 20480);
        cs_out[0] = 0;
        p_set_rt rt1 = {.n = 1, .color = {&t1}}, rt_out = {.n = 1, .color = {&t_out}};
        p_bind_program bp_green = {.prog = &p_green, .stages = 3}, bp_red = {.prog = &p_red, .stages = 3}, bp_samp = {.prog = &p_samp, .stages = 3};
        p_bind_program bp_cs = {.prog = &p_cs, .stages = 0x20}, bp_cs_samp = {.prog = &p_cs_samp, .stages = 0x20};
        p_bind_tex1 bt1 = {.stage = 1, .slot = 0, .h = 10u | (1u << 20)}, bt2_cs = {.stage = 5, .slot = 0, .h = 11u | (1u << 20)};
        p_bind_buf ssbo_cs = {.stage = 5, .index = 0, .addr = (uint64_t)cs_out, .size = 64};
        p_draw tri = {.prim = 4, .count = 3, .instances = 1};
        p_dispatch dp = {.x = 1, .y = 1, .z = 1};
        int32_t bar_full = NVN_BARRIER_ORDER_PRIMITIVES_BIT | NVN_BARRIER_INVALIDATE_TEXTURE_BIT;

        // 4a: Pass 1 writes T1; non-aliased compute + full draw pass sampling T1 keep alias flush skipped when DM_NVN_ALIAS_TRACK=1.
        begin_sub();
        EMIT(OP_SET_RT, rt1); EMIT(OP_BIND_PROGRAM, bp_green); EMIT(OP_DRAW, tri);
        EMIT(OP_BIND_PROGRAM, bp_cs); EMIT(OP_BIND_SSBO, ssbo_cs); EMIT(OP_DISPATCH, dp);
        EMIT(OP_BARRIER, bar_full);
        EMIT(OP_SET_RT, rt_out); EMIT(OP_BIND_PROGRAM, bp_samp); EMIT(OP_BIND_TEX1, bt1); EMIT(OP_DRAW, tri);
        RUN();
        if (track) CHECK(g_alias_heap_n > 0, "4a: full draw pass after non-aliased compute keeps ResourceAlias skipped");
        else EXPECT("4a: DM_NVN_ALIAS_TRACK=0 flushed aliases on compute/full pass", 0, g_alias_heap_n);
        end_sub("4a completes");
        EXPECT("4a: compute wrote its SSBO", 0x12345678u, cs_out[0]);
        EXPECT("4a: full draw pass reading T1 sees green", 0xff00ff00u, read_px(tex_mtl_replay(&t_out)));

        // 4b: Pass 1 writes T1 (red); compute sampling T2 (other texture on the same NvImageHeap) triggers ResourceAlias and reads red.
        cs_out[0] = 0;
        begin_sub();
        EMIT(OP_SET_RT, rt1); EMIT(OP_BIND_PROGRAM, bp_red); EMIT(OP_DRAW, tri);
        EMIT(OP_BIND_PROGRAM, bp_cs_samp); EMIT(OP_BIND_TEX1, bt2_cs); EMIT(OP_BIND_SSBO, ssbo_cs); EMIT(OP_DISPATCH, dp);
        RUN();
        EXPECT("4b: compute sampling a different texture on the written image heap flushes aliases", 0, g_alias_heap_n);
        end_sub("4b completes");
        EXPECT("4b: compute sampling T2 sees T1's red bytes", 0xff0000ffu, cs_out[0]);
    }

    // 5. Range-tracked indirect compute dispatches (DM_NVN_IND_SPLIT_RANGE):
    {
        int ind_rng = ind_split_range_on();
        uint32_t *ind1 = (uint32_t *)(buf + 24576), *ind2 = (uint32_t *)(buf + 24640), *ind_ov = (uint32_t *)(buf + 24704);
        uint32_t *out1 = (uint32_t *)(buf + 28672), *out2 = (uint32_t *)(buf + 28736), *out3 = (uint32_t *)(buf + 28800);
        ind1[0] = 1; ind1[1] = 1; ind1[2] = 1;
        ind2[0] = 1; ind2[1] = 1; ind2[2] = 1;
        out1[0] = out2[0] = out3[0] = 0;
        p_bind_program bp_cs = {.prog = &p_cs, .stages = 0x20}, bp_cs_ind = {.prog = &p_cs_ind, .stages = 0x20};
        p_bind_buf s_out1 = {.stage = 5, .index = 0, .addr = (uint64_t)out1, .size = 64};
        p_bind_buf s_out2 = {.stage = 5, .index = 0, .addr = (uint64_t)out2, .size = 64};
        p_bind_buf s_out3 = {.stage = 5, .index = 0, .addr = (uint64_t)out3, .size = 64};
        p_bind_buf s_ind_ov = {.stage = 5, .index = 0, .addr = (uint64_t)ind_ov, .size = 64};
        p_dispatch d_ind1 = {.ind = (uint64_t)ind1}, d_ind2 = {.ind = (uint64_t)ind2}, d_ind_ov = {.ind = (uint64_t)ind_ov}, d_dir = {.x = 1, .y = 1, .z = 1};
        int32_t bar_ind = NVN_BARRIER_ORDER_INDIRECT_DATA_BIT | NVN_BARRIER_INVALIDATE_SHADER_BIT;
        int32_t bar_full = NVN_BARRIER_ORDER_PRIMITIVES_BIT | NVN_BARRIER_INVALIDATE_SHADER_BIT;

        // 5a: Two disjoint indirect dispatches separated by 0x28 stay in one encoder with no barrier when DM_NVN_IND_SPLIT_RANGE=1.
        begin_sub();
        uint64_t s0 = g_ind_splits, b0 = mtl_blit_barriers();
        EMIT(OP_BIND_PROGRAM, bp_cs);
        EMIT(OP_BIND_SSBO, s_out1); EMIT(OP_DISPATCH, d_ind1);
        EMIT(OP_BARRIER, bar_ind);
        EMIT(OP_BIND_SSBO, s_out2); EMIT(OP_DISPATCH, d_ind2);
        RUN();
        EXPECT("5a: disjoint indirect dispatches ind_splits", ind_rng ? 0 : 1, g_ind_splits - s0);
        EXPECT("5a: disjoint indirect dispatches blit_barriers", 0, mtl_blit_barriers() - b0);
        end_sub("5a completes");
        EXPECT("5a: first indirect dispatch wrote out1", 0x12345678u, out1[0]);
        EXPECT("5a: second indirect dispatch wrote out2", 0x12345678u, out2[0]);

        // 5b: Dispatch writes ind_ov, intermediate full barrier + unrelated dispatch clears g_dw (NOT g_ew!), then indirect dispatch reads ind_ov -> must split and see {1,1,1}.
        memset(ind_ov, 0, 64); out1[0] = out3[0] = 0;
        begin_sub();
        s0 = g_ind_splits;
        EMIT(OP_BIND_PROGRAM, bp_cs_ind); EMIT(OP_BIND_SSBO, s_ind_ov); EMIT(OP_DISPATCH, d_dir);
        EMIT(OP_BARRIER, bar_full);
        EMIT(OP_BIND_PROGRAM, bp_cs); EMIT(OP_BIND_SSBO, s_out1); EMIT(OP_DISPATCH, d_dir);
        EMIT(OP_BARRIER, bar_ind);
        EMIT(OP_BIND_SSBO, s_out3); EMIT(OP_DISPATCH, d_ind_ov);
        RUN();
        EXPECT("5b: indirect dispatch reading encoder-written args splits even after blit_barrier", 1, g_ind_splits - s0);
        end_sub("5b completes");
        EXPECT("5b: indirect dispatch ran with GPU-written {1,1,1} and wrote out3", 0x12345678u, out3[0]);

        // 5c: Pure-buffer compute dispatch between a full clear and its draw pass keeps the clear folded into the draw pass (1 pass instead of 2).
        out1[0] = 0;
        p_set_rt rt_out = {.n = 1, .color = {&t_out}};
        p_clear_color clr_g = {.index = 0, .mask = 0xf, .rgba = {0, 1, 0, 1}};
        p_bind_program bp_ro = {.prog = &p_ro, .stages = 3};
        p_bind_buf ssbo_ro = {.stage = 0, .index = 0, .addr = (uint64_t)out1, .size = 64};
        p_draw tri = {.prim = 4, .count = 3, .instances = 1};
        begin_sub();
        uint64_t p0 = g_stat_pass;
        EMIT(OP_SET_RT, rt_out); EMIT(OP_CLEAR_COLOR, clr_g);
        EMIT(OP_BIND_PROGRAM, bp_cs); EMIT(OP_BIND_SSBO, s_out1); EMIT(OP_DISPATCH, d_dir);
        uint64_t reset_sp = NVN_COUNTER_TYPE_SAMPLES_PASSED;
        EMIT(OP_SET_RT, rt_out); EMIT(OP_RESET_COUNTER, reset_sp);
        EMIT(OP_BIND_PROGRAM, bp_ro); EMIT(OP_BIND_SSBO, ssbo_ro); EMIT(OP_DRAW, tri);
        RUN();
        EXPECT("5c: pure-buffer compute between clear and draw keeps 1 pass", 1, g_stat_pass - p0);
        end_sub("5c completes");
        EXPECT("5c: compute wrote out1", 0x12345678u, out1[0]);
        EXPECT("5c: draw pass painted green", 0xff00ff00u, read_px(tex_mtl_replay(&t_out)));

        // 5d: Two dispatches with no game barrier between them emit 0 intra-encoder barriers even when g_alias_any_dirty is set.
        out1[0] = out2[0] = 0;
        begin_sub();
        uint64_t b1 = mtl_blit_barriers();
        g_alias_any_dirty = 1;
        EMIT(OP_BIND_PROGRAM, bp_cs);
        EMIT(OP_BIND_SSBO, s_out1); EMIT(OP_DISPATCH, d_dir);
        g_alias_any_dirty = 1;
        EMIT(OP_BIND_SSBO, s_out2); EMIT(OP_DISPATCH, d_dir);
        RUN();
        EXPECT("5d: unbarriered dispatches emit 0 spurious alias barriers", 0, mtl_blit_barriers() - b1);
        end_sub("5d completes");
        EXPECT("5d: both dispatches ran", 1, out1[0] == 0x12345678u && out2[0] == 0x12345678u);

        // 5e: Selective lazy clear: a clear of t_out survives an unrelated render pass (t1) and compute dispatch, then folds into t_out's pass.
        out1[0] = 0;
        p_set_rt rt_a = {.n = 1, .color = {&t1}};
        p_bind_program bp_red = {.prog = &p_red, .stages = 3};
        p_clear_color clr_b = {.index = 0, .mask = 0xf, .rgba = {0, 0, 1, 1}};
        struct { int32_t kind; chmask_st cm; } cm_off = {2, {0}};
        struct { int32_t kind; chmask_st cm; } cm_on = {2, {0xffffffffu}};
        begin_sub();
        uint64_t lct0, lcl0; mtl_lc_stats(&lct0, &lcl0);
        EMIT(OP_SET_RT, rt_out); EMIT(OP_CLEAR_COLOR, clr_b);
        EMIT(OP_SET_RT, rt_a); EMIT(OP_BIND_STATE, cm_on); EMIT(OP_BIND_PROGRAM, bp_red); EMIT(OP_DRAW, tri);
        EMIT(OP_BIND_PROGRAM, bp_cs); EMIT(OP_BIND_SSBO, s_out1); EMIT(OP_DISPATCH, d_dir);
        EMIT(OP_SET_RT, rt_out); EMIT(OP_BIND_STATE, cm_off); EMIT(OP_BIND_PROGRAM, bp_red); EMIT(OP_DRAW, tri);
        RUN();
        uint64_t lct1, lcl1; mtl_lc_stats(&lct1, &lcl1);
        end_sub("5e completes");
        EXPECT("5e: lazy clear folded into later pass of t_out", 1, lct1 - lct0);
        EXPECT("5e: no standalone clear pass landed", 0, lcl1 - lcl0);
        EXPECT("5e: t1 received red draw", 0xff0000ffu, read_px(tex_mtl_replay(&t1)));
        EXPECT("5e: compute wrote out1", 0x12345678u, out1[0]);
        EXPECT("5e: t_out holds blue clear (not overwritten by chmask=0 draw)", 0xffff0000u, read_px(tex_mtl_replay(&t_out)));

        // 5f: Unwritten-color MTLLoadActionDontCare: a pass whose color slot has chmask=0 skips loading from DRAM and leaves memory intact.
        begin_sub();
        uint64_t bwl0 = g_bw_load, bws0 = g_bw_store;
        EMIT(OP_SET_RT, rt_out); EMIT(OP_BIND_STATE, cm_off); EMIT(OP_BIND_PROGRAM, bp_red); EMIT(OP_DRAW, tri);
        RUN();
        end_sub("5f completes");
        uint64_t bwl1 = g_bw_load, bws1 = g_bw_store;
        EXPECT("5f: unwritten color slot skipped DRAM load (MTLLoadActionDontCare)", 0, bwl1 - bwl0);
        EXPECT("5f: unwritten color slot skipped DRAM store (MTLStoreActionDontCare)", 0, bws1 - bws0);
        EXPECT("5f: t_out memory untouched (still blue)", 0xffff0000u, read_px(tex_mtl_replay(&t_out)));
    }

    printf("t_pass_barriers: %d checks, %d failed\n", checks, failed);
    return failed ? 1 : 0;
} }
