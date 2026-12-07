// A recorded descriptor index is resolved against the execution pool, including an inherited pool and a pool changed after a bind. Synthetic NVN commands and 3D images only.
#define nvn_game_fps nvn_game_fps_mtl_default
#include "../nvn/nvn_mtl.m"
#undef nvn_game_fps
#define g_ft g_ft_hle
#include "../nvn/hle_nvn.c"
#undef g_ft
#include <unistd.h>
void *front_metal_layer(void) { return NULL; }
module_t *module_of(const void *p) { (void)p; return NULL; }
module_t *g_mod; int g_nmod;
void svc_thread_dump(void) {}
uint64_t now_ns(void) { return bp_now(); }
static int checks, failed;
#define CHECK(c, label) do { checks++; if (!(c)) { failed++; fprintf(stderr, "FAIL: %s\n", label); } } while (0)
static void apply(NVNcommandHandle h) {
    size_t n; uint8_t *p = nvn_rec_linear(h, &n);
    for (size_t at = 0; at < n;) { op_hdr op; memcpy(&op, p + at, 8); if (op.op == OP_END) break; CHECK(state_op(op.op, p + at + 8), "recorded binding replays"); at += op.size; }
    free(p);
}
static unsigned pixel(tex_t *t) {
    id<MTLBuffer> b = [g_dev newBufferWithLength:256 options:MTLResourceStorageModeShared];
    CHECK(b != nil, "image readback allocated"); if (!b) return 0;
    id<MTLCommandBuffer> cb = q_cb(); id<MTLBlitCommandEncoder> bl = [cb blitCommandEncoder];
    [bl copyFromTexture:tex_mtl(t) sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0,0,0) sourceSize:MTLSizeMake(1,1,1)
        toBuffer:b destinationOffset:0 destinationBytesPerRow:256 destinationBytesPerImage:256];
    [bl endEncoding]; [cb commit]; [cb waitUntilCompleted]; CHECK(cb.status == MTLCommandBufferStatusCompleted, "image readback completes");
    return ((const uint8_t *)b.contents)[0];
}
static void sampler_lifetime(const NVNsamplerPool *sp) {
    NVNsamplerBuilder sb = {0}; NVNsampler s_border = {0}, s_clamp = {0}, s_repeat = {0};
    const float custom_border[4] = {0.25f, 0.5f, 0.75f, 1.0f};
    h_nvnSamplerBuilderSetDefaults(&sb);
    h_nvnSamplerBuilderSetWrapMode(&sb, NVN_WRAP_MODE_CLAMP_TO_BORDER, NVN_WRAP_MODE_CLAMP_TO_BORDER, NVN_WRAP_MODE_CLAMP_TO_BORDER);
    h_nvnSamplerBuilderSetBorderColor(&sb, custom_border);
    h_nvnSamplerInitialize(&s_border, &sb);
    h_nvnSamplerBuilderSetDefaults(&sb);
    h_nvnSamplerBuilderSetMinMagFilter(&sb, NVN_MIN_FILTER_NEAREST, NVN_MAG_FILTER_NEAREST);
    h_nvnSamplerBuilderSetWrapMode(&sb, NVN_WRAP_MODE_CLAMP_TO_EDGE, NVN_WRAP_MODE_CLAMP_TO_EDGE, NVN_WRAP_MODE_CLAMP_TO_EDGE);
    h_nvnSamplerInitialize(&s_clamp, &sb);
    h_nvnSamplerBuilderSetWrapMode(&sb, NVN_WRAP_MODE_REPEAT, NVN_WRAP_MODE_REPEAT, NVN_WRAP_MODE_REPEAT);
    h_nvnSamplerInitialize(&s_repeat, &sb);

    int base = nvn_dpool_base(sp, 0), sid_b = base + 11, sid_c = base + 12;
    h_nvnSamplerPoolRegisterSampler(sp, 11, &s_border);
    void *view0 = NULL, *twin0 = NULL; uint64_t rid0 = 0, gen0 = 0;
    @autoreleasepool {
        os_unfair_lock_lock(&g_rmu);
        CHECK(samp_by_id(sid_b) != nil, "border-emulated sampler materializes");
        view0 = g_sview[sid_b]; twin0 = g_sview_w[sid_b]; rid0 = g_srid[sid_b];
        os_unfair_lock_unlock(&g_rmu);
    }
    CHECK(view0 != NULL && twin0 != NULL && rid0 != 0, "border-emulated sampler keeps primary and twin Metal states");
    gen0 = atomic_load(&g_reg_gen);
    h_nvnSamplerPoolRegisterSampler(sp, 11, &s_border);
    CHECK(g_sview[sid_b] == view0 && g_sview_w[sid_b] == twin0 && g_srid[sid_b] == rid0, "identical sampler re-registration keeps existing Metal states");
    CHECK(atomic_load(&g_reg_gen) == gen0, "identical sampler re-registration does not bump registration generation");

    NSError *error = nil;
    id<MTLLibrary> lib = [g_dev newLibraryWithSource:
        @"#include <metal_stdlib>\nusing namespace metal;\n"
        "struct A { sampler s [[id(0)]]; texture2d<float> t [[id(1)]]; device float *out [[id(2)]]; };\n"
        "kernel void k(constant A&a [[buffer(0)]], constant uint &idx [[buffer(1)]]) {"
        "a.out[idx] = a.t.sample(a.s, float2(-0.25, 0.5), level(0)).r; }" options:nil error:&error];
    CHECK(lib != nil, "sampler lifetime shader compiles"); if (!lib) return;
    NvShader *sh = [NvShader new]; sh->stage = 5; strcpy(sh->key, "1122334455667788_b");
    sh->fn = [lib newFunctionWithName:@"k"];
    sh->ae = [sh->fn newArgumentEncoderWithBufferIndex:0]; sh->arg_len = sh->ae.encodedLength;
    sh->rf.nb = 1; sh->rf.b[0] = (nvn_rbind){.kind = NVN_RB_SAMPT, .reg = 0, .aid = 0};
    id<MTLComputePipelineState> pipe = [g_dev newComputePipelineStateWithFunction:sh->fn error:&error];
    MTLTextureDescriptor *td = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatR8Unorm width:2 height:1 mipmapped:NO];
    td.storageMode = MTLStorageModeShared;
    id<MTLTexture> tex = [g_dev newTextureWithDescriptor:td];
    id<MTLBuffer> out = [g_dev newBufferWithLength:256 options:MTLResourceStorageModeShared];
    id<MTLBuffer> idx_buf = [g_dev newBufferWithLength:256 options:MTLResourceStorageModeShared];
    CHECK(pipe && tex && out && idx_buf, "sampler lifetime GPU resources allocated");
    if (!pipe || !tex || !out || !idx_buf) return;
    const uint8_t pixels[2] = {0, 255};
    [tex replaceRegion:MTLRegionMake2D(0, 0, 2, 1) mipmapLevel:0 withBytes:pixels bytesPerRow:2];
    memset(out.contents, 0xaa, 16);
    ((uint32_t *)idx_buf.contents)[0] = 0;
    ((uint32_t *)idx_buf.contents)[64] = 1;
    res_add(tex); res_add(out); res_add(idx_buf);

    h_nvnSamplerPoolRegisterSampler(sp, 12, &s_clamp);
    p_set_pool ps = {.pool = (const dpool_t *)sp}; state_op(OP_SET_SAMP_POOL, &ps);
    p_bind_tex1 bt = {.stage = 5, .slot = 0, .h = 12u << 20 | 1u}; state_op(OP_BIND_TEX1, &bt);

    __weak id<MTLSamplerState> weak_clamp = nil, weak_border = nil, weak_twin = nil;
    mtl_sub_begin();
    @autoreleasepool {
        os_unfair_lock_lock(&g_rmu);
        weak_border = (__bridge id<MTLSamplerState>)g_sview[sid_b];
        weak_twin = (__bridge id<MTLSamplerState>)g_sview_w[sid_b];
        os_unfair_lock_unlock(&g_rmu);
        id<MTL4ComputeCommandEncoder> en = dispatch_enc();
        enc_c_pso(en, pipe);
        CHECK(encode_args(en, sh, 5, 0), "first sampler argument encodes");
        uint64_t *arg0 = (uint64_t *)(void *)((uint8_t *)sh->ab_buf.contents + sh->ab_off);
        arg0[1] = tex.gpuResourceID._impl; arg0[2] = out.gpuAddress;
        enc_c_args(en, idx_buf.gpuAddress, 1);
        enc_c_dispatch(en, MTLSizeMake(1, 1, 1), MTLSizeMake(1, 1, 1));
        os_unfair_lock_lock(&g_rmu);
        weak_clamp = (__bridge id<MTLSamplerState>)g_sview[sid_c];
        os_unfair_lock_unlock(&g_rmu);
    }
    // Overwrite both slots while the submission is still open and materialize the replacement sampler.
    h_nvnSamplerPoolRegisterSampler(sp, 12, &s_repeat);
    h_nvnSamplerPoolRegisterSampler(sp, 11, &s_repeat);
    @autoreleasepool {
        os_unfair_lock_lock(&g_rmu);
        CHECK(samp_by_id(sid_c) != nil, "replacement sampler materializes");
        os_unfair_lock_unlock(&g_rmu);
    }
    CHECK(weak_clamp != nil && weak_border != nil && weak_twin != nil, "retired sampler states stay alive while the open submission has not completed");
    @autoreleasepool {
        id<MTL4ComputeCommandEncoder> en = dispatch_enc();
        enc_c_pso(en, pipe);
        CHECK(encode_args(en, sh, 5, 0), "second sampler argument encodes with replacement");
        uint64_t *arg1 = (uint64_t *)(void *)((uint8_t *)sh->ab_buf.contents + sh->ab_off);
        arg1[1] = tex.gpuResourceID._impl; arg1[2] = out.gpuAddress;
        enc_c_args(en, idx_buf.gpuAddress + 256, 1);
        enc_c_dispatch(en, MTLSizeMake(1, 1, 1), MTLSizeMake(1, 1, 1));
    }
    uint64_t f = mtl_sub_commit();
    CHECK(mtl_wait(f, 5000000000ull) && !mtl_last_commit_error(), "sampler lifetime submission completes");
    const float *res = out.contents;
    CHECK(res[0] == 0.0f && res[1] == 1.0f, "in-flight draw keeps its encoded sampler while the following draw uses the replacement");
    defer_drain();
    CHECK(weak_clamp == nil && weak_border == nil && weak_twin == nil, "retired sampler states are released after the GPU fence completes");

    // Pool finalization while a submission is open must also defer-release live sampler states.
    NVNsamplerPool tmp_sp = {0};
    CHECK(h_nvnSamplerPoolInitialize(&tmp_sp, NULL, 0, 256), "temporary sampler pool initializes");
    int tmp_sid = nvn_dpool_base(&tmp_sp, 0) + 7;
    h_nvnSamplerPoolRegisterSampler(&tmp_sp, 7, &s_clamp);
    __weak id<MTLSamplerState> weak_fin = nil;
    mtl_sub_begin();
    @autoreleasepool {
        os_unfair_lock_lock(&g_rmu);
        weak_fin = samp_by_id(tmp_sid);
        os_unfair_lock_unlock(&g_rmu);
    }
    h_nvnSamplerPoolFinalize(&tmp_sp);
    CHECK(weak_fin != nil, "sampler pool finalize defers releasing a live sampler while a submission is open");
    CHECK(mtl_wait(mtl_sub_commit(), 5000000000ull) && !mtl_last_commit_error(), "pool-finalize submission completes");
    defer_drain();
    CHECK(weak_fin == nil, "finalized sampler state is released once the submission finishes");

    res_remove(tex); res_remove(out); res_remove(idx_buf);
    h_nvnSamplerFinalize(&s_border); h_nvnSamplerFinalize(&s_clamp); h_nvnSamplerFinalize(&s_repeat);
}

