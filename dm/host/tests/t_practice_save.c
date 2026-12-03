// Practice saves (practice_save.c, hle_fs.c's save mount): which slot of a pack folder is staged, which files come from the player's save, that the player's
// save is only read, and that each boot (a start, a reset) starts again from the pack while a second mount in one boot keeps what the game wrote.
#include "../hle_fs.c"
#include <assert.h>
#include <removefile.h>
static const uint64_t k_user1[2] = {DM_UID0, DM_UID1};
static const uint32_t k_time[5] = {DM_GAME_SAVE_TIME};

struct dm_flags g_flag; uint64_t g_t0_ns;
uint64_t now_ns(void) { return clock_gettime_nsec_np(CLOCK_MONOTONIC); }
void dm_prof_add(int id, uint64_t ns, uint64_t b) { (void)id; (void)ns; (void)b; }
void dm_guest_write_prepare(void *a, size_t n) { (void)a; (void)n; }

static char g_root[64];
static void put(const char *rel, const void *data, size_t n) {
    char p[1200];
    snprintf(p, sizeof p, "%s/%s", g_root, rel);
    for (char *s = p + strlen(g_root) + 1; *s; s++) if (*s == '/') { *s = 0; mkdir(p, 0755); *s = '/'; }
    FILE *f = fopen(p, "wb"); assert(f);
    assert(fwrite(data, 1, n, f) == n); fclose(f);
}
static void put_text(const char *rel, const char *s) { put(rel, s, strlen(s)); }
// a caption as the game writes it: the header, a Bool type with the autosave flag (autosave < 0: none), a UInt type with the time, then a JPEG's worth of data
static void put_caption(const char *rel, uint32_t magic, int autosave, int y, int mo, int d, int h, int mi, uint32_t data_at) {
    uint32_t b[64] = {magic, 0x2cef21};
    int k = DM_GAME_SAVE_ENTRIES / 4;
    b[k++] = 0; b[k++] = 0;
    b[k++] = 0x11111111; b[k++] = 1;
    if (autosave >= 0) { b[k++] = DM_GAME_SAVE_AUTOSAVE; b[k++] = (uint32_t)autosave; }
    b[k++] = 0; b[k++] = 2;
    int t[5] = {y, mo, d, h, mi};
    for (int i = 0; i < 5; i++) { b[k++] = k_time[i]; b[k++] = (uint32_t)t[i]; }
    b[2] = data_at ? data_at : (uint32_t)k * 4;
    put(rel, b, (size_t)k * 4 + 16);
}
static void put_slot(const char *seg, const char *slot, int autosave, int y, int mo, int d, int h, int mi) {
    char p[256];
    snprintf(p, sizeof p, "%s/%s/caption.sav", seg, slot); put_caption(p, DM_GAME_SAVE_MAGIC, autosave, y, mo, d, h, mi, 0);
    snprintf(p, sizeof p, "%s/%s/progress.sav", seg, slot); put_text(p, slot);
}
static int text_is(const char *rel, const char *want) {
    char p[1200], got[256] = "";
    snprintf(p, sizeof p, "%s/%s", g_root, rel);
    FILE *f = fopen(p, "rb"); if (!f) return 0;
    size_t n = fread(got, 1, sizeof got - 1, f); fclose(f);
    return n == strlen(want) && !memcmp(got, want, n);
}
static int there(const char *rel) { char p[1200]; snprintf(p, sizeof p, "%s/%s", g_root, rel); return !access(p, F_OK); }
static int entries(const char *rel) {
    char p[1200]; snprintf(p, sizeof p, "%s/%s", g_root, rel);
    DIR *d = opendir(p); if (!d) return -1;
    int n = 0; struct dirent *e;
    while ((e = readdir(d))) n += e->d_name[0] != '.';
    closedir(d); return n;
}
static Result write_save(const char *path, const char *s) {
    uint64_t h; Result r = h_fs_CreateFile(path, (int64_t)strlen(s));
    if (r && r != RES_PATH_EXISTS) return r;
    if ((r = h_fs_OpenFile(&h, path, MODE_WRITE))) return r;
    r = h_fs_WriteFile(h, 0, s, strlen(s), NULL);
    h_fs_CloseFile(h); return r;
}
static int read_is(const char *path, const char *want) {
    uint64_t h; size_t got = 0; char out[256] = "";
    if (h_fs_OpenFile(&h, path, MODE_READ)) return 0;
    int ok = !h_fs_ReadFile(&got, h, 0, out, sizeof out - 1); h_fs_CloseFile(h);
    return ok && got == strlen(want) && !memcmp(out, want, got);
}
static int stage(const char *seg) {
    char a[1200], b[1200], c[1200];
    snprintf(a, sizeof a, "%s/%s", g_root, seg); snprintf(b, sizeof b, "%s/save", g_root); snprintf(c, sizeof c, "%s/practice/save", g_root);
    return dm_practice_save_stage(a, b, c);
}

