// NVN2 task / mesh shaders as Metal object / mesh functions, drawn through draw_() with the pixel stage alone.
// A mesh draw has no fallback while its pipeline compiles (docs/reference/shaders.md, Native mesh pipelines compiled at their first draw).
static struct { int on, miss; NvShader *ts, *ms; uint32_t first, count; uint64_t ind, ind_rec; } g_mtk;   // ind: indirect threadgroups (mdx_mask), ind_rec: the {count, first} record
static NvProg *g_mtk_raster;   // during a task / mesh draw: its pixel stage alone
static int mtk_drawing(void) { return g_mtk.on; }
static void draw_(const p_draw *dw, const p_draw_idx *di);
static uint64_t g_mtk_n, g_mtk_wait;
static nvn_hmap g_pso_mtk = {.klen = sizeof(pso_key)};   // submit thread only; prewarm workers only build (mtk_build)
// Metal requires a fragment function in a mesh pipeline; a program with no pixel shader draws depth only.
static id<MTLFunction> mtk_nop_fragment(void) {
    static id<MTLFunction> fn;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        NSError *e = nil;
        id<MTLLibrary> l = dev_lib(@"fragment void dm_mesh_nop() {}", &e);
        fn = fn4_note([l newFunctionWithName:@"dm_mesh_nop"], l, @"dm_mesh_nop", nil);
        if (!fn) MLOG("[RED] the empty fragment function did not compile: %s", e.localizedDescription.UTF8String);
    });
    return fn;
}
// Depth / stencil formats left out: a Metal 4 pipeline serves any.
static MTL4MeshRenderPipelineDescriptor *mtk_desc4(MTLRenderPipelineDescriptor *d, NvShader *ts, NvShader *ms, id<MTLFunction> ff, int moff, int foff) {
    MTL4FunctionDescriptor *mf = fn4_of_b(ms->fn, moff), *of = ts ? fn4_of_b(ts->fn, moff) : fn4_of(ms->mesh_obj), *f4 = fn4_of_b(ff, foff);
    if (!mf || !of || !f4) return nil;
    MTL4MeshRenderPipelineDescriptor *m = [MTL4MeshRenderPipelineDescriptor new];
    m.meshFunctionDescriptor = mf; m.fragmentFunctionDescriptor = f4; m.maxTotalThreadsPerMeshThreadgroup = ms->mesh_threads;
    m.objectFunctionDescriptor = of; m.payloadMemoryLength = ts ? (ts->mesh_payload + 15u) & ~15u : 16;
    m.maxTotalThreadsPerObjectThreadgroup = ts ? ts->mesh_threads : 1;   // no task: one thread a block, which writes the block's first workgroup
    m.rasterSampleCount = d.rasterSampleCount; m.alphaToCoverageState = d.alphaToCoverageEnabled ? MTL4AlphaToCoverageStateEnabled : MTL4AlphaToCoverageStateDisabled;
    for (int i = 0; i < 8; i++) pso_col4(m.colorAttachments[i], d.colorAttachments[i]);
    return m;
}
static id<MTLRenderPipelineState> mtk_build(const pso_key *k, NvShader *ts, NvShader *ms, NvShader *fs, NSError **error, int *archived) {
    if (archived) *archived = 0;
    if (!k || !ms || !ms->fn || (!ts && !ms->mesh_obj)) return nil;
    MTLRenderPipelineDescriptor *d = pso_desc(k, nil, fs, nil, 0);
    if (!pso_desc_formats_valid(d, NULL, NULL)) return nil;
    id<MTLFunction> ff = d.fragmentFunction ?: mtk_nop_fragment();
    int pm = (ts && ts->has_pmark) || ms->has_pmark || (fs && fs->has_pmark);
    int mark_off = pm && !(k->early_read_only & PSO_MARK_ON) ? FN_OFF_MARK : 0;
    int moff = (k->border ? 0 : FN_OFF_BORDER) | mark_off;
    int foff = pso_off(k, fs, 0) | mark_off;
    pso4_init();
    MTL4MeshRenderPipelineDescriptor *m4 = g_comp4 ? mtk_desc4(d, ts, ms, ff, moff, foff) : nil;
    if (m4) {
        int from_run = 0;
        id<MTLRenderPipelineState> ps = arch_lookup(m4, 0, &from_run);
        if (ps) {
            g_mtk_arch++; if (archived) *archived = 1;
            if (from_run && g_compact_enabled && atomic_load(&g_warm_running)) arch_harvest(m4, 1);
            return ps;
        }
        if (g_pre_tool) {   // as cps_new_b
            ps = arch_capture(m4, error, 0, NULL);
            if (ps) g_mtk_built++;
            return ps;
        }
    }
    MTLMeshRenderPipelineDescriptor *m = [MTLMeshRenderPipelineDescriptor new];
    m.meshFunction = fn_dev_b(ms->fn, moff); m.fragmentFunction = fn_dev_b(ff, foff); m.maxTotalThreadsPerMeshThreadgroup = ms->mesh_threads;
    m.objectFunction = ts ? fn_dev_b(ts->fn, moff) : fn_dev(ms->mesh_obj); m.payloadMemoryLength = ts ? (ts->mesh_payload + 15u) & ~15u : 16;
    m.maxTotalThreadsPerObjectThreadgroup = ts ? ts->mesh_threads : 1;
    m.rasterSampleCount = d.rasterSampleCount; m.alphaToCoverageEnabled = d.alphaToCoverageEnabled;
    for (int i = 0; i < 8; i++) m.colorAttachments[i] = d.colorAttachments[i];
    m.depthAttachmentPixelFormat = d.depthAttachmentPixelFormat; m.stencilAttachmentPixelFormat = d.stencilAttachmentPixelFormat;
    id<MTLRenderPipelineState> ps = dev_mps(m, error);
    if (ps && m4) {
        g_mtk_built++;
        arch_harvest(m4, 0);
    } else if (ps) g_mtk_dev++;
    return ps;
}
static void mtk_bind_key(pso_key *k, NvShader *ts, NvShader *ms, NvShader *fs) {
    k->vs = (__bridge void *)ms; k->fs = (__bridge void *)fs;
    k->fsfn = (__bridge void *)(ts ? ts->fn : ms ? ms->fn : nil);   // the task / mesh function, not a fragment
}
static void mtk_claim(pso_key *k, NvShader *ts, NvShader *ms, NvShader *fs, id<MTLRenderPipelineState> ps) {
    if (!ms || !ms->fn || !ps) return;
    mtk_bind_key(k, ts, ms, fs);
    id current = hm_get_id(&g_pso_mtk, k);
    if (!current || current == NSNull.null) hm_put_id(&g_pso_mtk, k, ps);
}
static id<MTLRenderPipelineState> mtk_pso(NvProg *raster) {
    if (!raster || !g_mtk.ms || !g_mtk.ms->fn) return nil;
    NvShader *ts = g_mtk.ts, *ms = g_mtk.ms, *fs = raster->sh[1];
    pso_key k; pso_key_fill(&k, ms, fs, g_pass.cfmt, g_pass.dfmt, g_pass.sfmt, g_pass.samples, 0);
    if (ts && ts->has_pmark && !pool_mark_off_now()) k.early_read_only |= PSO_MARK_ON;
    k.border |= border_need(ts, 3);
    memset(k.attr, 0, sizeof k.attr); memset(k.attr_hi, 0, sizeof k.attr_hi); memset(k.stream, 0, sizeof k.stream);
    mtk_bind_key(&k, ts, ms, fs);
    id ps = hm_get_id(&g_pso_mtk, &k);
    if (ps) return ps == NSNull.null ? nil : ps;
    NSError *error = nil; uint64_t start = bp_now(); int archived = 0;
    ps = mtk_build(&k, ts, ms, fs, &error, &archived);
    uint64_t elapsed = bp_now() - start;
    g_bp_pso_n++; g_bp_pso_ns += elapsed;
    const char *task = ts ? ts->key : "-";
    if (!ps) {
        MLOG("[RED] task / mesh pipeline failed: task %s mesh %s fragment %s: %s", task, ms->key, fs ? fs->key : "-",
             error ? error.localizedDescription.UTF8String : "invalid depth/stencil formats");
        hm_put_id(&g_pso_mtk, &k, NSNull.null); return nil;
    }
    hm_put_id(&g_pso_mtk, &k, ps);
    k.fsfn = NULL;   // saved in its own column of the key
    pso_skey sk; char hex[sizeof sk * 2 + 1];
    pso_skey_from(&k, ms, fs, 0, NULL, &sk); pso_skey_hex(&sk, hex);
    pso_record("M\t%s\t%s\n", task, hex); pso_user_record("M\t%s\t%s\n", task, hex);
    MLOG("task / mesh pipeline: task %s mesh %s fragment %s, %.1f ms%s required at frame %llu", task, ms->key, fs ? fs->key : "-",
         elapsed / 1e6, archived ? " (from the pipeline archive)" : "", (unsigned long long)atomic_load(&g_cur_frame));
    return ps;
}
// Scratch for mesh shaders whose stage array spills to a device slice (docs/reference/shaders.md, Mesh stage memory of 6 KB and more in a device slice).
// Slices must outnumber the groups the GPU runs at once; a group zeroes its own slice, so nothing clears the pool between draws.
static uint32_t *mesh_scratch(uint64_t *gpu) {
    static uint64_t addr;
    static uint32_t *head;
    static __strong id<MTLBuffer> buf;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        unsigned cores = gpu_cores(), want = cores ? cores * 96 * 2 : 8192, n = 1024;
        while (n < want && n < DMSH_MESH_SCRATCH_SLICES) n <<= 1;
        buf = [g_dev newBufferWithLength:DMSH_MESH_SCRATCH_HEAD + (size_t)n * DMSH_MESH_SCRATCH_STRIDE options:MTLResourceStorageModeShared];
        if (!buf) MDIE("failed to create the mesh scratch buffer (%u slices)", n);
        head = buf.contents;
        head[DMSH_MESH_SCRATCH_MASK] = n - 1; head[DMSH_MESH_SCRATCH_DONE] = (uint32_t)atomic_load(&g_done);
        res_add(buf); res_commit(); addr = buf.gpuAddress;
        atomic_store(&g_mesh_scr, head);
        MLOG("mesh scratch: %u slices of %u bytes for the mesh shaders whose stage memory is a device slice (%u GPU cores%s)", n, DMSH_MESH_SCRATCH_STRIDE, cores, cores ? "" : ", not read");
    });
    *gpu = addr;
    return head;
}
// Groups claim slices tagged with the fence of the submission being encoded, so no tag a running group holds is DONE; a tag is never 0 (free).
static void mesh_scratch_bind(id<MTL4RenderCommandEncoder> en) {
    uint64_t gpu; uint32_t *head = mesh_scratch(&gpu);
    uint64_t f = atomic_load(&g_sub_open); if (!f) f = atomic_load(&g_fence) + 1;
    __atomic_store_n(head + DMSH_MESH_SCRATCH_TAG, (uint32_t)f ? (uint32_t)f : 1u, __ATOMIC_RELAXED);
    uint32_t over = __atomic_load_n(head + DMSH_MESH_SCRATCH_OVER, __ATOMIC_RELAXED);
    if (over) RED_ONCE(173, "mesh scratch: %u mesh groups found none of the %u slices free and drew nothing (dmsh_abi.h DMSH_MESH_SCRATCH_*: the GPU ran more groups at once than the pool was sized for)", over, head[DMSH_MESH_SCRATCH_MASK] + 1);
    enc_r_vbuf(en, DMSH_MESH_SCRATCH_SLOT, gpu);
}
// 0: binding the task or mesh stage ended the pass (a texture upgrade), nothing drawn
static int mtk_encode(id<MTL4RenderCommandEncoder> en) {
    NvShader *ts = g_mtk.ts, *ms = g_mtk.ms;
    [en setArgumentTable:g_vt atStages:MTLRenderStageMesh];
    if (ms->rf.mesh_spill) mesh_scratch_bind(en);
    uint64_t draw_gpu = g_mtk.ind_rec;
    if (!g_mtk.ind) {
        id<MTLBuffer> b;
        size_t o = arena_alloc(16, &b);
        uint32_t rec[2] = {g_mtk.count, g_mtk.first};
        memcpy((uint8_t *)b.contents + o, rec, 8);
        draw_gpu = b.gpuAddress + o;
    }
    [en setArgumentTable:g_ot atStages:MTLRenderStageObject];
    if (ts) encode_args(en, ts, 3, 0);
    if (g_enc != en) return 0;
    za_check(draw_gpu, "object table slot", DMSH_MESH_DRAW_SLOT);
    if (rec_on()) rec_table_op(RO_T_ADDR, g_ot, draw_gpu, DMSH_MESH_DRAW_SLOT);
    else [g_ot setAddress:draw_gpu atIndex:DMSH_MESH_DRAW_SLOT];
    encode_args(en, ms, 4, 1);
    if (g_enc != en) return 0;
    // no task: object threadgroups are blocks of DMSH_MESH_GRID workgroups
    MTLSize to = MTLSizeMake(ts ? ts->mesh_threads : 1, 1, 1), tm = MTLSizeMake(ms->mesh_threads, 1, 1);
    if (g_mtk.ind) {
        za_check(g_mtk.ind, "indirect mesh draw record", -1);
        [en drawMeshThreadgroupsWithIndirectBuffer:g_mtk.ind + (ts ? 0 : 16) threadsPerObjectThreadgroup:to threadsPerMeshThreadgroup:tm];
    } else [en drawMeshThreadgroups:MTLSizeMake(ts ? g_mtk.count : (g_mtk.count + DMSH_MESH_GRID - 1) / DMSH_MESH_GRID, 1, 1) threadsPerObjectThreadgroup:to threadsPerMeshThreadgroup:tm];
    return 1;
}
// NVN's indirect record is {count, first}, Metal's {x, y, z}: mdx_run converts it on the GPU before the pass (a CPU read would wait for the GPU).
static void mesh_tasks_draw(const p_draw *dw) {
    if (!S.prog || (!dw->ind && dw->count <= 0)) return;
    static int skip = -1;
    if (skip < 0) {
        const char *e = getenv("DM_NVN_SKIP_MESH");
        skip = e && atoi(e);
        if (skip) MLOG("DM_NVN_SKIP_MESH: task / mesh draws dropped (diagnostic; the picture is wrong)");
    }
    if (skip) return;
    __unsafe_unretained NvProg *pr = prog_get(S.prog);
    if (skip_fs_draw(pr)) return;
    NvShader *ts = pr ? pr->sh[3] : nil, *ms = pr ? pr->sh[4] : nil;
    if (ts && ts->mesh_kind != 1) ts = nil;
    if (!ms || ms->mesh_kind != 2 || !ms->fn || (ts ? !ts->fn : !ms->mesh_notask || !ms->mesh_obj)) {
        RED_ONCE(150, "DrawMeshTasks without its task and mesh shaders (task %s mesh %s): draw skipped", ts ? ts->key : "-", ms ? ms->key : "-");
        return;
    }
    image_prepare(pr, 1u << 3 | 1u << 4);
    if (g_nubd && (g_enc || ubd_lazy()) && ((ts && ubd_conflict_sh(ts, 3)) || ubd_conflict_sh(ms, 4))) { g_ubd_conflicts++; rp_end(); ubd_land(); }
    NvProg *raster = pr->mesh_raster;
    if (!raster || raster->sh[1] != pr->sh[1] || raster->sh[0]) {
        raster = [NvProg new];
        raster->sh[1] = pr->sh[1];
        pr->mesh_raster = raster;
    }
    uint64_t ind = 0, ind_rec = 0;
    if (dw->ind) {
        pass_ind_check(dw->ind, 8, 0);
        void *mb;
        uint64_t mo;
        if (!mdx_find(dw->ind, dw->ind, &ind)) { mdx_run(dw, NULL); if (!mdx_find(dw->ind, dw->ind, &ind)) ind = 0; }
        if (!ind || !mtl_gpu_addr(dw->ind, 8, &mb, &mo, &ind_rec)) { RED_ONCE(154, "DrawMeshTasksIndirect record at %#llx is in no memory pool: draw skipped", (unsigned long long)dw->ind); return; }
    }
    PD("m %llu mesh tasks task=%s mesh=%s fs=%s first=%d count=%d indirect=%#llx", g_stat_pass + !g_enc, ts ? ts->key : "-", ms->key, pr->sh[1] ? pr->sh[1]->key : "-", dw->first, dw->count, (unsigned long long)dw->ind);   // the draw_ below is a stand-in triangle
    g_mtk.on = 1; g_mtk.miss = 0; g_mtk.ts = ts; g_mtk.ms = ms; g_mtk.first = (uint32_t)dw->first; g_mtk.count = (uint32_t)dw->count;
    g_mtk.ind = ind; g_mtk.ind_rec = ind_rec;
    g_mtk_raster = raster;
    p_draw triangle = {.prim = 4, .count = 3, .instances = 1};
    draw_(&triangle, NULL);
    g_mtk_raster = nil; g_mtk.on = 0;
    if (g_mtk.miss) { g_mtk_wait++; return; }
    swrite_note(pr);
    if (!g_mtk_n++) MLOG("task / mesh: first draw, task %s mesh %s fragment %s, %u workgroups from %u%s", ts ? ts->key : "-", ms->key, pr->sh[1] ? pr->sh[1]->key : "-", g_mtk.count, g_mtk.first, ind ? " (indirect)" : "");
}