static void many_pools(const tex_t *texture) {
    NVNtexturePool tp[20]; NVNsamplerPool sp[20];
    NVNsamplerBuilder builder = {0};
    h_nvnSamplerBuilderSetDefaults(&builder);
    int tb[20], sb[20];
    for (int i = 0; i < 20; i++) {
        if (!h_nvnTexturePoolInitialize(&tp[i], NULL, 0, 264) ||
            !h_nvnSamplerPoolInitialize(&sp[i], NULL, 0, 264)) {
            CHECK(0, "twenty pools of each kind initialize");
            return;
        }
        tb[i] = nvn_dpool_base(&tp[i], 1);
        sb[i] = nvn_dpool_base(&sp[i], 0);
        CHECK(!i || (tb[i] >= tb[i-1] + 264 && sb[i] >= sb[i-1] + 264), "live ranges are disjoint");
    }
    h_nvnTexturePoolRegisterImage(&tp[17], 263, (const NVNtexture *)texture, NULL);
    h_nvnSamplerPoolRegisterSamplerBuilder(&sp[17], 263, &builder);
    CHECK(g_treg[tb[17] + 263].ok && g_sreg_ok[sb[17] + 263], "each pool receives its own registrations");
    h_nvnTexturePoolFinalize(&tp[17]);
    h_nvnSamplerPoolFinalize(&sp[17]);
    CHECK(h_nvnTexturePoolInitialize(&tp[17], NULL, 0, 264) &&
          h_nvnSamplerPoolInitialize(&sp[17], NULL, 0, 264), "a second lifetime can reuse the pool objects");
    CHECK(nvn_dpool_base(&tp[17], 1) == tb[17] && nvn_dpool_base(&sp[17], 0) == sb[17], "the freed ranges are reused");
    CHECK(!g_treg[tb[17] + 263].ok && !g_sreg_ok[sb[17] + 263], "reused ranges start empty");
    for (int i = 0; i < 20; i++) {
        h_nvnTexturePoolFinalize(&tp[i]);
        h_nvnSamplerPoolFinalize(&sp[i]);
    }
}

