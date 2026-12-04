// Crash state (registers as module offsets) and page fault hooks; the graphics unit tests link this file alone.
#include "dm.h"
#include <signal.h>
#include <dlfcn.h>
#include <sys/ucontext.h>
#include <unistd.h>
#include <sys/mman.h>
#include <libkern/OSCacheControl.h>
#include <mach/mach.h>
#include <stdatomic.h>
#include <time.h>
#include <crt_externs.h>
#include <fcntl.h>
#include <spawn.h>
#include <sys/wait.h>

static _Atomic uint64_t g_watch_last_ns, g_frame_count;
static unsigned g_watch_stall;
static _Atomic uint64_t g_stall_log_ns;   // DM_STALL_LOG
static _Atomic int g_watch_started;
static void (*g_dump_hook)(void);
static void (*g_wait_dump)(void);
static _Atomic int g_ending;
int crash_ending(void) { return atomic_load_explicit(&g_ending, memory_order_relaxed); }
void crash_end_begin(void) { atomic_store(&g_ending, 1); }
#ifndef dm_focus_seen
__attribute__((weak)) int dm_focus_seen(void) { return 1; }   // hle_oe.c
#endif
#ifndef guest_clock_frozen
__attribute__((weak)) int guest_clock_frozen(void) { return 0; }   // hle_os.c
#endif

