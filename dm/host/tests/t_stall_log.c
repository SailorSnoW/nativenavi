// crash.c's freeze observer (DM_STALL_LOG): the setting, when the silence counts and how often it dumps, and the watchdog thread
// started at the first frame, which dumps without ending the process.
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

static _Atomic int g_test_focus = 1, g_test_frozen;
static int test_focus_seen(void) { return atomic_load(&g_test_focus); }
static int test_clock_frozen(void) { return atomic_load(&g_test_frozen); }
#define dm_focus_seen test_focus_seen
#define guest_clock_frozen test_clock_frozen
#include "../crash.c"
#undef dm_focus_seen
#undef guest_clock_frozen

module_t *g_mod;
int g_nmod;
module_t *module_of(const void *p) { (void)p; return NULL; }

static int checks, failed;
#define CHECK(c, ...) do { checks++; if (!(c)) { failed++; fprintf(stderr, "FAIL: " __VA_ARGS__); fputc('\n', stderr); } } while (0)

static _Atomic int g_dump_calls, g_wait_calls;
static void on_dump(void) { fprintf(stderr, "[dm] test-thread-dump\n"); atomic_fetch_add(&g_dump_calls, 1); }
static void on_wait(void) { fprintf(stderr, "[dm] test-wait-dump\n"); atomic_fetch_add(&g_wait_calls, 1); }

static int count(const char *hay, const char *needle) {
    int n = 0;
    for (const char *p = strstr(hay, needle); p; p = strstr(p + 1, needle)) n++;
    return n;
}

static void parse(void) {
    CHECK(stall_log_parse(NULL) == 10000000000ull, "unset: 10 s");
    CHECK(stall_log_parse("0") == 0 && stall_log_parse("-3") == 0 && stall_log_parse("abc") == 0 && stall_log_parse("") == 0, "0, negative, junk or empty: off");
    CHECK(stall_log_parse("15") == 15000000000ull, "15 s");
    CHECK(stall_log_parse("99999") == 3600000000000ull, "at most an hour");
}

static void states(void) {
    const uint64_t T = 10000000000ull, S = 1000000000ull;
    stall_log_state st = {0};
    uint64_t el = 0;
    CHECK(!stall_log_check(&st, 0, 0, 50 * T, T, 1, &el), "no frame yet");
    CHECK(!stall_log_check(&st, 1, 1000, 50 * T, 0, 1, &el), "off");
    CHECK(!stall_log_check(&st, 1, 2000, 1000, T, 1, &el), "a frame newer than now does not underflow");
    st = (stall_log_state){0};
    for (uint64_t f = 1; f <= 5; f++) CHECK(!stall_log_check(&st, f, f * S, f * S + S / 2, T, 1, &el), "frames that keep coming");
    // a freeze at frame 5, focused: one dump at 10 s, none more for that frame
    CHECK(!stall_log_check(&st, 5, 5 * S, 15 * S - 1, T, 1, &el), "just before the threshold");
    CHECK(stall_log_check(&st, 5, 5 * S, 15 * S, T, 1, &el) && el == T, "at the threshold (%llu)", (unsigned long long)el);
    CHECK(!stall_log_check(&st, 5, 5 * S, 30 * S, T, 1, &el), "once per frame");
    // out of focus, a library applet, a frozen guest clock or a reset: held off, and the silence counts again from the return
    CHECK(!stall_log_check(&st, 6, 31 * S, 32 * S, T, 0, &el), "held off");
    CHECK(!stall_log_check(&st, 6, 31 * S, 200 * S, T, 0, &el), "held off however long");
    CHECK(!stall_log_check(&st, 6, 31 * S, 201 * S, T, 1, &el), "not at once on the return");
    CHECK(!stall_log_check(&st, 6, 31 * S, 211 * S - 1, T, 1, &el), "the whole threshold after the return");
    CHECK(stall_log_check(&st, 6, 31 * S, 211 * S, T, 1, &el) && el == T, "then a dump, counting the active time only (%llu)", (unsigned long long)el);
    CHECK(stall_log_check(&st, 7, 220 * S, 230 * S, T, 1, &el), "dump 3");
    CHECK(stall_log_check(&st, 8, 240 * S, 250 * S, T, 1, &el), "dump 4");
    CHECK(!stall_log_check(&st, 9, 260 * S, 270 * S, T, 1, &el), "four a run");
}

// In a child: no thread before the first frame; held off out of focus, with the clock frozen and during a reset; then one dump, and the
// process goes on
static void live(void) {
    int logs[2];
    CHECK(!pipe(logs), "pipe");
    pid_t child = fork();
    CHECK(child >= 0, "fork");
    if (!child) {
        close(logs[0]);
        dup2(logs[1], STDERR_FILENO);
        close(logs[1]);
        unsetenv("DM_WATCH");
        unsetenv("DM_WATCH_STALL");
        setenv("DM_STALL_LOG", "10", 1);
        crash_set_dump_hook(on_dump);
        crash_set_wait_dump(on_wait);
        crash_install();
        usleep(50000);
        if (atomic_load(&g_watch_started)) _exit(10);
        atomic_store(&g_stall_log_ns, 80000000ull);   // 80 ms; the watchdog then looks every 20 ms
        atomic_store(&g_test_focus, 2);
        crash_watch_frame();
        if (!atomic_load(&g_watch_started)) _exit(11);
        usleep(200000);
        if (atomic_load(&g_dump_calls)) _exit(12);
        atomic_store(&g_test_focus, 1);
        atomic_store(&g_test_frozen, 1);
        usleep(200000);
        if (atomic_load(&g_dump_calls)) _exit(13);
        atomic_store(&g_test_frozen, 0);
        atomic_store(&dm_reset_stop, 1);
        usleep(200000);
        if (atomic_load(&g_dump_calls)) _exit(14);
        atomic_store(&dm_reset_stop, 0);
        for (int i = 0; i < 300 && atomic_load(&g_wait_calls) == 0; i++) usleep(10000);
        usleep(160000);
        int dc = atomic_load(&g_dump_calls), wc = atomic_load(&g_wait_calls);
        fflush(stderr);
        _exit(dc == 1 && wc == 1 ? 0 : 20 + dc);
    }
    close(logs[1]);
    char buf[8192];
    size_t used = 0;
    ssize_t n;
    while (used < sizeof buf - 1 && (n = read(logs[0], buf + used, sizeof buf - 1 - used)) > 0) used += (size_t)n;
    buf[used] = 0;
    close(logs[0]);
    int status = 0;
    CHECK(waitpid(child, &status, 0) == child, "waitpid");
    CHECK(WIFEXITED(status) && WEXITSTATUS(status) == 0, "the child dumped once and went on (exit %d): %s", WIFEXITED(status) ? WEXITSTATUS(status) : -1, buf);
    CHECK(count(buf, "[RED] freeze: no frame presented") == 1, "one red line, not %d", count(buf, "[RED] freeze: no frame presented"));
    CHECK(strstr(buf, "test-thread-dump") && strstr(buf, "test-wait-dump"), "the thread and wait dumps ran");
}

int main(void) {
    alarm(30);
    parse();
    states();
    live();
    printf("t_stall_log: %d checks, %d failed\n", checks, failed);
    return failed != 0;
}
