// Mods folder unit test (hle_mods.c, with its Rust half): discovery and order.txt, the RomFS overlay list, .pchtxt and IPS32 files with the
// NSO header shift, build ID matching, and the refusals that keep the rewriter's work intact. Expectations are written by hand; the parsers'
// and the instruction check's own cases are in rust/src/mods.rs.
#include "../hle_mods.c"
#include "t_files.h"
#include <libkern/OSCacheControl.h>
#include <pthread.h>
#include <sys/mman.h>
#include <unistd.h>

static pthread_key_t g_test_k18;
static int g_clobber_ran;
static void clobber_k18(void) { g_clobber_ran++; pthread_setspecific(g_test_k18, (void *)0xDEADull); }

static char live_overlay[4096];
void dm_fs_overlay_set(const char *list) { strlcpy(live_overlay, list, sizeof live_overlay); }
static module_t mods[2]; module_t *g_mod = mods; int g_nmod = 2;
static int fails;
#define CHECK(c, what) do { if (!(c)) { fails++; printf("FAIL %s (line %d)\n", what, __LINE__); } } while (0)

static void put(const char *path, const void *data, size_t n) {
    if (t_mkdirs_for(path)) exit(2);
    FILE *f = fopen(path, "wb");
    if (!f || fwrite(data, 1, n, f) != n) exit(2);
    fclose(f);
}
static void puts_file(const char *path, const char *text) { put(path, text, strlen(text)); }
static uint32_t word_at(const module_t *m, uint64_t off) { uint32_t w; memcpy(&w, m->base + off, 4); return w; }

#define BUILD "0123456789abcdef0123456789abcdef"
#define NOP 0xD503201Fu

