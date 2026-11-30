// The program a bind records (nvn_owner.m own_prog_record, hle_nvn.c nvnCommandBufferBindProgram): an immutable host copy a serial, in the 24-byte record, so the
// submission never reads the game's NVNprogram (docs/reference/nvn-objects.md, A recorded bind read the program at submit): its page unmapped, its address reused, 5,000
// programs, and one finalized before the submission, rebuilt and dropped again at its last unpin. CPU only: no Metal device is needed, so CI runs it
#define nvn_game_fps nvn_game_fps_mtl_default
#include "../nvn/nvn_mtl.m"
#undef nvn_game_fps
#define g_ft g_ft_hle
#include "../nvn/hle_nvn.c"
#undef g_ft
void *front_metal_layer(void) { return NULL; }
module_t *module_of(const void *p) { (void)p; return NULL; }
module_t *g_mod; int g_nmod;
void svc_thread_dump(void) {}
uint64_t now_ns(void) { return bp_now(); }
static int checks, failed;
#define CHECK(c, label) do { checks++; if (!(c)) { failed++; fprintf(stderr, "FAIL: %s\n", label); } } while (0)

static void *alloc_pages(size_t n) {
    void *p = mmap(NULL, n, PROT_READ | PROT_WRITE, MAP_ANON | MAP_PRIVATE, -1, 0);
    if (p == MAP_FAILED) { perror("mmap"); exit(2); }
    return p;
}
static void unmap_pages(void *p, size_t n) { if (munmap(p, n)) { perror("munmap"); exit(2); } }
// as nvn_queue_submit takes it, without the scheduler
static nq_job *flatten_handle(NVNcommandHandle handle) {
    nq_job *j = calloc(1, sizeof *j);
    if (!j) abort();
    j->objects.klen = 16;
    pthread_mutex_lock(&g_sub_mu);
    nq_flatten(j, (const uint8_t *)(uintptr_t)handle);
    nq_end(j);
    pthread_mutex_unlock(&g_sub_mu);
    return j;
}
static unsigned bound_serials(const nq_job *j, uint64_t *out, unsigned cap) {
    unsigned n = 0;
    for (const nq_node *node = j->first; node; node = node->next) {
        if (node->kind != NQ_COMMANDS || !node->bytes) continue;
        for (size_t off = 0; off < node->length;) {
            op_hdr h; memcpy(&h, node->bytes + off, sizeof h);
            if (h.op == OP_END) break;
            if (h.op == OP_BIND_PROGRAM) {
                const p_bind_program *bp = (const void *)(node->bytes + off + 8);
                if (n < cap) out[n] = bp->prog ? bp->prog->serial : 0;
                n++;
            }
            off += h.size;
        }
    }
    return n;
}
static void job_free(nq_job *j) {
    for (nq_node *n = j->first, *next; n; n = next) { next = n->next; free(n->signals); free(n->bytes); free(n); }
    pthread_mutex_lock(&g_sub_mu);
    nq_job_free(j);
    pthread_mutex_unlock(&g_sub_mu);
}
static void release_serial(uint64_t s) { prog_t r = {.serial = s}; pthread_mutex_lock(&g_sub_mu); mtl_prog_release(&r); pthread_mutex_unlock(&g_sub_mu); }
typedef struct { const prog_t *progs; unsigned count; int ok; } thr_arg;
static void *record_worker(void *arg) {
    thr_arg *t = arg;
    int ok = 1;
    for (unsigned round = 0; round < 4; round++)
        for (unsigned i = 0; i < t->count; i++) {
            const prog_t *h = own_prog_record(&t->progs[i]);
            if (!h || h == &t->progs[i] || h->serial != t->progs[i].serial || h->nstage != t->progs[i].nstage) ok = 0;
        }
    t->ok = ok;
    return NULL;
}

