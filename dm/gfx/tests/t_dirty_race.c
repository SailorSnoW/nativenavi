// Dirty-page tracking races. Main one: a prep_write landing between nvn_dirty_protect's state store and its mprotect must leave the page writable and dirty.
// t_mprotect stands in for nvn_dirty.c's mprotect and lets the other thread in for 100 ms first, so the order is deterministic.
#include <stdatomic.h>
static void t_before_store(const volatile void *object);
static void t_after_unpin(const volatile void *object);
// Hook at the publication seam: the clock is observed before its value reaches the page generation.
#undef atomic_store
#define atomic_store(object, desired) do { \
    __auto_type object_ = (object); \
    __auto_type desired_ = (desired); \
    t_before_store(object_); \
    __c11_atomic_store(object_, desired_, __ATOMIC_SEQ_CST); \
} while (0)
// and after a reader unpins a slot, where fault_vs_concurrent_protect lets a protect in
#undef atomic_fetch_sub_explicit
#define atomic_fetch_sub_explicit(object, operand, order) ({ \
    __auto_type object_ = (object); \
    __auto_type res_ = __c11_atomic_fetch_sub(object_, (operand), (order)); \
    t_after_unpin(object_); \
    res_; \
})
#define mprotect t_mprotect
#include "../nvn/nvn_dirty.c"
#undef mprotect
int mprotect(void *, size_t, int);
#include <fcntl.h>
#include <errno.h>
#include <stdio.h>

module_t *g_mod;
int g_nmod;
module_t *module_of(const void *p) { (void)p; return NULL; }
void crash_install(void);

static int g_fail;
#define EXPECT(name, want, got) do { \
    long long want_ = (long long)(want), got_ = (long long)(got); \
    printf("%-58s expected %-4lld → got %-4lld %s\n", name, want_, got_, want_ == got_ ? "✓" : "✗"); \
    if (want_ != got_) g_fail++; \
} while (0)

static uint8_t *g_page, *g_shared_write; static _Atomic int g_armed, g_go, g_b_done;
static int g_publish_armed, g_observed_clean;
static uint8_t *g_publish_page;
static const volatile void *g_publish_gen;
static size_t g_publish_len;
static uint64_t g_publish_stamp, g_observed_now;
static const volatile void *g_unpin_pins;
static uint8_t *g_unpin_protect_addr;
static size_t g_unpin_protect_len;
static void t_before_store(const volatile void *object) {
    if (!g_publish_armed || object != g_publish_gen) return;
    g_publish_armed = 0;
    g_observed_now = nvn_dirty_now();
    g_observed_clean = !nvn_dirty_since(g_publish_page, g_publish_len, g_publish_stamp);
}
static void t_after_unpin(const volatile void *object) {
    if (!g_unpin_pins || object != g_unpin_pins) return;
    g_unpin_pins = NULL;
    nvn_dirty_protect(g_unpin_protect_addr, g_unpin_protect_len);
}
static void *thread_b(void *arg) { (void)arg; while (!atomic_load(&g_go)) usleep(200); prep_write(g_page, 16); atomic_store(&g_b_done, 1); return NULL; }
int t_mprotect(void *a, size_t n, int prot) {
    if (prot == PROT_READ && atomic_exchange(&g_armed, 0)) { atomic_store(&g_go, 1); usleep(100000); }   // let B in before A's mprotect lands
    int result = mprotect(a, n, prot);
    if (!result && prot == (PROT_READ | PROT_WRITE) && g_shared_write &&
        (uintptr_t)g_shared_write >= (uintptr_t)a && (uintptr_t)g_shared_write < (uintptr_t)a + n) {
        *g_shared_write = 9; g_shared_write = NULL;
    }
    return result;
}