int main(void) {
    CHECK(dm_mods_bid_matches("0123456789ABCDEF0123456789ABCDEF", BUILD), "build ID, upper case");
    CHECK(dm_mods_bid_matches(BUILD "00000000", BUILD), "build ID with the zero tail of a 20-byte one");
    CHECK(dm_mods_bid_matches("0123456789abcdef", "0123456789abcdef0000000000000000"), "build ID with its zeros cut");
    CHECK(!dm_mods_bid_matches("0123456789abcdef", BUILD), "a cut build ID whose tail is not zero");
    CHECK(!dm_mods_bid_matches("1123456789abcdef0123456789abcdef", BUILD), "another build");

    const char *tmp = getenv("TMPDIR"); char base[1024], p[1536];
    snprintf(base, sizeof base, "%s/t_mods.%d", tmp && *tmp ? tmp : "/tmp", (int)getpid());
    char tid[17]; snprintf(tid, sizeof tid, "%016llX", (unsigned long long)DM_GAME_PROGRAM_ID);

    snprintf(p, sizeof p, "%s/mods/Alpha/romfs/a.bin", base); puts_file(p, "a");
    snprintf(p, sizeof p, "%s/mods/Alpha/exefs/x.txt", base); puts_file(p, "");
    snprintf(p, sizeof p, "%s/mods/Beta/atmosphere/contents/%s/romfs/b.bin", base, tid); puts_file(p, "b");
    snprintf(p, sizeof p, "%s/mods/Gamma/romfs/c.bin", base); puts_file(p, "c");
    snprintf(p, sizeof p, "%s/mods/Off/romfs/d.bin", base); puts_file(p, "d");
    snprintf(p, sizeof p, "%s/mods/Pack/Blue/romfs/t.bin", base); puts_file(p, "1");
    snprintf(p, sizeof p, "%s/mods/Pack/Red/romfs/t.bin", base); puts_file(p, "2");
    snprintf(p, sizeof p, "%s/mods/Bundle/Hud/romfs/UI/hud.bin", base); puts_file(p, "5");
    snprintf(p, sizeof p, "%s/mods/Bundle/Music/romfs/Sound/a.bin", base); puts_file(p, "6");
    snprintf(p, sizeof p, "%s/mods/Bundle/Music2/romfs/Sound/a.bin", base); puts_file(p, "7");
    snprintf(p, sizeof p, "%s/mods/Tunics/Green/romfs/t.bin", base); puts_file(p, "3");
    snprintf(p, sizeof p, "%s/mods/Tunics/Pink/romfs/t.bin", base); puts_file(p, "4");
    snprintf(p, sizeof p, "%s/mods/order.txt", base); puts_file(p, "Gamma\n# Off\nMissing\nTunics/Pink\nTunics/Green\n");

    snprintf(p, sizeof p, "%s/mods/Alpha/exefs/patch.pchtxt", base);
    puts_file(p, "@nsobid-0123456789ABCDEF0123456789ABCDEF00000000\n@flag offset_shift 0x100\n// a comment\n@enabled\n"
                 "00000010 1F2003D5 // nop\n00004000 \"hi\\0\"\n@disabled\n00000020 1F2003D5\n@enabled\n00000030 C0035FD6\n@stop\n00000040 1F2003D5\n");
    snprintf(p, sizeof p, "%s/mods/Beta/atmosphere/exefs_patches/set/" BUILD ".ips", base);
    static const uint8_t ips[] = {'I','P','S','3','2', 0,0,0x01,0x10, 0,4, 0xC0,0x03,0x5F,0xD6, 0,0,0x41,0x08, 0,0, 0,3, 0xAB, 'E','E','O','F'};
    put(p, ips, sizeof ips);
    snprintf(p, sizeof p, "%s/mods/Gamma/exefs/x18.pchtxt", base);
    puts_file(p, "@nsobid-" BUILD "\n@flag offset_shift 0x100\n00000050 1F2003D5\n00000054 F20300AA\n");
    snprintf(p, sizeof p, "%s/mods/Gamma/exefs/moved.pchtxt", base);
    puts_file(p, "@nsobid-" BUILD "\n00000180 1F2003D5\n");
    snprintf(p, sizeof p, "%s/mods/Gamma/exefs/other.pchtxt", base);
    puts_file(p, "@nsobid-FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF\n00000100 1F2003D5\n");
    // offset 0 shifted to -0x100 with 0x201 bytes: the patch's end wraps past 2^64 to 1
    static char wrap[1200]; int wn = snprintf(wrap, sizeof wrap, "@nsobid-" BUILD "\n@flag offset_shift -0x100\n00000000 ");
    for (int k = 0; k < 0x201; k++) wn += snprintf(wrap + wn, sizeof wrap - (size_t)wn, "EE");
    snprintf(p, sizeof p, "%s/mods/Gamma/exefs/wrap.pchtxt", base); puts_file(p, wrap);
    snprintf(p, sizeof p, "%s/dm/main.changed.tsv", base);
    puts_file(p, "# BUILD_ID " BUILD "\n80\t8\n");

    char check[1536]; snprintf(check, sizeof check, "%s/check.tsv", base); setenv("DM_MODS_CHECK", check, 1);
    snprintf(p, sizeof p, "%s/mods", base); setenv("DM_MODS", p, 1);
    setenv("DM_ROMFS_OVERLAY", "/explicit", 1);
    dm_mods_init();

    CHECK(g_nmods == 7 && !strcmp(g_mods[0].name, "Gamma") && !strcmp(g_mods[1].name, "Tunics/Pink") && !strcmp(g_mods[2].name, "Alpha") && !strcmp(g_mods[3].name, "Beta")
          && !strcmp(g_mods[4].name, "Bundle/Hud") && !strcmp(g_mods[5].name, "Bundle/Music") && !strcmp(g_mods[6].name, "Pack/Blue"),
          "order: order.txt first, then by name, Off left out; a pack's mods that share no file are all on, of those that replace the same file one");
    CHECK(dm_mods_count() == 11, "every mod and variant is listed");
    for (int i = 0; i < dm_mods_count(); i++) {
        if (!strcmp(dm_mods_name(i), "Bundle/Hud")) CHECK(!dm_mods_exclusive(i), "a pack's mod with files of its own is no alternative");
        if (!strcmp(dm_mods_name(i), "Bundle/Music2")) CHECK(dm_mods_exclusive(i) && !dm_mods_on(i), "two of a pack with the same file are alternatives");
    }
    char want[4096]; snprintf(want, sizeof want, "/explicit:%s/mods/Gamma/romfs:%s/mods/Tunics/Pink/romfs:%s/mods/Alpha/romfs:%s/mods/Beta/atmosphere/contents/%s/romfs:%s/mods/Bundle/Hud/romfs:%s/mods/Bundle/Music/romfs:%s/mods/Pack/Blue/romfs", base, base, base, base, tid, base, base, base);
    const char *overlay = getenv("DM_ROMFS_OVERLAY");
    CHECK(overlay && !strcmp(overlay, want), "overlay list: the explicit folder, then the mods in order");
    CHECK(g_npfiles == 6, "six patch files found");

    module_t *m = &mods[0];
    strcpy(m->name, "main"); strcpy(m->build_id, BUILD);
    m->text_end = 0x4000; m->key_page_off = 0x8000;
    enum { GUARD = 0x400 };
    uint8_t *guard = malloc(GUARD + 0x8000); memset(guard, 0x77, GUARD);
    m->base = guard + GUARD;
    for (uint64_t a = 0; a < 0x4000; a += 4) { uint32_t w = 0xAA0103E0; memcpy(m->base + a, &w, 4); }
    memset(m->base + 0x4000, 0x55, 0x4000);
    strcpy(mods[1].name, "sdk"); strcpy(mods[1].build_id, "99999999999999999999999999999999");
    snprintf(p, sizeof p, "%s/dm", base);
    dm_mods_patch_module(m, p);
    dm_mods_report_unmatched();

    CHECK(word_at(m, 0x30) == 0xD65F03C0, "pchtxt: a patch after @enabled");
    CHECK(word_at(m, 0x20) == 0xAA0103E0, "pchtxt: a patch after @disabled is left out");
    CHECK(word_at(m, 0x40) == 0xAA0103E0, "pchtxt: a patch after @stop is left out");
    CHECK(!memcmp(m->base + 0x4000, "hi\0\x55", 4), "pchtxt: a string with an escaped terminator");
    CHECK(word_at(m, 0x10) == NOP, "the higher mod's patch wins where two overlap (Alpha's nop over Beta's ret)");
    CHECK(m->base[0x4008] == 0xAB && m->base[0x400A] == 0xAB && m->base[0x400B] == 0x55, "IPS32: a run-length record");
    CHECK(word_at(m, 0x50) == 0xAA0103E0 && word_at(m, 0x54) == 0xAA0103E0, "a file with an x18 instruction is refused whole");
    CHECK(word_at(m, 0x80) == 0xAA0103E0, "a patch over a word the rewriter moved is refused");
    int guard_kept = 1; for (int k = 0; k < GUARD; k++) guard_kept &= guard[k] == 0x77;
    CHECK(guard_kept && m->base[0] == 0xE0, "a patch whose end wraps past 2^64 writes nothing before or in the image");

    fflush(g_check);
    size_t cn; char *ct = (char *)read_file(check, &cn);
    CHECK(ct && strstr(ct, "\trefused\tGamma\t") && strstr(ct, "x18.pchtxt\t") && strstr(ct, "\nrec\t50\t1f2003d5\nrec\t54\tf20300aa\n"), "DM_MODS_CHECK: a refused file with its patches as image offsets");
    CHECK(ct && strstr(ct, "\tapplied\tAlpha\t") && strstr(ct, "\nrec\t4000\t686900\n"), "DM_MODS_CHECK: an applied file with its patches");
    CHECK(ct && strstr(ct, "\tinvalid\tGamma\t") && strstr(ct, "wrap.pchtxt\t") && strstr(ct, "\tlies outside the module's image\n"), "DM_MODS_CHECK: a patch whose end wraps is invalid");
    CHECK(ct && strstr(ct, "file\tmain\t" BUILD "\tapplied\tBeta\t") < strstr(ct, "\tapplied\tAlpha\t"), "DM_MODS_CHECK: the files in the order they are applied, the lowest priority first");
    free(ct);

    char sha[65], q[1536], list[6000]; size_t fn; uint8_t *fb;
    snprintf(q, sizeof q, "%s/mods/Gamma/exefs/x18.pchtxt", base); fb = read_file(q, &fn); sha256_hex(fb, fn, sha); free(fb);
    char abc[65]; sha256_hex((const uint8_t *)"abc", 3, abc);
    CHECK(!strcmp(abc, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"), "SHA-256 of \"abc\"");
    int o = snprintf(list, sizeof list, "baked\t%s\t%s\n", sha, q);
    snprintf(q, sizeof q, "%s/mods/Gamma/exefs/moved.pchtxt", base); fb = read_file(q, &fn); sha256_hex(fb, fn, sha); free(fb);
    o += snprintf(list + o, sizeof list - (size_t)o, "refused\t%s\t%s\tit patches a place where the rewriter has a cut\n", sha, q);
    snprintf(q, sizeof q, "%s/mods/Alpha/exefs/patch.pchtxt", base);
    o += snprintf(list + o, sizeof list - (size_t)o, "baked\t%064d\t%s\nbaked\t%064d\t%s/mods/Gone/exefs/gone.pchtxt\n", 0, q, 0, base);
    snprintf(p, sizeof p, "%s/dm2/main.mods.tsv", base); puts_file(p, list);
    snprintf(p, sizeof p, "%s/dm2/main.changed.tsv", base); puts_file(p, "# BUILD_ID " BUILD "\n");
    for (uint64_t a = 0; a < 0x4000; a += 4) { uint32_t w = 0xAA0103E0; memcpy(m->base + a, &w, 4); }
    snprintf(p, sizeof p, "%s/dm2", base);
    int nbaked = 0; baked_t *bl = baked_read(m, p, &nbaked);
    CHECK(bl && nbaked == 4 && !bl[0].refused && bl[1].refused && strstr(bl[1].why, "a cut") && strstr(bl[3].path, "gone.pchtxt"), "the rewritten module's list of patch files");
    free(bl);
    dm_mods_patch_module(m, p);
    CHECK(word_at(m, 0x50) == 0xAA0103E0 && word_at(m, 0x54) == 0xAA0103E0, "a file the module was rewritten with is not applied again");
    CHECK(word_at(m, 0x80) == 0xAA0103E0, "a file the rewriter refused is not applied");
    CHECK(word_at(m, 0x30) == 0xAA0103E0 && word_at(m, 0x10) == 0xD65F03C0, "a file that changed after the rewrite is not applied over it; one outside the list still is (Beta's ret)");
    fflush(g_check);
    ct = (char *)read_file(check, &cn);
    CHECK(ct && strstr(ct, "\tbaked\tGamma\t") && strstr(ct, "\trewriter-refused\tGamma\t"), "DM_MODS_CHECK on a rewritten module: what is in it and what the rewriter refused");
    free(ct);

    // A built-in set (the practice tools' IPS, hle_practice.c): its folder's other files are not patch files and not refused code modules; it goes before
    // the mods folder's files, so it wins where they overlap; code it writes into the padding between the text and the read-only data (a code cave) is checked as code
    static const uint8_t good[] = {'I','P','S','3','2', 0,0,0x42,0x00, 0,4, 0x1F,0x20,0x03,0xD5, 0,0,0x01,0x10, 0,4, 0x01,0x00,0x00,0x14, 'E','E','O','F'};
    static const uint8_t bad[] = {'I','P','S','3','2', 0,0,0x42,0x04, 0,4, 0x01,0x00,0x00,0xD4, 'E','E','O','F'};
    snprintf(p, sizeof p, "%s/practice/" BUILD "00000000.ips", base); put(p, good, sizeof good);
    snprintf(p, sizeof p, "%s/practice/subsdk9.patched.bin", base); puts_file(p, "");
    snprintf(p, sizeof p, "%s/practice/subsdk9.fixups.tsv", base); puts_file(p, "");
    snprintf(p, sizeof p, "%s/bad/" BUILD ".ips", base); put(p, bad, sizeof bad);
    snprintf(p, sizeof p, "%s/dm3/main.changed.tsv", base); puts_file(p, "# BUILD_ID " BUILD "\n80\t8\n");
    int before = g_npfiles;
    snprintf(p, sizeof p, "%s/practice", base); dm_mods_add_builtin("practice tools", p);
    CHECK(g_npfiles == before + 1 && strstr(g_pfiles[0].path, "/practice/") && g_mods[g_pfiles[0].mod].builtin, "a built-in set: its one patch file, first in the list");
    snprintf(p, sizeof p, "%s/bad", base); dm_mods_add_builtin("bad", p);
    for (uint64_t a = 0; a < 0x4000; a += 4) { uint32_t w = 0xAA0103E0; memcpy(m->base + a, &w, 4); }
    memset(m->base + 0x4000, 0x55, 0x4000);
    m->ro_off = 0x5000;
    snprintf(p, sizeof p, "%s/dm3", base);
    dm_mods_patch_module(m, p);
    CHECK(word_at(m, 0x10) == 0x14000001, "a built-in set wins over the mods folder's patch at the same place");
    CHECK(word_at(m, 0x4100) == NOP, "a plain instruction in the code cave is applied");
    CHECK(word_at(m, 0x4104) == 0x55555555, "an svc in the code cave is refused");
    CHECK(!memcmp(m->base + 0x4000, "hi\0", 3), "bytes in the cave that are no instruction the rewriter replaces still apply (Alpha's string)");
    m->ro_off = 0;

    int green = -1, pink = -1;
    for (int i = 0; i < dm_mods_count(); i++) { if (!strcmp(dm_mods_name(i), "Tunics/Green")) green = i; if (!strcmp(dm_mods_name(i), "Tunics/Pink")) pink = i; }
    CHECK(green >= 0 && pink >= 0 && dm_mods_on(pink) && !dm_mods_on(green), "the pack's listed variants");
    dm_mods_set(green, 1);
    CHECK(dm_mods_on(green) && !dm_mods_on(pink) && !dm_mods_edited(), "turning a variant on turns its pack's other one off; a romfs-only mod needs no restart");
    snprintf(want, sizeof want, "/explicit:%s/mods/Gamma/romfs:%s/mods/Tunics/Green/romfs:%s/mods/Alpha/romfs:%s/mods/Beta/atmosphere/contents/%s/romfs:%s/mods/Bundle/Hud/romfs:%s/mods/Bundle/Music/romfs:%s/mods/Pack/Blue/romfs", base, base, base, base, tid, base, base, base);
    CHECK(!strcmp(live_overlay, want), "the running game's overlay list follows the choice, in order");
    for (int i = 0; i < dm_mods_count(); i++) if (!strcmp(dm_mods_name(i), "Alpha")) dm_mods_set(i, 0);
    CHECK(dm_mods_edited() && !strstr(live_overlay, "Alpha"), "a mod with an exefs folder: its romfs goes at once, the rest waits for a restart");
    snprintf(p, sizeof p, "%s/mods/order.txt", base);
    size_t on; char *text = (char *)read_file(p, &on);
    CHECK(text && strstr(text, "\n# Tunics/Pink\nTunics/Green\n") && strstr(text, "\n# Pack/Red\n"), "order.txt is rewritten with the choice");
    free(text);

    // Load-time x18 save/restore trampolines (e.g. sloperinaGZ 0.0.18's trail_stub): execute the rewritten stub on Apple silicon
    // and verify it saves/restores the K18 thread slot without executing raw x18 instructions.
#ifdef __aarch64__
    {
        CHECK(!pthread_key_create(&g_test_k18, NULL), "create test K18 pthread key");
        uint32_t stub[] = {
            0xD10243FFu,   // sub sp, sp, #0x90
            0xA9087BF2u,   // stp x18, x30, [sp, #0x80]
            0xD63F0000u,   // blr x0
            0xA9487BF2u,   // ldp x18, x30, [sp, #0x80]
            0xF94043E0u,   // ldr x0, [sp, #0x80]
            0x910243FFu,   // add sp, sp, #0x90
            0xD65F03C0u,   // ret
        };
        uint8_t ips_tramp[5 + 4 + 2 + sizeof stub + 4];
        memcpy(ips_tramp, "IPS32", 5);
        uint32_t rec_off = 0x100 + 0x4100;   // code cave at 0x4100
        ips_tramp[5] = (uint8_t)(rec_off >> 24); ips_tramp[6] = (uint8_t)(rec_off >> 16);
        ips_tramp[7] = (uint8_t)(rec_off >> 8);  ips_tramp[8] = (uint8_t)rec_off;
        ips_tramp[9] = 0; ips_tramp[10] = (uint8_t)sizeof stub;
        memcpy(ips_tramp + 11, stub, sizeof stub);
        memcpy(ips_tramp + 11 + sizeof stub, "EEOF", 4);
        #define BUILD_TRAMP "abcdef0123456789abcdef0123456789"
        snprintf(p, sizeof p, "%s/tramp/" BUILD_TRAMP ".ips", base); put(p, ips_tramp, sizeof ips_tramp);
        snprintf(p, sizeof p, "%s/tramp", base); dm_mods_add_builtin("tramp", p);
        CHECK(dm_mods_has_for_build(BUILD_TRAMP), "dm_mods_has_for_build sees the built-in patch");
        uint8_t *img = mmap(NULL, 0xC000, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
        CHECK(img != MAP_FAILED, "mmap trampoline test image");
        module_t mt = {0};
        strcpy(mt.name, "main"); strcpy(mt.build_id, BUILD_TRAMP);
        mt.base = img; mt.size = 0xC000; mt.text_end = 0x4000; mt.ro_off = 0x5000; mt.key_page_off = 0x8000;
        mt.mod_tramp_off = 0x8000; mt.mod_tramp_end = 0xC000;
        mt.k18_off = (uint32_t)(g_test_k18 * 8);
        snprintf(p, sizeof p, "%s/dm3", base);
        dm_mods_patch_module(&mt, p);
        CHECK(mt.mod_tramp_off == 0x8000 + 2 * 28, "two x18 trampolines emitted (stp + ldp)");
        CHECK((word_at(&mt, 0x4104) & 0xFC000000u) == 0x14000000u && (word_at(&mt, 0x410C) & 0xFC000000u) == 0x14000000u, "stp and ldp replaced by branches");
        CHECK(!mprotect(img, 0xC000, PROT_READ | PROT_EXEC), "mprotect trampoline test image RX");
        sys_icache_invalidate(img, 0xC000);
        void *want_k18 = (void *)0x1122334455667788ull;
        pthread_setspecific(g_test_k18, want_k18);
        g_clobber_ran = 0;
        uint64_t (*fn)(void (*)(void)) = (uint64_t (*)(void (*)(void)))(img + 0x4100);
        uint64_t saved_slot = fn(clobber_k18);
        CHECK(g_clobber_ran == 1, "trampolined stub called its callee");
        CHECK(saved_slot == (uint64_t)(uintptr_t)want_k18, "stp x18 trampoline saved the K18 thread slot onto the stack");
        CHECK(pthread_getspecific(g_test_k18) == want_k18, "ldp x18 trampoline restored K18 after the callee clobbered it");
        munmap(img, 0xC000);
        pthread_key_delete(g_test_k18);
    }
#endif

    if (t_rmtree(base)) fails++;
    printf(fails ? "t_mods: %d FAILED\n" : "t_mods: ok\n", fails);
    return fails != 0;
}