int main(void) { @autoreleasepool {
    setenv("DM_PSO_MANIFEST", "off", 1);   // no prewarm when a program is rebuilt
    size_t page = (size_t)sysconf(_SC_PAGESIZE);
    NVNcommandBuffer cb;
    CHECK(h_nvnCommandBufferInitialize(&cb, NULL), "command buffer initializes");
    static uint8_t cmd_mem[256u << 10] __attribute__((aligned(16)));
    static uint8_t ctl_mem[64u << 10] __attribute__((aligned(16)));
    pool_t cmd_pool = {.magic = MAGIC('P', 'O', 'O', 'L'), .mem = cmd_mem, .size = sizeof cmd_mem};
    h_nvnCommandBufferAddCommandMemory(&cb, (const NVNmemoryPool *)&cmd_pool, 0, sizeof cmd_mem);
    h_nvnCommandBufferAddControlMemory(&cb, ctl_mem, sizeof ctl_mem);

    // 1. The record stays 24 bytes, and the submission reads no guest memory: the program's page is unmapped before it
    prog_t *pa = alloc_pages(page);
    memset(pa, 0, sizeof *pa);
    pa->magic = MAGIC('P', 'R', 'O', 'G'); pa->nstage = 1; pa->serial = nvn_new_serial();
    uint64_t ser_a = pa->serial;
    NvProg *obj_a = [NvProg new]; serial_put(ser_a, obj_a);
    h_nvnCommandBufferBeginRecording(&cb);
    size_t used0 = h_nvnCommandBufferGetCommandMemoryUsed(&cb);
    h_nvnCommandBufferBindProgram(&cb, (const NVNprogram *)pa, 3);
    size_t used1 = h_nvnCommandBufferGetCommandMemoryUsed(&cb);
    NVNcommandHandle h_a = h_nvnCommandBufferEndRecording(&cb);
    CHECK(used1 - used0 == 24, "OP_BIND_PROGRAM keeps its 24 bytes of command memory");
    unmap_pages(pa, page);
    nq_job *ja = flatten_handle(h_a);
    uint64_t got[4] = {0};
    CHECK(bound_serials(ja, got, 4) == 1 && got[0] == ser_a, "the submission reads the host copy after the program's page is unmapped");
    job_free(ja);
    release_serial(ser_a);

    // 2. One guest address reused for a newer program before the submission, across recordings and inside one
    prog_t *reused = alloc_pages(page);
    NvProg *obj_1 = [NvProg new], *obj_2 = [NvProg new];
    memset(reused, 0, sizeof *reused);
    reused->magic = MAGIC('P', 'R', 'O', 'G'); reused->nstage = 1; reused->serial = nvn_new_serial();
    uint64_t ser_1 = reused->serial; serial_put(ser_1, obj_1);
    h_nvnCommandBufferBeginRecording(&cb);
    h_nvnCommandBufferBindProgram(&cb, (const NVNprogram *)reused, 3);
    NVNcommandHandle h_first = h_nvnCommandBufferEndRecording(&cb);
    h_nvnCommandBufferBeginRecording(&cb);
    h_nvnCommandBufferBindProgram(&cb, (const NVNprogram *)reused, 3);
    reused->serial = nvn_new_serial();
    uint64_t ser_2 = reused->serial; serial_put(ser_2, obj_2);
    h_nvnCommandBufferBindProgram(&cb, (const NVNprogram *)reused, 3);
    NVNcommandHandle h_both = h_nvnCommandBufferEndRecording(&cb);
    unmap_pages(reused, page);
    nq_job *j1 = flatten_handle(h_first);
    uint64_t got1[2] = {0};
    CHECK(bound_serials(j1, got1, 2) == 1 && got1[0] == ser_1, "an earlier recording keeps its program after the address is reused");
    job_free(j1);
    nq_job *j2 = flatten_handle(h_both);
    uint64_t got2[4] = {0};
    CHECK(bound_serials(j2, got2, 4) == 2 && got2[0] == ser_1 && got2[1] == ser_2, "one recording binding two programs at one address keeps both");
    job_free(j2);
    release_serial(ser_1); release_serial(ser_2);

    // 3. More programs bound before the submission than the cache has slots: none is lost
    enum { MANY = 5000 };
    size_t many_bytes = ((size_t)MANY * sizeof(prog_t) + page - 1) & ~(page - 1);
    prog_t *many = alloc_pages(many_bytes);
    uint64_t *many_ser = calloc(MANY, sizeof *many_ser);
    NvProg *shared_obj = [NvProg new];
    h_nvnCommandBufferBeginRecording(&cb);
    for (unsigned i = 0; i < MANY; i++) {
        memset(&many[i], 0, sizeof many[i]);
        many[i].magic = MAGIC('P', 'R', 'O', 'G'); many[i].nstage = 1; many[i].serial = nvn_new_serial();
        many_ser[i] = many[i].serial;
        serial_put(many_ser[i], shared_obj);
        h_nvnCommandBufferBindProgram(&cb, (const NVNprogram *)&many[i], 3);
    }
    NVNcommandHandle h_many = h_nvnCommandBufferEndRecording(&cb);
    unmap_pages(many, many_bytes);
    nq_job *jm = flatten_handle(h_many);
    uint64_t *got_many = calloc(MANY, sizeof *got_many);
    int all_match = bound_serials(jm, got_many, MANY) == MANY;
    for (unsigned i = 0; i < MANY && all_match; i++) if (got_many[i] != many_ser[i]) all_match = 0;
    CHECK(all_match, "5,000 programs bound before the submission each keep their serial");
    job_free(jm);
    for (unsigned i = 0; i < MANY; i++) release_serial(many_ser[i]);
    free(got_many); free(many_ser);

    // 4. Finalized, its page and control section unmapped, before a later submission: rebuilt from the host copy and the stage keys, dropped at the last unpin
    uint8_t *ctl_page = alloc_pages(page), *code_page = alloc_pages(page);
    memset(ctl_page, 0, page); memset(code_page, 0x5a, page);
    uint32_t magic = 0x98761234u, ver = 0xc9u, code_len = 128u;
    memcpy(ctl_page, &magic, 4); memcpy(ctl_page + 4, &ver, 4); memcpy(ctl_page + 0x44, &code_len, 4);
    g_big[g_nbig++] = (big_pool){.lo = (uintptr_t)code_page, .hi = (uintptr_t)code_page + page};   // its code in a known pool: SetShaders keys it and keeps no control copy
    prog_t *pf = alloc_pages(page);
    CHECK(h_nvnProgramInitialize((NVNprogram *)pf, NULL), "program initializes");
    NVNshaderData sd = {.data = (uint64_t)(uintptr_t)code_page, .control = ctl_page};
    CHECK(h_nvnProgramSetShaders((NVNprogram *)pf, 1, &sd), "SetShaders keys the stage and saves its code length");
    uint64_t ser_f = pf->serial;
    uint8_t key[8] = {0};
    CHECK(prog_key(pf, 0, key) && pf->sd[0].control == ctl_page, "the stage is keyed at SetShaders, with the game's control section");
    char hx[17]; for (int i = 0; i < 8; i++) snprintf(hx + 2 * i, 3, "%02x", key[i]);
    g_shmap = [NSMutableDictionary dictionaryWithDictionary:@{@(hx): @"vertex"}];
    if (!g_shcache) g_shcache = [NSMutableDictionary dictionary];
    NvShader *fake_vs = [NvShader new]; fake_vs->stage = 0;
    g_shcache[[@(hx) stringByAppendingString:@"_b"]] = fake_vs;
    h_nvnCommandBufferBeginRecording(&cb);
    h_nvnCommandBufferBindProgram(&cb, (const NVNprogram *)pf, 3);
    NVNcommandHandle h_fin = h_nvnCommandBufferEndRecording(&cb);
    h_nvnProgramFinalize((NVNprogram *)pf);
    CHECK(serial_get(ser_f) == nil, "a Finalize with no submission pending leaves no entry");
    unmap_pages(pf, page); unmap_pages(ctl_page, page);
    for (int rep = 0; rep < 2; rep++) {
        nq_job *jf = flatten_handle(h_fin);
        const prog_t *snap = (const prog_t *)jf->owned->data;
        CHECK(snap && snap->serial == ser_f && prog_code_len(snap, 0) == code_len, "prog_code_len gives the saved length with the control section unmapped");
        pthread_mutex_lock(&g_sub_mu);
        NvProg *rebuilt = prog_get(snap);
        CHECK(rebuilt && rebuilt->sh[0] == fake_vs && serial_get(ser_f) == rebuilt, "the later submission rebuilds the program from the host copy and its keys");
        pthread_mutex_unlock(&g_sub_mu);
        job_free(jf);
        CHECK(serial_get(ser_f) == nil, "its last unpin drops the rebuilt entry");
    }
    g_nbig--;
    unmap_pages(code_page, page);

    // 5. own_prog_record from several threads at once
    enum { NTHR = 4, NCONC = 600 };
    prog_t *conc = calloc(NCONC, sizeof *conc);
    for (unsigned i = 0; i < NCONC; i++) { conc[i].magic = MAGIC('P', 'R', 'O', 'G'); conc[i].nstage = 1; conc[i].serial = nvn_new_serial(); }
    pthread_t thrs[NTHR]; thr_arg args[NTHR];
    for (int t = 0; t < NTHR; t++) { args[t] = (thr_arg){conc, NCONC, 0}; pthread_create(&thrs[t], NULL, record_worker, &args[t]); }
    int conc_ok = 1;
    for (int t = 0; t < NTHR; t++) { pthread_join(thrs[t], NULL); conc_ok &= args[t].ok; }
    CHECK(conc_ok, "own_prog_record from four threads gives each serial its copy");
    free(conc);

    h_nvnCommandBufferFinalize(&cb);
    printf("t_prog_bind_identity: %d checks, %d failed\n", checks, failed);
    return failed != 0;
} }