static void full_size_pool(const tex_t *texture) {
    dpool_table saved_tpb = g_tpb, saved_spb = g_spb;
    int saved_tpool_n = g_tpool_n, saved_spool_n = g_spool_n;
    g_tpb = (dpool_table){0}; g_spb = (dpool_table){0};
    mtl_reg_tex(256, NULL, NULL); mtl_reg_tex(257, NULL, NULL);

    NVNtexturePool tp; memset(&tp, 0xa5, sizeof tp);
    CHECK(h_nvnTexturePoolInitialize(&tp, NULL, 0, 1 << 20), "a texture pool of the device's maximum size initializes");
    CHECK(h_nvnTexturePoolGetSize(&tp) == (1 << 20) && nvn_dpool_base(&tp, 1) == 0, "a full-size texture pool keeps its exact size at base 0");
    h_nvnTexturePoolRegisterTexture(&tp, 256, (const NVNtexture *)texture, NULL);
    h_nvnTexturePoolRegisterTexture(&tp, (1 << 20) - 1, (const NVNtexture *)texture, NULL);
    CHECK(256 < g_ntreg && g_treg[256].ok && (1 << 20) - 1 < g_ntreg && g_treg[(1 << 20) - 1].ok, "full-size texture pool accepts registrations through 0xfffff");
    os_unfair_lock_lock(&g_rmu);
    void *top_view = tex_by_id_ref((1 << 20) - 1);
    os_unfair_lock_unlock(&g_rmu);
    CHECK(top_view != NULL, "slot 0xfffff in a full-size texture pool resolves instead of reading as out-of-pool");
    h_nvnTexturePoolRegisterTexture(&tp, -1, (const NVNtexture *)texture, NULL);
    h_nvnTexturePoolRegisterTexture(&tp, 1 << 20, (const NVNtexture *)texture, NULL);
    CHECK((1 << 20) < g_ntreg && !g_treg[1 << 20].ok, "out-of-range texture registrations are dropped");

    NVNtexturePool full; memset(&full, 0xa5, sizeof full);
    CHECK(!h_nvnTexturePoolInitialize(&full, NULL, 0, 256), "a second texture pool while 2^20 is live is refused");
    CHECK(h_nvnTexturePoolGetSize(&full) == 0 && nvn_dpool_base(&full, 1) == 0, "a table-full refused pool is written empty");
    h_nvnTexturePoolRegisterTexture(&full, 257, (const NVNtexture *)texture, NULL);
    h_nvnTexturePoolRegisterImage(&full, 257, (const NVNtexture *)texture, NULL);
    CHECK(!g_treg[257].ok, "texture and image registrations into a table-full refused pool are dropped");
    h_nvnTexturePoolFinalize(&full);

    h_nvnTexturePoolFinalize(&tp);
    CHECK(!g_treg[256].ok && !g_treg[(1 << 20) - 1].ok, "finalizing a full-size pool clears its registrations including 0xfffff");
    CHECK(h_nvnTexturePoolInitialize(&tp, NULL, 0, 1 << 20) && nvn_dpool_base(&tp, 1) == 0, "a finalized full-size pool range can be reused");
    h_nvnTexturePoolFinalize(&tp);

    NVNtexturePool bad; memset(&bad, 0xa5, sizeof bad);
    CHECK(!h_nvnTexturePoolInitialize(&bad, NULL, 0, (1 << 20) + 1), "a texture pool past the maximum is refused");
    CHECK(h_nvnTexturePoolGetSize(&bad) == 0 && nvn_dpool_base(&bad, 1) == 0, "an oversized refused pool is written empty");
    h_nvnTexturePoolRegisterTexture(&bad, 256, (const NVNtexture *)texture, NULL);
    h_nvnTexturePoolRegisterImage(&bad, 256, (const NVNtexture *)texture, NULL);
    CHECK(!g_treg[256].ok, "texture and image registrations into an oversized refused pool are dropped");
    h_nvnTexturePoolFinalize(&bad);

    free(g_tpb.ranges); g_tpb = (dpool_table){0};
    NVNtexturePool p0, p1; memset(&p0, 0xa5, sizeof p0); memset(&p1, 0xa5, sizeof p1);
    CHECK(h_nvnTexturePoolInitialize(&p0, NULL, 0, 256), "first multi-pool initializes");
    CHECK(!h_nvnTexturePoolInitialize(&p1, NULL, 0, (1 << 20) - 256), "a non-zero-base texture pool reaching 0xfffff is refused");
    CHECK(h_nvnTexturePoolGetSize(&p1) == 0 && nvn_dpool_base(&p1, 1) == 0, "refused multi-pool is written empty");
    CHECK(h_nvnTexturePoolInitialize(&p1, NULL, 0, (1 << 20) - 257), "a non-zero-base texture pool stopping before 0xfffff initializes");
    h_nvnTexturePoolFinalize(&p1);
    memset(&p1, 0xa5, sizeof p1);
    CHECK(!h_nvnTexturePoolInitialize(&p1, NULL, 0, (1 << 20) - 256), "reusing a non-zero-base range still keeps 0xfffff outside the table");
    h_nvnTexturePoolFinalize(&p0);

    mtl_reg_samp(256, NULL);
    NVNsamplerBuilder sb = {0}; h_nvnSamplerBuilderSetDefaults(&sb);
    NVNsampler s = {0}; h_nvnSamplerInitialize(&s, &sb);
    NVNsamplerPool bad_sp; memset(&bad_sp, 0xa5, sizeof bad_sp);
    CHECK(!h_nvnSamplerPoolInitialize(&bad_sp, NULL, 0, 1 << 20), "a sampler pool at 2^20 is refused");
    CHECK(h_nvnSamplerPoolGetSize(&bad_sp) == 0 && nvn_dpool_base(&bad_sp, 0) == 0, "a refused sampler pool is written empty");
    h_nvnSamplerPoolRegisterSampler(&bad_sp, 256, &s);
    h_nvnSamplerPoolRegisterSamplerBuilder(&bad_sp, 256, &sb);
    CHECK(256 >= g_nsreg || !g_sreg_ok[256], "sampler registrations into a refused pool are dropped");
    NVNsamplerPool ok_sp; memset(&ok_sp, 0xa5, sizeof ok_sp);
    CHECK(h_nvnSamplerPoolInitialize(&ok_sp, NULL, 0, 256), "a valid sampler pool initializes");
    h_nvnSamplerPoolRegisterSampler(&ok_sp, 256, &s);
    h_nvnSamplerPoolRegisterSamplerBuilder(&ok_sp, 256, &sb);
    CHECK(256 >= g_nsreg || !g_sreg_ok[256], "out-of-range sampler registrations are dropped");
    h_nvnSamplerPoolFinalize(&ok_sp);
    h_nvnSamplerFinalize(&s);

    free(g_tpb.ranges); g_tpb = saved_tpb;
    free(g_spb.ranges); g_spb = saved_spb;
    mtl_set_tex_pool_n(saved_tpool_n);
    mtl_set_samp_pool_n(saved_spool_n);
}

