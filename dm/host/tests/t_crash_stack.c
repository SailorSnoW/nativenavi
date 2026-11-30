// crash.c's stack dump and scan read through vm_read_overwrite: at a guard page above or below sp they print "?" or stop, and never fault (nxnative issue #3482)
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#include "../dm.h"
void crash_dump_stack(FILE *f, uint64_t fp, uint64_t sp);

static int checks, failed;
static void expect_has(const char *name, const char *got, const char *want) {
    checks++;
    if (!got || !strstr(got, want)) { failed++; fprintf(stderr, "✗ %s: missing '%s' in:\n%s\n", name, want, got ? got : "(no output)"); }
}
static char *dump(uint64_t sp) {
    char *buf = NULL; size_t len = 0;
    FILE *f = open_memstream(&buf, &len);
    if (!f) return NULL;
    crash_dump_stack(f, sp, sp);
    fclose(f);
    return buf;
}
int main(void) {
    size_t pg = (size_t)getpagesize();
    uint8_t *blk = mmap(NULL, pg * 3, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (blk == MAP_FAILED || mprotect(blk, pg, PROT_NONE) || mprotect(blk + pg * 2, pg, PROT_NONE)) { perror("guard pages"); return 2; }
    uint8_t *lo = blk + pg, *hi = blk + pg * 2;
    static _Alignas(16) uint8_t image[0x10000];
    module_t mod = {.name = "main", .base = image, .size = sizeof image};
    g_mod = &mod; g_nmod = 1;
    uint64_t base = (uint64_t)(uintptr_t)image;

    // sp at the top of a big stack (top - 16): the scan meets the upper guard at +16
    *(uint64_t *)(hi - 32) = base + 0x1234;
    *(uint64_t *)(hi - 8) = base + 0x8e50;
    char *s = dump((uint64_t)(uintptr_t)(hi - 16));
    expect_has("top of the stack, below sp", s, "[-16]main+0x1234");
    expect_has("top of the stack, above sp", s, "[+8]main+0x8e50\n");
    free(s);

    // sp 16 bytes above the lower guard: the words below it in the guard print "?"
    memset(lo, 0, pg);
    *(uint64_t *)(lo + 8) = base + 0x2000;
    *(uint64_t *)(lo + 40) = base + 0x3000;
    s = dump((uint64_t)(uintptr_t)(lo + 16));
    expect_has("lower guard", s, "\n[dm]   ? ? ? ?");
    expect_has("lower guard, below sp", s, "[-8]main+0x2000");
    expect_has("lower guard, above sp", s, "[+24]main+0x3000\n");
    free(s);

    // sp inside the lower guard (an overflow): the guard is skipped, the live stack above still scanned
    memset(lo, 0, pg);
    *(uint64_t *)(lo + 16) = base + 0x4000;
    s = dump((uint64_t)(uintptr_t)(lo - 32));
    expect_has("overflow", s, "\n[dm]   ? ? ? ?");
    expect_has("overflow, above the guard", s, "[+48]main+0x4000\n");
    free(s);

    // sp below 0x100: no address wraps below zero
    s = dump(0x20);
    expect_has("tiny sp", s, "[dm] stack scan sp=0x20:\n");
    free(s);

    g_mod = NULL; g_nmod = 0;
    munmap(blk, pg * 3);
    printf("crash stack dump at guard pages: %d checks, %d failed %s\n", checks, failed, failed ? "✗" : "✓");
    return failed != 0;
}
