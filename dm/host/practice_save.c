// Practice saves (the game's note, "Practice saves"). With DM_PRACTICE_SAVE naming a folder of a save pack, a copy of a whole save, the game's save mount
// (hle_fs.c) goes to <parent of DM_SAVE>/practice/save, and before the first mount of each boot (the start, a reset) the host fills that folder again: the
// pack folder's practice slot and the files of the whole save, the player's own where they have them (their options). So every boot starts from the
// pack's save, and the player's save is only read. The slot is the profile's (saves.tsv): one whose caption is not an autosave, the latest by its time.
// The pack is downloaded data: only regular files are copied, and a caption is read within its own size.
#include "dm.h"
#include "practice_save.h"
#include <copyfile.h>
#include <dirent.h>
#include <removefile.h>
#include <sys/stat.h>
#include <unistd.h>

static const uint32_t g_time[5] = {DM_GAME_SAVE_TIME};
enum { CAPTION_MAX = 1 << 20 };

const char *dm_practice_save_segment(void) {
    const char *s = getenv("DM_PRACTICE_SAVE");
    return s && *s ? s : NULL;
}

int dm_practice_save_dir(const char *save, char *out, size_t n) {
    size_t len = strlen(save);
    while (len > 1 && save[len - 1] == '/') len--;
    size_t cut = len;
    while (cut && save[cut - 1] != '/') cut--;
    int w = cut ? snprintf(out, n, "%.*spractice/save", (int)cut, save) : snprintf(out, n, "practice/save");
    return w < 0 || (size_t)w >= n ? -1 : 0;
}

// 1 when it is a caption: *autosave 1, 0, or -1 when it does not say; *when the year, month, day, hour and minute as one ordered number (0 without them)
static int caption_read(const char *path, int *autosave, uint64_t *when) {
    FILE *f = fopen(path, "rb");
    if (!f) return 0;
    uint32_t h[3], *p = NULL, n = 0;
    int ok = fread(h, 4, 3, f) == 3 && h[0] == DM_GAME_SAVE_MAGIC && h[2] >= DM_GAME_SAVE_ENTRIES && h[2] <= CAPTION_MAX;
    if (ok) n = (h[2] - DM_GAME_SAVE_ENTRIES) / 8 * 2;
    ok = ok && (p = malloc(n * 4 + 4)) && !fseek(f, DM_GAME_SAVE_ENTRIES, SEEK_SET) && fread(p, 4, n, f) == n;
    fclose(f);
    uint32_t t[5] = {0};
    int have = 0;
    *autosave = -1;
    for (uint32_t i = 0; ok && i < n; i += 2) {
        if (p[i] == DM_GAME_SAVE_AUTOSAVE) *autosave = p[i + 1] != 0;
        for (int k = 0; k < 5; k++)
            if (p[i] == g_time[k]) { t[k] = p[i + 1]; have |= 1 << k; }
    }
    free(p);
    *when = have == 31 ? ((((uint64_t)t[0] * 13 + t[1]) * 32 + t[2]) * 24 + t[3]) * 60 + t[4] : 0;
    return ok;
}

static int is_slot(const char *name) {
    size_t k = strlen(DM_GAME_SAVE_SLOT);
    if (!k || strncmp(name, DM_GAME_SAVE_SLOT, k) || !name[k]) return 0;
    for (const char *s = name + k; *s; s++) if (*s < '0' || *s > '9') return 0;
    return 1;
}
static int is_dir(const char *p) { struct stat st; return !lstat(p, &st) && S_ISDIR(st.st_mode); }
static int is_file(const char *p) { struct stat st; return !lstat(p, &st) && S_ISREG(st.st_mode); }
// Finder's and AppleDouble's files that a copied pack picks up
static int foreign(const char *name) { return !strcmp(name, ".DS_Store") || !strncmp(name, "._", 2); }

typedef struct { char name[256]; int autosave; uint64_t when; } slot_pick;
// a manual save before an autosave or a caption that does not say, then the later, then the higher slot
static int better(const slot_pick *a, const slot_pick *b) {
    if ((a->autosave == 0) != (b->autosave == 0)) return a->autosave == 0;
    if (a->when != b->when) return a->when > b->when;
    return strcmp(a->name, b->name) > 0;
}
// 1 with *best, 0 when no slot has a caption, -1 when segment cannot be read
static int pick_slot(const char *segment, slot_pick *best) {
    DIR *d = opendir(segment);
    if (!d) return -1;
    int found = 0;
    struct dirent *e;
    char p[1400];
    while ((e = readdir(d))) {
        slot_pick s = {0};
        if (!is_slot(e->d_name) || strlen(e->d_name) >= sizeof s.name) continue;
        snprintf(p, sizeof p, "%s/%s", segment, e->d_name);
        if (!is_dir(p)) continue;
        snprintf(p, sizeof p, "%s/%s/%s", segment, e->d_name, DM_GAME_SAVE_CAPTION);
        if (!caption_read(p, &s.autosave, &s.when)) continue;
        strlcpy(s.name, e->d_name, sizeof s.name);
        if (!found || better(&s, best)) *best = s;
        found = 1;
    }
    closedir(d);
    return found;
}