// Awake time: macOS's CLOCK_MONOTONIC goes on through system sleep, which would read as a stall at the wake
static uint64_t watch_now_ns(void) { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW); }
static uint64_t stall_log_parse(const char *env) {   // unset: 10 s; 0 or not a number: off; at most an hour
    if (!env) return 10000000000ull;
    char *end = NULL;
    long s = strtol(env, &end, 10);
    if (end == env || s <= 0) return 0;
    return (uint64_t)(s > 3600 ? 3600 : s) * 1000000000ull;
}
// The silence counts only while active (focused, no library applet, the guest clock running, no reset under way), from the later of
// the last frame and the start of the activity; once per frame that stays, at most four times a run
typedef struct { int dumps; uint64_t active_since, dumped_frame, last_dump; } stall_log_state;
static int stall_log_check(stall_log_state *st, uint64_t frames, uint64_t last_ns, uint64_t now, uint64_t threshold_ns, int active, uint64_t *elapsed_ns) {
    if (!threshold_ns || !frames || st->dumps >= 4) return 0;
    if (!active) { st->active_since = 0; return 0; }
    if (!st->active_since) st->active_since = now;
    if (last_ns > now) return 0;
    uint64_t since = last_ns > st->active_since ? last_ns : st->active_since;
    if (now < since || now - since < threshold_ns || st->dumped_frame == frames) return 0;
    if (st->last_dump && now >= st->last_dump && now - st->last_dump < threshold_ns) return 0;
    st->dumps++; st->dumped_frame = frames; st->last_dump = now;
    if (elapsed_ns) *elapsed_ns = now - since;
    return 1;
}
static void *watchdog_main(void *arg);
static void watchdog_start(void) {
    if (atomic_exchange(&g_watch_started, 1)) return;
    pthread_t th;
    if (pthread_create(&th, NULL, watchdog_main, NULL)) die("watchdog thread");
    pthread_detach(th);
}
void crash_watch_frame(void) {
    atomic_store(&g_watch_last_ns, watch_now_ns());
    atomic_fetch_add_explicit(&g_frame_count, 1, memory_order_release);
    if (atomic_load_explicit(&g_stall_log_ns, memory_order_relaxed) && !atomic_load_explicit(&g_watch_started, memory_order_relaxed)) watchdog_start();
}
static int watch_sample(const char *path) {
    char pid[32];
    snprintf(pid, sizeof pid, "%d", (int)getpid());
    char *argv[] = {"/usr/bin/sample", pid, "1", "-f", (char *)path, NULL};
    posix_spawn_file_actions_t actions;
    int error = posix_spawn_file_actions_init(&actions);
    if (error) return -1;
    error = posix_spawn_file_actions_addopen(&actions, STDOUT_FILENO, "/dev/null", O_WRONLY, 0);
    if (!error) error = posix_spawn_file_actions_adddup2(&actions, STDOUT_FILENO, STDERR_FILENO);
    pid_t child;
    if (!error) error = posix_spawn(&child, argv[0], &actions, NULL, argv, *_NSGetEnviron());
    posix_spawn_file_actions_destroy(&actions);
    if (error) return -1;
    int status;
    pid_t waited;
    do { waited = waitpid(child, &status, 0); } while (waited < 0 && errno == EINTR);
    return waited == child && WIFEXITED(status) && WEXITSTATUS(status) == 0 ? 0 : -1;
}
static void *watchdog_main(void *arg) {
    (void)arg;
    pthread_setname_np("dm watchdog");
    stall_log_state sl = {0};
    for (;;) {
        uint64_t sl_ns = atomic_load_explicit(&g_stall_log_ns, memory_order_relaxed);
        useconds_t nap = g_watch_stall ? 250000 : 1000000;
        if (sl_ns && sl_ns / 4000 < nap) nap = (useconds_t)(sl_ns / 4000 ? sl_ns / 4000 : 1000);
        usleep(nap);
        // last before now: the other order can make now - last underflow
        uint64_t frames = atomic_load_explicit(&g_frame_count, memory_order_acquire);
        uint64_t last = atomic_load(&g_watch_last_ns);
        uint64_t now = watch_now_ns(), sl_el = 0;
        int active = dm_focus_seen() == 1 && !guest_clock_frozen() && !atomic_load(&dm_reset_stop);
        if (stall_log_check(&sl, frames, last, now, sl_ns, active, &sl_el)) {
            LOG("[RED] freeze: no frame presented for %.1f s while focused (frames %llu); dumping state", (double)sl_el / 1e9, (unsigned long long)frames);
            crash_dump_now("no frame presented while focused");
        }
        if (last > now) continue;
        if (g_watch_stall && now - last >= (uint64_t)g_watch_stall * 1000000000ull) {
            crash_end_begin();
            LOG("[RED] watchdog: no frame presented for %llu s", (unsigned long long)((now - last) / 1000000000ull));
            if (g_dump_hook) g_dump_hook();
            if (g_wait_dump) g_wait_dump();
            const char *d = getenv("DM_WATCH_SAMPLE");
            if (d) {
                if (watch_sample(d)) LOG("watchdog: sampling failed");
                else LOG("watchdog: thread stacks written to %s", d);
            }
            _exit(128 + SIGALRM);
        }
    }
    return NULL;
}
void crash_off(const char *tag, uint64_t a) {
    module_t *m = module_of((void *)a);
    Dl_info di;
    if (m) fprintf(stderr, " %s%s%s+%#llx", tag, *tag ? "=" : "", m->name, a - (uint64_t)m->base);
    else if (dladdr((void *)a, &di) && di.dli_sname) fprintf(stderr, " %s%s%s+%#lx", tag, *tag ? "=" : "", di.dli_sname, (unsigned long)(a - (uint64_t)di.dli_saddr));
    else fprintf(stderr, " %s%s%#llx", tag, *tag ? "=" : "", a);
}
// vm_read_overwrite fails instead of faulting: code without frame pointers keeps data in x29
void dm_backtrace(uint64_t fp) {
    fprintf(stderr, "[dm] bt:");
    for (int i = 0; i < 32 && fp && !(fp & 7); i++) {
        uint64_t w[2];
        vm_size_t got = 0;
        if (vm_read_overwrite(mach_task_self(), (vm_address_t)fp, sizeof w, (vm_address_t)w, &got) != KERN_SUCCESS || got != sizeof w) break;
        uint64_t nfp = w[0], ra = w[1];
        crash_off("", ra);
        if (nfp <= fp) break;
        fp = nfp;
    }
    fputc('\n', stderr);
}
// Called in registration order, 1 = handled; signal handler context: no allocation, no locking.
#define MAX_FAULT_HOOK 4
static int (*g_fault_hook[MAX_FAULT_HOOK])(void *addr, int is_write, void *uc);
static void (*g_write_prep[MAX_FAULT_HOOK])(void *addr, size_t len);
static int g_nfault_hook, g_nwrite_prep;
void dm_fault_hook_register(int (*fn)(void *addr, int is_write, void *uc)) {
    if (g_nfault_hook >= MAX_FAULT_HOOK) die("too many page fault hooks");
    g_fault_hook[g_nfault_hook++] = fn;
}
void dm_guest_write_prep_register(void (*fn)(void *addr, size_t len)) {
    if (g_nwrite_prep >= MAX_FAULT_HOOK) die("too many host pre-write hooks");
    g_write_prep[g_nwrite_prep++] = fn;
}
// A system call writing a write-protected page returns EFAULT instead of faulting
void dm_guest_write_prepare(void *addr, size_t len) { for (int i = 0; i < g_nwrite_prep; i++) g_write_prep[i](addr, len); }