int main(void) { @autoreleasepool {
    alarm(30); mtl_init();
    NVNtexturePool tp[2]; NVNsamplerPool sp[2];
    for (int i = 0; i < 2; i++) { h_nvnTexturePoolInitialize(&tp[i], NULL, 0, 256); h_nvnSamplerPoolInitialize(&sp[i], NULL, 0, 256); }
    NVNcommandBuffer cb; h_nvnCommandBufferInitialize(&cb, NULL);
    h_nvnCommandBufferBeginRecording(&cb);
    h_nvnCommandBufferBindImage(&cb, NVN_SHADER_STAGE_COMPUTE, 0, 3);
    h_nvnCommandBufferBindTexture(&cb, NVN_SHADER_STAGE_FRAGMENT, 0, 5u << 20 | 3u);
    NVNseparateSamplerHandle sam = {.value = 5u << 20}; h_nvnCommandBufferBindSeparateSamplers(&cb, NVN_SHADER_STAGE_FRAGMENT, 0, 1, &sam);
    uint64_t deferred = 5u << 20 | 3u; h_nvnCommandBufferBindTexturesDeferred(&cb, NVN_SHADER_STAGE_VERTEX, 0, 1, &deferred);
    NVNcommandHandle h = h_nvnCommandBufferEndRecording(&cb); deferred = 6u << 20 | 4u;
    state_reset(); p_set_pool pt = {.pool = (dpool_t *)&tp[1]}, ps = {.pool = (dpool_t *)&sp[1]};
    state_op(OP_SET_TEX_POOL, &pt); state_op(OP_SET_SAMP_POOL, &ps); apply(h);
    CHECK(S.img[5][0] == 3 && S.tex[1][0] == (5u << 20 | 3u), "binding state retains hardware indices");
    CHECK((bound_img(5, 0) & 0xfffff) == 259 && bound_tex(1, 0) == (261u << 20 | 259u), "a list inherits the execution pools");
    CHECK(bound_tex(0, 0) == (262u << 20 | 260u), "deferred handles read their new value in the inherited pools");
    nvn_rbind samp = {.kind = NVN_RB_SAMP, .reg = 0}; CHECK(bind_sid(1, &samp) == 261, "separate samplers use the execution pool");
    samp = (nvn_rbind){.kind = NVN_RB_SAMPI, .reg = 5}; CHECK(bind_sid(1, &samp) == 261, "constant sampler IDs use the execution pool");
    pt.pool = (dpool_t *)&tp[0]; ps.pool = (dpool_t *)&sp[0]; state_op(OP_SET_TEX_POOL, &pt); state_op(OP_SET_SAMP_POOL, &ps);
    CHECK(bound_tex(1, 0) == (5u << 20 | 3u) && (bound_img(5, 0) & 0xfffff) == 3, "changing pools resolves existing bindings again");
    CHECK(bound_handle(0) == 0 && bound_handle(0x100000003ull) == 3, "zero remains unbound and the GPU ignores the upper handle word");
    uint8_t *images = mmap(NULL, 65536, PROT_READ | PROT_WRITE, MAP_ANON | MAP_PRIVATE, -1, 0);
    CHECK(images != MAP_FAILED, "distinct image storage allocated"); if (images == MAP_FAILED) return 1; memset(images, 0, 65536); mtl_pool_add(images, 65536);
    tex_t tex[2];
    for (int i = 0; i < 2; i++) { tex[i] = (tex_t){.magic = MAGIC('T','E','X',0), .serial = nvn_new_serial(), .mem = images + i * 16384, .off = i * 16384};
        tex[i].d = (nvn_texdesc){.target = NVN_TEXTURE_TARGET_3D, .format = NVN_FORMAT_RGBA8, .flags = NVN_TEXTURE_FLAGS_IMAGE, .width = 4, .height = 4, .depth = 4, .levels = 1, .samples = 1};
        nvn_tex_layout(&tex[i].d, &tex[i].L); mtl_tex_init(&tex[i]); mtl_reg_image(3 + 256 * i, &tex[i], NULL); }
    NSError *error = nil; id<MTLLibrary> lib = [g_dev newLibraryWithSource:@"#include <metal_stdlib>\nusing namespace metal;\nstruct A { texture3d<float,access::write> t [[id(0)]]; };\nkernel void k(constant A&a [[buffer(0)]],constant float&v [[buffer(1)]]) { a.t.write(float4(v),uint3(0)); }" options:nil error:&error];
    CHECK(lib != nil, "image kernel compiles"); if (!lib) return 1;
    NvShader *sh = [NvShader new]; sh->stage = 5; strcpy(sh->key, "0123456789abcdef_b"); sh->fn = [lib newFunctionWithName:@"k"]; sh->ae = [sh->fn newArgumentEncoderWithBufferIndex:0]; sh->arg_len = sh->ae.encodedLength;
    char message[256]; CHECK(!nvn_refl_from_json(@{@"route":@"B", @"bindings":@[@{@"kind":@"img", @"reg":@0, @"arg_id":@0, @"msl_type":@"texture3d<float, access::write>"}]}, &sh->rf, message, sizeof message), "production image reflection converts");
    id<MTLComputePipelineState> pipeline = [g_dev newComputePipelineStateWithFunction:sh->fn error:&error]; CHECK(pipeline != nil, "image pipeline compiles"); if (!pipeline) return 1;
    NvProg *program = [NvProg new]; program->sh[5] = sh;
    id<MTLBuffer> values = [g_dev newBufferWithLength:256 options:MTLResourceStorageModeShared]; ((float *)values.contents)[0] = 0.25f; ((float *)values.contents)[1] = 0.75f; res_add(values);
    mtl_sub_begin();
    for (int i = 0; i < 2; i++) { pt.pool = (dpool_t *)&tp[i]; state_op(OP_SET_TEX_POOL, &pt);
        image_prepare(program, 0x20); encode_args(nil, sh, 5, 0);
        id<MTL4ComputeCommandEncoder> en = dispatch_enc(); enc_c_pso(en, pipeline); CHECK(encode_args(en, sh, 5, 0), "production image binding encodes");
        enc_c_args(en, values.gpuAddress + 4 * i, 1); enc_c_dispatch(en, MTLSizeMake(1,1,1), MTLSizeMake(1,1,1)); }
    CHECK(mtl_wait(mtl_sub_commit(), 5000000000ull) && !mtl_last_commit_error(), "image dispatches complete");
    unsigned a = pixel(&tex[0]), b = pixel(&tex[1]);
    if (a != 64 || b != 191) fprintf(stderr, "image pixels: %u, %u\n", a, b);
    CHECK(a == 64 && b == 191, "the same image slot writes distinct 3D images after a pool change");
    sampler_lifetime(&sp[0]);
    many_pools(&tex[0]);
    full_size_pool(&tex[0]);
    mtl_pool_del(images); h_nvnCommandBufferFinalize(&cb); printf("t_descriptor_pools: %d checks, %d failed\n", checks, failed); return failed != 0;
} }