// A page mid-unprotect (BUSY) must be waited out and protected again; thread C finishes that unprotect 50 ms late.
static _Atomic uint8_t *g_c_state;
static void *thread_c(void *arg) { (void)arg; usleep(50000); atomic_store(g_c_state, PG_NONE); return NULL; }
static void *thread_c_unprotect(void *page) { usleep(50000); mprotect(page, (size_t)getpagesize(), PROT_READ | PROT_WRITE); atomic_store(g_c_state, PG_NONE); return NULL; }
static void busy_protect(size_t pg) {
    uint8_t *page = mmap(NULL, pg, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (page == MAP_FAILED) { perror("mmap"); g_fail++; return; }
    nvn_dirty_add_range(page, pg);
    range_t *r = find_span((uintptr_t)page, 1); uintptr_t i = r ? ((uintptr_t)page - r->base) >> g_shift : 0;
    nvn_dirty_protect(page, pg);
    uint8_t st = PG_PROT;
    if (!r || !atomic_compare_exchange_strong(&r->state[i], &st, PG_BUSY)) { printf("busy page: not protected\n"); g_fail++; return; }
    mprotect(page, pg, PROT_READ | PROT_WRITE);
    atomic_store(&r->gen[i], atomic_fetch_add(&g_now, 1) + 1);
    g_c_state = &r->state[i];
    pthread_t tc; pthread_create(&tc, NULL, thread_c, NULL);
    uint64_t stamp = nvn_dirty_now();
    nvn_dirty_protect(page, pg);
    pthread_join(tc, NULL);
    EXPECT("protect waits out a page being unprotected (state PROT)", PG_PROT, atomic_load(&r->state[i]));
    EXPECT("no write after the stamp yet: clean", 0, nvn_dirty_since(page, 16, stamp));
    page[0] = 7;
    EXPECT("a later write to that page is seen", 1, nvn_dirty_since(page, 16, stamp));
}
// Uploads take their stamp before nvn_dirty_protect; the second check takes it after and is expected to miss.
static void stamp_order(size_t pg) {
    uint8_t *page = mmap(NULL, pg, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (page == MAP_FAILED) { perror("mmap"); g_fail++; return; }
    nvn_dirty_add_range(page, pg);
    uint64_t before = nvn_dirty_now();
    nvn_dirty_protect(page, pg);
    page[0] = 1;
    uint64_t after = nvn_dirty_now();
    page[0] = 2;
    EXPECT("stamp before protect: the writes are seen", 1, nvn_dirty_since(page, 16, before));
    EXPECT("stamp after protect (the old order): the writes are missed", 0, nvn_dirty_since(page, 16, after));
}

// Completing either unprotect path must invalidate a clean result cached between the clock increment and the generation store.
static void generation_publish(size_t pg, int batch) {
    size_t len = batch ? 2 * pg : pg;
    uint8_t *page = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (page == MAP_FAILED) { perror("mmap"); g_fail++; return; }
    nvn_dirty_add_range(page, len);
    g_publish_page = page + len - pg; g_publish_len = pg; g_publish_stamp = nvn_dirty_now();
    range_t *r = find_span((uintptr_t)page, len);
    g_publish_gen = &r->gen[((uintptr_t)g_publish_page - r->base) >> g_shift];
    nvn_dirty_protect(page, len);
    g_observed_clean = 0; g_publish_armed = 1;
    if (batch) prep_write(page, len); else on_fault(page, 1, NULL);
    page[0] = 3;
    if (batch) page[pg] = 4;
    printf("generation publication (%s):\n", batch ? "host pre-write, batched pages" : "page fault");
    EXPECT("observer ran before the generation was stored", 1, g_observed_clean);
    EXPECT("publication invalidates the observer's cached clock", 1, nvn_dirty_now() != g_observed_now);
    EXPECT("lookup using the cached clock detects the write", 0,
           nvn_dirty_now() == g_observed_now || !nvn_dirty_since(g_publish_page, pg, g_publish_stamp));
    nvn_dirty_remove_range(page); munmap(page, len);
}

// Open pages are not counted as written; close counts only changed pages; a host write into an open page leaves it stamped and writable.
static void open_close(size_t pg) {
    uint8_t *m = mmap(NULL, 3 * pg, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (m == MAP_FAILED) { perror("mmap"); g_fail++; return; }
    nvn_dirty_add_range(m, 3 * pg);
    range_t *r = find_span((uintptr_t)m, 3 * pg); uintptr_t p0 = ((uintptr_t)m - r->base) >> g_shift;
    uint64_t stamp = nvn_dirty_now();
    nvn_dirty_protect(m, 3 * pg);
    uint64_t op0, oc0, op, oc; nvn_dirty_open_stats(&op0, &oc0);
    nvn_dirty_open(m, 3 * pg);
    printf("open pages around a pool buffer:\n");
    EXPECT("opened: the pages are open", PG_OPEN, atomic_load(&r->state[p0 + 1]));
    EXPECT("opened: not counted as written", 0, nvn_dirty_since(m, 3 * pg, stamp));
    m[0] = 9;
    prep_write(m + pg, 16);
    nvn_dirty_close();
    nvn_dirty_open_stats(&op, &oc);
    EXPECT("three pages opened, one changed while open", 3 * 1000 + 1, (op - op0) * 1000 + (oc - oc0));
    EXPECT("written while open: protected again", PG_PROT, atomic_load(&r->state[p0]));
    EXPECT("written while open: counted as written", 1, nvn_dirty_since(m, 16, stamp));
    EXPECT("the host's page: left writable", PG_NONE, atomic_load(&r->state[p0 + 1]));
    // NOLINTNEXTLINE(clang-analyzer-unix.BlockInCriticalSection): nvn_dirty_close released g_slot_mu
    int fd = open("/dev/zero", O_RDONLY); ssize_t n = read(fd, m + pg, 16); close(fd);
    EXPECT("the host's page: a file read after the close lands (no EFAULT)", 16, n);
    EXPECT("the host's page: counted as written", 1, nvn_dirty_since(m + pg, 16, stamp));
    EXPECT("unwritten page: protected again", PG_PROT, atomic_load(&r->state[p0 + 2]));
    EXPECT("unwritten page: not counted as written", 0, nvn_dirty_since(m + 2 * pg, pg, stamp));
    uint64_t later = nvn_dirty_now();
    m[2 * pg] = 1;
    EXPECT("unwritten page: a later write is seen", 1, nvn_dirty_since(m + 2 * pg, pg, later));
    nvn_dirty_remove_range(m); munmap(m, 3 * pg);
}
// 4 KB pools sharing a 16 KB host page: a write while A is open must dirty B although B's own hashes match.
static void open_shared_page(size_t pg) {
    if (pg <= 4096) return;
    uint8_t *m = mmap(NULL, 3 * pg, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (m == MAP_FAILED) { perror("mmap"); g_fail++; return; }
    size_t na = pg - 4096, nb = pg + 4096;
    uint8_t *b = m + na;
    nvn_dirty_add_range(m, na); nvn_dirty_add_range(b, nb);
    uint64_t stamp = nvn_dirty_now();
    nvn_dirty_protect(m, na); nvn_dirty_protect(b, nb);
    nvn_dirty_open(m, 2 * pg); nvn_dirty_close();
    EXPECT("shared page with no writes: B stays clean", 0, nvn_dirty_since(b, nb, stamp));
    g_shared_write = b + 16;
    nvn_dirty_open(m, 2 * pg); nvn_dirty_close();
    EXPECT("the guest store reached B's shared-page bytes", 9, b[16]);
    EXPECT("write while A opens: B's texture is dirty", 1, nvn_dirty_since(b, nb, stamp));
    nvn_dirty_remove_range(b); nvn_dirty_remove_range(m); munmap(m, 3 * pg);
}
// nvn_dirty_open must wait for a BUSY (still read-only) page instead of building the buffer over it.
static void open_waits_busy(size_t pg) {
    uint8_t *m = mmap(NULL, pg, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (m == MAP_FAILED) { perror("mmap"); g_fail++; return; }
    nvn_dirty_add_range(m, pg);
    range_t *r = find_span((uintptr_t)m, pg); uintptr_t i = ((uintptr_t)m - r->base) >> g_shift;
    nvn_dirty_protect(m, pg);
    uint8_t st = PG_PROT; atomic_compare_exchange_strong(&r->state[i], &st, PG_BUSY);
    g_c_state = &r->state[i];
    pthread_t tc; pthread_create(&tc, NULL, thread_c_unprotect, m);
    nvn_dirty_open(m, pg);
    EXPECT("open waits out a page being unprotected (state NONE)", PG_NONE, atomic_load(&r->state[i]));
    nvn_dirty_close();
    pthread_join(tc, NULL);
    nvn_dirty_remove_range(m); munmap(m, pg);
}

static void gpu_written(size_t pg) {
    uint8_t *m = mmap(NULL, 2 * pg, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (m == MAP_FAILED) { perror("mmap"); g_fail++; return; }
    nvn_dirty_add_range(m, 2 * pg); nvn_dirty_own_thread();
    nvn_dirty_protect(m, 2 * pg);
    uint64_t stamp = nvn_dirty_now(), own = nvn_dirty_own_writes();
    nvn_dirty_gpu_written((uintptr_t)m + 16, 16);
    EXPECT("GPU write dirties its protected page", 1, nvn_dirty_since(m, pg, stamp));
    EXPECT("GPU write leaves the other page clean", 0, nvn_dirty_since(m + pg, pg, stamp));
    EXPECT("replayed GPU write invalidates the same-submission cache", 1, nvn_dirty_own_writes() > own);
    range_t *r = find_span((uintptr_t)m, pg);
    EXPECT("GPU stamp preserves protection", PG_PROT, atomic_load(&r->state[0]));
    stamp = nvn_dirty_now(); m[0] = 42;
    EXPECT("CPU write after the GPU stamp still faults and is recorded", 1, nvn_dirty_since(m, pg, stamp));
    nvn_dirty_remove_range(m); munmap(m, 2 * pg);
}

// A NONE page another subsystem made read-only: on_fault must check kernel writability instead of re-executing forever.
static void foreign_ro_on_none_page(size_t pg) {
    uint8_t *m = mmap(NULL, pg, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (m == MAP_FAILED) { perror("mmap"); g_fail++; return; }
    nvn_dirty_add_range(m, pg);
    nvn_dirty_protect(m, pg);
    m[0] = 1;
    mprotect(m, pg, PROT_READ);
    EXPECT("write fault on a NONE page the kernel has read-only is declined", 0, on_fault(m, 1, NULL));
    mprotect(m, pg, PROT_READ | PROT_WRITE);
    EXPECT("write fault on a NONE page the kernel has writable is claimed", 1, on_fault(m, 1, NULL));
    nvn_dirty_remove_range(m); munmap(m, pg);
}

// A fault or host write passes a shared page's earlier slot (NONE), a protect then marks that slot PROT, and the scan unprotects the later slot:
// without a rescan the earlier slot stays PROT on a writable page and its later writes are missed
static void fault_vs_concurrent_protect(size_t pg, int is_prep) {
    if (pg <= 4096) return;
    uint8_t *m = mmap(NULL, 2 * pg, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (m == MAP_FAILED) { perror("mmap"); g_fail++; return; }
    uint8_t *hole = mmap(NULL, pg, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (hole == MAP_FAILED) { perror("mmap"); munmap(m, 2 * pg); g_fail++; return; }
    nvn_dirty_add_range(hole, pg);                       // the lower slot
    uint8_t *b = m + 4096;
    nvn_dirty_add_range(b, pg);                          // the higher slot
    nvn_dirty_remove_range(hole); munmap(hole, pg);
    nvn_dirty_protect(b, pg);
    nvn_dirty_add_range(m, 4096);                        // reuses the lower slot, NONE on the shared page 0
    range_t *ra = find_span((uintptr_t)m, 4096);
    uint64_t stamp_a = nvn_dirty_now();
    g_unpin_pins = &ra->pins;
    g_unpin_protect_addr = m;
    g_unpin_protect_len = 4096;
    if (is_prep) prep_write(b, 16);
    else EXPECT("fault vs concurrent protect claims fault", 1, on_fault(b, 1, NULL));
    printf("concurrent protect during %s scan:\n", is_prep ? "prep_write" : "on_fault");
    EXPECT("earlier slot protected mid-scan is released (state NONE)", PG_NONE, atomic_load(&ra->state[0]));
    EXPECT("earlier slot protected mid-scan is stamped dirty", 1, nvn_dirty_since(m, 4096, stamp_a));
    nvn_dirty_remove_range(m);
    nvn_dirty_remove_range(b);
    munmap(m, 2 * pg);
}

int main(void) {
    crash_install();
    size_t pg = (size_t)getpagesize();
    g_page = mmap(NULL, 2 * pg, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (g_page == MAP_FAILED) { perror("mmap"); return 2; }
    nvn_dirty_add_range(g_page, 2 * pg);
    uint64_t stamp = nvn_dirty_now();
    pthread_t tb; pthread_create(&tb, NULL, thread_b, NULL);
    atomic_store(&g_armed, 1);
    nvn_dirty_protect(g_page, 2 * pg);                       // A: state stored, B cuts in, then the mprotect lands
    for (int i = 0; i < 2000 && !atomic_load(&g_b_done); i++) usleep(1000);
    EXPECT("B's unprotect-before-write returns within 2 seconds", 1, atomic_load(&g_b_done));
    if (!atomic_load(&g_b_done)) { printf("t_dirty_race: B did not return, skipping the remaining checks\n"); return 1; }
    pthread_join(tb, NULL);
    int fd = open("/dev/zero", O_RDONLY); g_page[pg] = 0;     // control: the second page goes through the fault handler
    ssize_t r = read(fd, g_page, 16);
    EXPECT("file read into the page after B unprotects it: bytes read = the 16 requested", 16, r);
    if (r == 16) { ((volatile uint8_t *)g_page)[1] = 0x5a; EXPECT("direct write to the page does not hang and reads back as written", 0x5a, g_page[1]); }
    else { printf("  (read failed errno=%d; the page is read-only while its state is 'none', a direct write would spin in the page-fault handler, so this check is skipped)\n", errno); g_fail++; }
    EXPECT("this write is recorded as dirty (against a stamp from before set-read-only)", 1, nvn_dirty_since(g_page, 16, stamp));
    close(fd);
    busy_protect(pg);
    stamp_order(pg);
    generation_publish(pg, 0);
    generation_publish(pg, 1);
    open_close(pg);
    open_waits_busy(pg);
    open_shared_page(pg);
    gpu_written(pg);
    foreign_ro_on_none_page(pg);
    fault_vs_concurrent_protect(pg, 0);
    fault_vs_concurrent_protect(pg, 1);
    printf("t_dirty_race: %s\n", g_fail ? "FAILED" : "all passed"); return g_fail != 0;
}