static int (*g_trap_hook)(ucontext_t *uc);
void crash_set_trap_hook(int (*fn)(ucontext_t *uc)) { g_trap_hook = fn; }
void crash_set_dump_hook(void (*fn)(void)) { g_dump_hook = fn; }
void crash_set_wait_dump(void (*fn)(void)) { g_wait_dump = fn; }
void crash_dump_now(const char *why) {
    fprintf(stderr, "[dm] state dump (%s)\n", why);
    if (g_dump_hook) g_dump_hook();
    if (g_wait_dump) g_wait_dump();
}
// Only the first crashing thread prints; later ones pause(), and a re-entry (nested crash, 15 s alarm) exits.
static _Atomic uintptr_t g_crash_owner;
static void crash_gate(int sig) {
    uintptr_t me = (uintptr_t)pthread_self(), none = 0;
    if (atomic_compare_exchange_strong(&g_crash_owner, &none, me)) {
        crash_end_begin();
        alarm(15);
        return;
    }
    if (none == me) _exit(128 + sig);
    for (;;) pause();
}
__attribute__((weak)) void dm_gfx_addr_note(uint64_t a, char *note, size_t n) { (void)a; if (n) note[0] = 0; }
__attribute__((weak)) void dm_vm_census(FILE *f) { (void)f; }
static int crash_read_u64(uint64_t base, int64_t byte_off, uint64_t *out) {
    uint64_t d = byte_off < 0 ? (uint64_t)-byte_off : (uint64_t)byte_off;
    if (byte_off < 0 ? base < d : base > UINT64_MAX - d) return 0;
    uint64_t a = byte_off < 0 ? base - d : base + d;
    vm_size_t got = 0;
    return vm_read_overwrite(mach_task_self(), (vm_address_t)a, sizeof *out, (vm_address_t)out, &got) == KERN_SUCCESS && got == sizeof *out;
}
// Every word through vm_read_overwrite: sp at a big stack's top (top - 16 after dm_bigstack_enter) or by a guard page faulted again in on_crash,
// cutting the report short before dm_vm_census and the dump hook and exiting with SIGBUS instead of the signal
void crash_dump_stack(FILE *f, uint64_t fp, uint64_t sp) {
    fprintf(f, "[dm] fp=%#llx  0x100 bytes below sp:", (unsigned long long)fp);
    for (int i = -32; i < 0 && sp && !(sp & 7); i++) {
        uint64_t v = 0;
        const char *sep = (i + 32) % 4 ? " " : "\n[dm]   ";
        if (crash_read_u64(sp, (int64_t)i * 8, &v)) fprintf(f, "%s%llx", sep, (unsigned long long)v);
        else fprintf(f, "%s?", sep);
    }
    fputc('\n', f);
    int nscan = 0, above = 0;
    fprintf(f, "[dm] stack scan sp=%#llx:", (unsigned long long)sp);
    for (int i = -32; i < 512 && nscan < 24 && sp && !(sp & 7); i++) {
        uint64_t v = 0;
        if (!crash_read_u64(sp, (int64_t)i * 8, &v)) {
            if (i >= 0 && above) break;   // the end of the stack
            continue;
        }
        if (i >= 0) above = 1;
        Dl_info di;
        if (v < 0x100000000ull || (v & 3)) continue;
        int mod = -1;
        for (int k = 0; k < g_nmod; k++) {
            uint64_t b = (uint64_t)(uintptr_t)g_mod[k].base;
            if (v >= b && v < b + g_mod[k].size) mod = k;
        }
        if (mod >= 0) {
            fprintf(f, " [%+d]%s+%#llx", i * 8, g_mod[mod].name, (unsigned long long)(v - (uint64_t)(uintptr_t)g_mod[mod].base));
            nscan++;
        } else if (dladdr((void *)v, &di) && di.dli_sname && di.dli_fname && strstr(di.dli_fname, "dmhost")) {
            fprintf(f, " [%+d]%s+%#llx", i * 8, di.dli_sname, (unsigned long long)(v - (uint64_t)di.dli_saddr));
            nscan++;
        }
    }
    fputc('\n', f);
}
static void on_crash(int sig, siginfo_t *si, void *uc_) {
    ucontext_t *uc = uc_;
    if (sig == SIGTRAP && g_trap_hook && g_trap_hook(uc)) return;
    if (sig == SIGSEGV || sig == SIGBUS) {
        int is_write = (int)((uc->uc_mcontext->__es.__esr >> 6) & 1);   // ESR.WnR
        for (int i = 0; i < g_nfault_hook; i++) if (g_fault_hook[i](si->si_addr, is_write, uc)) return;
    }
    crash_gate(sig);
    // Another thread may hold the stderr lock: after 1 s, one write() line and exit (file locks are recursive)
    for (int i = 0; ftrylockfile(stderr); i++) {
        if (i < 100) {
            usleep(10000);
            continue;
        }
        char b[256];
        int n = snprintf(b, sizeof b, "[dm] CRASH sig=%d (stderr held for 1 s, no dump)", sig);
        uint64_t at[2] = {uc->uc_mcontext->__ss.__pc, uc->uc_mcontext->__ss.__lr};
        for (int k = 0; k < 2; k++) {
            module_t *m = module_of((void *)at[k]);
            n += m ? snprintf(b + n, sizeof b - n, " %s=%s+%#llx", k ? "lr" : "pc", m->name, at[k] - (uint64_t)m->base) : snprintf(b + n, sizeof b - n, " %s=%#llx", k ? "lr" : "pc", at[k]);
        }
        n += snprintf(b + n, sizeof b - n, "\n");
        if (write(2, b, (size_t)n) < 0) {}
        _exit(128 + sig);
    }
    funlockfile(stderr);
    fprintf(stderr, "[dm] CRASH sig=%d", sig);
    crash_off("addr", (uint64_t)si->si_addr);
    crash_off("pc", uc->uc_mcontext->__ss.__pc);
    crash_off("lr", uc->uc_mcontext->__ss.__lr);
    fprintf(stderr, " sp=%#llx\n", uc->uc_mcontext->__ss.__sp);
    for (int i = 0; i < 29; i++) fprintf(stderr, "x%d=%#llx%s", i, uc->uc_mcontext->__ss.__x[i], i % 6 == 5 ? "\n" : " ");
    fprintf(stderr, "\n");
    for (int i = 0; i < 29; i++) {
        uint64_t a = uc->uc_mcontext->__ss.__x[i], w[6];
        vm_size_t got = 0;
        if (a < 0x100000000ull || (a & 7) || vm_read_overwrite(mach_task_self(), (vm_address_t)a, sizeof w, (vm_address_t)w, &got) != KERN_SUCCESS || got != sizeof w) continue;
        fprintf(stderr, "[dm] *x%d:", i);
        for (int k = 0; k < 6; k++) crash_off("", w[k]);
        fputc('\n', stderr);
    }
    for (int i = 0; i < 29; i++) {
        uint64_t a = uc->uc_mcontext->__ss.__x[i];
        char note[512];
        note[0] = 0;
        if (a < 0x100000000ull) continue;
        dm_gfx_addr_note(a, note, sizeof note);
        if (note[0]) fprintf(stderr, "[dm] x%d %#llx:%s\n", i, (unsigned long long)a, note);
    }
    // DM_CRASH_PEEK="sp+0x248*,x22-0x20": 0x100 bytes at sp or a register plus an offset; * dereferences first
    if (getenv("DM_CRASH_PEEK")) {
        char spec[512];
        snprintf(spec, sizeof spec, "%s", getenv("DM_CRASH_PEEK"));
        for (char *tok = strtok(spec, ","); tok; tok = strtok(NULL, ",")) {
            uint64_t a = 0;
            char *p = tok;
            if (!strncmp(p, "sp", 2)) {
                a = uc->uc_mcontext->__ss.__sp;
                p += 2;
            } else if (*p == 'x') {
                long r = strtol(p + 1, &p, 10);
                if (r < 0 || r > 28) continue;
                a = uc->uc_mcontext->__ss.__x[r];
            } else {
                continue;
            }
            if (*p == '+' || *p == '-') {
                long long d = strtoll(p, &p, 0);
                a += (uint64_t)d;
            }
            if (*p == '*') {
                uint64_t v = 0;
                vm_size_t got = 0;
                if (vm_read_overwrite(mach_task_self(), (vm_address_t)a, 8, (vm_address_t)&v, &got) != KERN_SUCCESS || got != 8) {
                    fprintf(stderr, "[dm] peek %s: %#llx unreadable\n", tok, (unsigned long long)a);
                    continue;
                }
                a = v;
            }
            uint64_t w[32];
            vm_size_t got = 0;
            char note[512];
            note[0] = 0;
            if (vm_read_overwrite(mach_task_self(), (vm_address_t)a, sizeof w, (vm_address_t)w, &got) != KERN_SUCCESS || got != sizeof w) {
                fprintf(stderr, "[dm] peek %s: %#llx unreadable\n", tok, (unsigned long long)a);
                continue;
            }
            dm_gfx_addr_note(a, note, sizeof note);
            fprintf(stderr, "[dm] peek %s = %#llx:%s", tok, (unsigned long long)a, note);
            for (int k = 0; k < 32; k++) {
                if (!(k % 4)) fprintf(stderr, "\n[dm]   +%#04x", k * 8);
                crash_off("", w[k]);
            }
            fputc('\n', stderr);
        }
    }
    dm_backtrace(uc->uc_mcontext->__ss.__fp);
    crash_dump_stack(stderr, uc->uc_mcontext->__ss.__fp, uc->uc_mcontext->__ss.__sp);
    dm_vm_census(stderr);
    if (g_dump_hook) g_dump_hook();
    _exit(128 + sig);
}
// Per thread: each guest thread installs its own at start; the key's destructor frees it.
static pthread_key_t g_altstack_key;
static pthread_once_t g_altstack_once = PTHREAD_ONCE_INIT;
static void altstack_free(void *p) {
    stack_t off = {.ss_flags = SS_DISABLE};
    sigaltstack(&off, 0);
    free(p);
}
static void altstack_key_init(void) { if (pthread_key_create(&g_altstack_key, altstack_free)) die("altstack key"); }
void crash_thread_init(void) {
    pthread_once(&g_altstack_once, altstack_key_init);
    if (pthread_getspecific(g_altstack_key)) return;
    stack_t ss = {.ss_sp = malloc(65536), .ss_size = 65536};
    sigaltstack(&ss, 0);
    pthread_setspecific(g_altstack_key, ss.ss_sp);
}
void crash_install(void) {
    crash_thread_init();
    struct sigaction sa = {.sa_sigaction = on_crash, .sa_flags = SA_SIGINFO | SA_ONSTACK};
    sigaction(SIGALRM, &sa, 0);
    // The killing watchdogs only when DM_WATCH / DM_WATCH_STALL is set: the pause menu stops presenting frames. DM_STALL_LOG only dumps,
    // from the first frame on: docs/reference/threads.md#a-freeze-in-play-left-no-dump-in-the-log
    atomic_store_explicit(&g_stall_log_ns, stall_log_parse(getenv("DM_STALL_LOG")), memory_order_relaxed);
    const char *watch = getenv("DM_WATCH"), *stall = getenv("DM_WATCH_STALL");
    if (watch) alarm(atoi(watch));
    if (watch || stall) {
        g_watch_stall = stall && atoi(stall) > 0 ? (unsigned)atoi(stall) : 15;
        atomic_store(&g_watch_last_ns, watch_now_ns());
        watchdog_start();
    }
    sigaction(SIGSEGV, &sa, 0);
    sigaction(SIGBUS, &sa, 0);
    sigaction(SIGILL, &sa, 0);
    sigaction(SIGTRAP, &sa, 0);
    sigaction(SIGABRT, &sa, 0);
}