int main(void) {
    char p[1200], q[1200];
    assert(!dm_practice_save_dir("/a/b/save", p, sizeof p) && !strcmp(p, "/a/b/practice/save"));
    assert(!dm_practice_save_dir("/a/b/save//", p, sizeof p) && !strcmp(p, "/a/b/practice/save"));
    assert(!dm_practice_save_dir("save", p, sizeof p) && !strcmp(p, "practice/save"));
    assert(dm_practice_save_dir("/a/b/save", p, 12) == -1);

    strlcpy(g_root, "/private/tmp/t_practice_save.XXXXXX", sizeof g_root); assert(mkdtemp(g_root));
    // the pack's folder: an autosave later than both manual saves, the later manual save in slot_03, a caption of another format, and a whole save's files
    put_slot("pack/seg", "slot_00", 1, 2026, 11, 22, 20, 35);
    put_slot("pack/seg", "slot_02", 0, 2026, 11, 22, 20, 30);
    put_slot("pack/seg", "slot_03", 0, 2026, 11, 22, 20, 31);
    put_caption("pack/seg/slot_04/caption.sav", 0x04030201, 0, 2027, 1, 1, 0, 0, 0);
    put_caption("pack/seg/slot_05/caption.sav", DM_GAME_SAVE_MAGIC, 0, 2027, 1, 1, 0, 0, 0x10000);   // its pairs run past the file
    put_text("pack/seg/slot_03/caption.jpg", "jpg");
    put_text("pack/seg/slot_x1/caption.sav", "not a slot");
    put_text("pack/seg/option.sav", "pack options"); put_text("pack/seg/account.sav", "pack account"); put_text("pack/seg/.DS_Store", "finder");
    put_text("pack/seg/slot_03/._progress.sav", "appledouble");
    // the player's save: their options, a slot of their own, no account file
    put_text("save/option.sav", "my options"); put_slot("save", "slot_01", 0, 2026, 12, 2, 18, 0);

    setenv("DM_SAVE", strcat(strcpy(p, g_root), "/save"), 1);
    snprintf(q, sizeof q, "%s/pack/seg", g_root); setenv("DM_PRACTICE_SAVE", q, 1);
    assert(dm_practice_save_segment() && !strcmp(dm_practice_save_segment(), q));
    assert(h_fs_MountSave("save", k_user1) == RES_OK);
    assert(text_is("practice/save/slot_03/progress.sav", "slot_03") && there("practice/save/slot_03/caption.sav") && text_is("practice/save/slot_03/caption.jpg", "jpg"));
    assert(!there("practice/save/slot_00") && !there("practice/save/slot_02") && !there("practice/save/slot_04") && !there("practice/save/slot_01"));
    assert(!there("practice/save/.DS_Store") && !there("practice/save/slot_03/._progress.sav"));
    assert(text_is("practice/save/option.sav", "my options") && text_is("practice/save/account.sav", "pack account"));
    assert(entries("practice/save") == 3 && !there("practice/save.stage"));
    assert(read_is("save:/slot_03/progress.sav", "slot_03") && read_is("save:/option.sav", "my options"));

    // the game's writes go to the practice save; a second mount in this boot keeps them
    assert(h_fs_CreateDirectory("save:/slot_00") == RES_OK && write_save("save:/slot_00/progress.sav", "autosave") == RES_OK && h_fs_Commit("save") == RES_OK);
    assert(text_is("practice/save/slot_00/progress.sav", "autosave"));
    assert(h_fs_MountSave("again", k_user1) == RES_OK && text_is("practice/save/slot_00/progress.sav", "autosave"));
    // a reset: the next boot starts from the pack again
    dm_fs_reset();
    assert(h_fs_MountSave("save", k_user1) == RES_OK);
    assert(!there("practice/save/slot_00") && text_is("practice/save/slot_03/progress.sav", "slot_03") && entries("practice/save") == 3);
    // the player's save was only read
    assert(entries("save") == 2 && text_is("save/option.sav", "my options") && text_is("save/slot_01/progress.sav", "slot_01"));
    assert(!there("save.work") && !there("save.lock") && there("practice/save.lock"));

    // only autosaves: the latest; no player's save: the pack's files
    put_slot("pack/auto", "slot_00", 1, 2026, 11, 21, 9, 0);
    put_slot("pack/auto", "slot_01", 1, 2026, 11, 21, 10, 0);
    put_text("pack/auto/option.sav", "pack options");
    snprintf(q, sizeof q, "%s/nosave", g_root);
    char a[1200], c[1200];
    snprintf(a, sizeof a, "%s/pack/auto", g_root); snprintf(c, sizeof c, "%s/practice/save", g_root);
    assert(!dm_practice_save_stage(a, q, c));
    assert(text_is("practice/save/slot_01/progress.sav", "slot_01") && !there("practice/save/slot_00") && text_is("practice/save/option.sav", "pack options"));
    // a folder with no slot: an error, and the practice save left empty
    put_text("pack/empty/option.sav", "pack options");
    assert(stage("pack/empty") == -1 && entries("practice/save") == 0 && !there("practice/save.stage"));
    assert(stage("pack/missing") == -1 && entries("practice/save") == 0);
    // never into the player's save
    snprintf(q, sizeof q, "%s/save", g_root);
    assert(dm_practice_save_stage(a, q, q) == -1 && entries("save") == 2);

    removefile(g_root, NULL, REMOVEFILE_RECURSIVE);
    puts("t_practice_save: OK (the practice slot, the player's files, a reset starts from the pack, the player's save untouched)");
    return 0;
}