// src's regular files, not its folders, into dst; one dst has already is kept unless replace. 0 (also when src does not exist), or -1 with errno
static int copy_files(const char *src, const char *dst, int replace, int *copied) {
    DIR *d = opendir(src);
    if (!d) return errno == ENOENT ? 0 : -1;
    struct dirent *e;
    char a[1400], b[1400];
    int rc = 0;
    while (!rc && (e = readdir(d))) {
        if (foreign(e->d_name)) continue;
        snprintf(a, sizeof a, "%s/%s", src, e->d_name);
        snprintf(b, sizeof b, "%s/%s", dst, e->d_name);
        if (!is_file(a) || (!replace && !access(b, F_OK))) continue;
        if (copyfile(a, b, NULL, COPYFILE_ALL | COPYFILE_CLONE | COPYFILE_UNLINK)) rc = -1;
        else if (copied) ++*copied;
    }
    int err = errno;
    closedir(d);
    errno = err;
    return rc;
}

static void mkdir_parents(const char *path) {
    char p[1100];
    strlcpy(p, path, sizeof p);
    for (char *s = p + 1; *s; s++)
        if (*s == '/') { *s = 0; mkdir(p, 0755); *s = '/'; }
}

int dm_practice_save_stage(const char *segment, const char *player, const char *dst) {
    char stage[1100], slot_src[1400], slot_dst[1400];
    if (!*DM_GAME_SAVE_SLOT) {
        LOG("[RED] practice save: this game's profile has no saves.tsv, so %s cannot be staged: the practice save folder %s is mounted as it is", segment, dst);
        return -1;
    }
    if (snprintf(stage, sizeof stage, "%s.stage", dst) >= (int)sizeof stage) {
        LOG("[RED] practice save: the practice save folder's path %s is too long: nothing is staged", dst);
        return -1;
    }
    struct stat ps, ds;
    if (!stat(player, &ps) && !stat(dst, &ds) && ps.st_dev == ds.st_dev && ps.st_ino == ds.st_ino) {
        LOG("[RED] practice save: %s is the player's save %s: nothing is staged there", dst, player);
        return -1;
    }
    slot_pick s;
    const char *why = NULL;
    int files = 0, err = 0;
    mkdir_parents(stage);
    removefile(stage, NULL, REMOVEFILE_RECURSIVE);
    int picked = pick_slot(segment, &s);
    if (picked < 0) { why = "the folder cannot be read"; err = errno; }
    else if (!picked) { why = "it has no slot whose " DM_GAME_SAVE_CAPTION " is a save's caption"; err = ENOENT; }
    else if (mkdir(stage, 0755)) { why = "the staging folder cannot be made"; err = errno; }
    else {
        snprintf(slot_src, sizeof slot_src, "%s/%s", segment, s.name);
        snprintf(slot_dst, sizeof slot_dst, "%s/%s", stage, s.name);
        if (mkdir(slot_dst, 0755) || copy_files(slot_src, slot_dst, 1, NULL)) { why = "its slot cannot be copied"; err = errno; }
        else if (copy_files(player, stage, 1, &files)) { why = "the player's save cannot be read"; err = errno; }
        else if (copy_files(segment, stage, 0, NULL)) { why = "its files cannot be copied"; err = errno; }
        else if (lstat(dst, &ds) ? rename(stage, dst) : renamex_np(stage, dst, RENAME_SWAP)) { why = "the practice save folder cannot be replaced"; err = errno; }
    }
    if (why) {
        removefile(stage, NULL, REMOVEFILE_RECURSIVE);
        if (is_dir(dst)) removefile(dst, NULL, REMOVEFILE_RECURSIVE | REMOVEFILE_KEEP_PARENT);
        LOG("[RED] practice save %s: %s (errno=%d): the practice save folder %s is left empty, so the game starts with no save", segment, why, err, dst);
        return -1;
    }
    removefile(stage, NULL, REMOVEFILE_RECURSIVE);   // the previous practice save, swapped out
    uint64_t w = s.when;
    LOG("practice save: %s: %s (%s, %04llu-%02llu-%02llu %02llu:%02llu) staged into %s with %d file%s of the player's save", segment, s.name,
        s.autosave == 0 ? "a manual save" : s.autosave > 0 ? "an autosave: the folder has no manual save" : "its caption does not say whether it is an autosave",
        (unsigned long long)(w / 599040), (unsigned long long)(w / 46080 % 13), (unsigned long long)(w / 1440 % 32), (unsigned long long)(w / 60 % 24),
        (unsigned long long)(w % 60), dst, files, files == 1 ? "" : "s");
    return 0;
}
