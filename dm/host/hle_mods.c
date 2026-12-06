// Emulator-style mods (DM_MODS, default <DM_ROOT>/mods): RomFS overlay folders and load-time exefs patches
#include "dm.h"
#include "mods_rs.h"
#include <CommonCrypto/CommonDigest.h>
#include <ctype.h>
#include <dirent.h>
#include <strings.h>
#include <sys/stat.h>

#define MOD_MAX 64
#define PFILE_MAX 256
#define PATCH_FILE_MAX (16u << 20)
#define NSO_HEADER 0x100

typedef struct { char name[256]; char dir[1024]; char root[1024]; int builtin; } mod_t;
typedef struct { char path[1536]; char bid[65]; int mod, ips; } pfile_t;
typedef struct { dm_mods_rec *r; uint8_t *data; int n; } recs_t;
typedef struct { const module_t *m; uint64_t off, len; int mod; } applied_t;
typedef struct { char path[1536], sha[65], why[400]; int refused, seen; } baked_t;

static mod_t g_mods[MOD_MAX];
static int g_nmods;
static pfile_t g_pfiles[PFILE_MAX];
static int g_npfiles;
static applied_t *g_applied;
static int g_napplied, g_applied_cap;
typedef struct { char name[256]; char romfs[1300]; int on, at_start; } mod_entry;
static mod_entry g_all[MOD_MAX * 4];
static int g_nall, g_edited;
static char g_overlay_first[4096];
static char g_base[1024];
static FILE *g_check;

static int is_dir(const char *p) { struct stat st; return !stat(p, &st) && S_ISDIR(st.st_mode); }
static int is_hex(char c) { return isxdigit((unsigned char)c) != 0; }
static int has_suffix(const char *s, const char *suf) { size_t n = strlen(s), k = strlen(suf); return n > k && !strcasecmp(s + n - k, suf); }

static char *trim(char *s) {
    while (*s == ' ' || *s == '\t') s++;
    size_t n = strlen(s);
    while (n && (s[n - 1] == '\n' || s[n - 1] == '\r' || s[n - 1] == ' ' || s[n - 1] == '\t')) s[--n] = 0;
    return s;
}

static uint8_t *read_file(const char *path, size_t *n) {
    FILE *f = fopen(path, "rb");
    if (!f) return NULL;
    uint8_t *buf = malloc(PATCH_FILE_MAX + 1);
    size_t got = buf ? fread(buf, 1, PATCH_FILE_MAX + 1, f) : 0;
    fclose(f);
    if (!buf || got > PATCH_FILE_MAX) { free(buf); return NULL; }
    buf[got] = 0; *n = got;
    return buf;
}

static void pchtxt_bid(const char *path, char out[65]) {
    out[0] = 0;
    FILE *f = fopen(path, "r");
    if (!f) return;
    char line[512];
    while (fgets(line, sizeof line, f)) {
        char *s = trim(line);
        if (strncasecmp(s, "@nsobid-", 8)) continue;
        s += 8; size_t k = 0;
        while (is_hex(s[k]) && k < 64) { out[k] = s[k]; k++; }
        out[k] = 0;
        break;
    }
    fclose(f);
}

static void scan_patch_dir(const char *dir, int mod) {
    DIR *d = opendir(dir);
    if (!d) return;
    struct dirent *e;
    while ((e = readdir(d))) {
        if (e->d_name[0] == '.') continue;
        int ips = has_suffix(e->d_name, ".ips"), pch = has_suffix(e->d_name, ".pchtxt");
        if (!ips && !pch) {
            if (g_mods[mod].builtin) continue;
            if (!strcmp(e->d_name, "main") || !strcmp(e->d_name, "sdk") || !strcmp(e->d_name, "rtld") || !strncmp(e->d_name, "subsdk", 6) || !strcmp(e->d_name, "main.npdm"))
                LOG("[RED] mods: %s: %s/%s replaces or adds a code module, which the rewriter has to process when the game is built: not loaded", g_mods[mod].name, dir, e->d_name);
            continue;
        }
        if (g_npfiles == PFILE_MAX) { LOG("[RED] mods: more than %d exefs patch files: %s/%s and later ones are not applied", PFILE_MAX, dir, e->d_name); break; }
        pfile_t *p = &g_pfiles[g_npfiles];
        snprintf(p->path, sizeof p->path, "%s/%s", dir, e->d_name);
        p->mod = mod; p->ips = ips;
        if (ips) {
            size_t k = 0;
            while (is_hex(e->d_name[k]) && k < 64) { p->bid[k] = e->d_name[k]; k++; }
            p->bid[k] = 0;
            if (e->d_name[k] != '.') p->bid[0] = 0;
        } else pchtxt_bid(p->path, p->bid);
        if (!p->bid[0]) {
            LOG("[RED] mods: %s: %s names no NSO build ID (an .ips is named after it, a .pchtxt starts with @nsobid-): not applied", g_mods[mod].name, p->path);
            continue;
        }
        g_npfiles++;
    }
    closedir(d);
}

static void scan_patch_sets(const char *parent, int mod) {
    DIR *d = opendir(parent);
    if (!d) return;
    struct dirent *e;
    while ((e = readdir(d))) {
        if (e->d_name[0] == '.') continue;
        char p[1280]; snprintf(p, sizeof p, "%s/%s", parent, e->d_name);
        if (is_dir(p)) scan_patch_dir(p, mod);
    }
    closedir(d);
}

static void mod_root(const char *dir, const char *tid, char *root, size_t n) {
    const char *layouts[] = {"%s/atmosphere/contents/%s", "%s/contents/%s", "%s/%s"};
    snprintf(root, n, "%s", dir);
    for (size_t i = 0; i < sizeof layouts / sizeof *layouts; i++) {
        char p[1280]; snprintf(p, sizeof p, layouts[i], dir, tid);
        if (is_dir(p)) { snprintf(root, n, "%s", p); break; }
    }
}

// NULL when the list is full (a bug: it holds every folder found)
static mod_entry *list_mod(const char *base, const char *name, const char *tid, int on) {
    if (g_nall >= (int)(sizeof g_all / sizeof *g_all)) {
        LOG("[RED] mods: more than %d mods listed: %s is left out of the Mods menu", (int)(sizeof g_all / sizeof *g_all), name);
        return NULL;
    }
    mod_entry *m = &g_all[g_nall++];
    char dir[1280], root[1280], p[1400];
    strlcpy(m->name, name, sizeof m->name); m->on = on;
    snprintf(dir, sizeof dir, "%s/%s", base, name); mod_root(dir, tid, root, sizeof root);
    snprintf(p, sizeof p, "%s/romfs", root);
    if (is_dir(p) && !strchr(p, ':')) strlcpy(m->romfs, p, sizeof m->romfs);
    snprintf(p, sizeof p, "%s/exefs", root); if (is_dir(p)) m->at_start = 1;
    snprintf(p, sizeof p, "%s/atmosphere/exefs_patches", dir); if (is_dir(p)) m->at_start = 1;
    snprintf(p, sizeof p, "%s/exefs_patches", dir); if (is_dir(p)) m->at_start = 1;
    return m;
}

static void add_mod(const char *base, const char *name, const char *tid, char *overlay, size_t overlay_n) {
    if (g_nmods == MOD_MAX) { LOG("[RED] mods: more than %d mods: %s and later ones are not loaded", MOD_MAX, name); return; }
    int idx = g_nmods++;
    mod_t *m = &g_mods[idx];
    snprintf(m->name, sizeof m->name, "%s", name);
    snprintf(m->dir, sizeof m->dir, "%s/%s", base, name);
    mod_root(m->dir, tid, m->root, sizeof m->root);
    char p[1280]; int romfs = 0, before = g_npfiles;
    snprintf(p, sizeof p, "%s/romfs", m->root);
    if (is_dir(p)) {
        size_t used = strlen(overlay);
        if (strchr(p, ':')) LOG("[RED] mods: %s: its path holds a ':', the overlay list's separator: its romfs folder is not used", name);
        else if (used + strlen(p) + 2 > overlay_n) LOG("[RED] mods: %s: the RomFS overlay list is full (%zu bytes): its romfs folder is not used", name, overlay_n);
        else { if (used) strlcat(overlay, ":", overlay_n); strlcat(overlay, p, overlay_n); romfs = 1; }
    }
    snprintf(p, sizeof p, "%s/exefs", m->root); scan_patch_dir(p, idx);
    snprintf(p, sizeof p, "%s/atmosphere/exefs_patches", m->dir); scan_patch_sets(p, idx);
    snprintf(p, sizeof p, "%s/exefs_patches", m->dir); scan_patch_sets(p, idx);
    LOG("mods: %d %s:%s %d exefs patch file(s)%s", idx + 1, name, romfs ? " romfs," : "", g_npfiles - before,
        !romfs && g_npfiles == before ? " (nothing this host loads: expected romfs/ or exefs/ in it, or an atmosphere/contents/<title ID>/ tree)" : "");
}

static int by_name(const void *a, const void *b) { return strcasecmp(a, b); }

static int has_content(const char *dir, const char *tid) {
    const char *roots[] = {"%s", "%s/atmosphere/contents/%s", "%s/contents/%s", "%s/%s"}, *kinds[] = {"romfs", "exefs"};
    char root[1280], p[1400];
    for (size_t r = 0; r < sizeof roots / sizeof *roots; r++) {
        snprintf(root, sizeof root, roots[r], dir, tid);
        for (size_t k = 0; k < sizeof kinds / sizeof *kinds; k++) { snprintf(p, sizeof p, "%s/%s", root, kinds[k]); if (is_dir(p)) return 1; }
    }
    snprintf(p, sizeof p, "%s/atmosphere/exefs_patches", dir); if (is_dir(p)) return 1;
    snprintf(p, sizeof p, "%s/exefs_patches", dir);
    return is_dir(p);
}

static int list_dirs(const char *dir, char out[][256], int max) {
    int n = 0;
    DIR *d = opendir(dir);
    if (!d) return 0;
    struct dirent *ent;
    while ((ent = readdir(d)) && n < max) {
        if (ent->d_name[0] == '.' || strlen(ent->d_name) >= 120) continue;
        char p[1280]; snprintf(p, sizeof p, "%s/%s", dir, ent->d_name);
        if (is_dir(p)) strcpy(out[n++], ent->d_name);
    }
    closedir(d);
    qsort(out, (size_t)n, 256, by_name);
    return n;
}

// A folder of only mod folders is a pack of variants "<pack>/<variant>"; two that replace the same RomFS file are alternatives.
static size_t pack_len(const char *name) { const char *s = strchr(name, '/'); return s ? (size_t)(s - name) + 1 : 0; }
static int shares_file(const char *a, const char *b) {
    DIR *d = opendir(a);
    if (!d) return 0;
    struct dirent *e; int hit = 0;
    while (!hit && (e = readdir(d))) {
        if (e->d_name[0] == '.') continue;
        char pa[1600], pb[1600]; struct stat sa, sb;
        snprintf(pa, sizeof pa, "%s/%s", a, e->d_name); snprintf(pb, sizeof pb, "%s/%s", b, e->d_name);
        if (stat(pa, &sa) || stat(pb, &sb)) continue;
        hit = S_ISDIR(sa.st_mode) && S_ISDIR(sb.st_mode) ? shares_file(pa, pb) : !S_ISDIR(sa.st_mode) && !S_ISDIR(sb.st_mode);
    }
    closedir(d);
    return hit;
}
static int alternatives(int a, int b) {
    size_t n = pack_len(g_all[a].name);
    return a != b && n && !strncmp(g_all[a].name, g_all[b].name, n) && g_all[a].romfs[0] && g_all[b].romfs[0] && shares_file(g_all[a].romfs, g_all[b].romfs);
}
static int alternative_on(int a) { for (int i = 0; i < g_nall; i++) if (g_all[i].on && alternatives(a, i)) return 1; return 0; }
int dm_mods_exclusive(int i) { for (int k = 0; i >= 0 && i < g_nall && k < g_nall; k++) if (alternatives(i, k)) return 1; return 0; }

// order.txt: highest priority first, '#' turns a mod off; unnamed folders follow in name order
void dm_mods_init(void) {
    char *base = g_base;
    const char *e = getenv("DM_MODS_CHECK");
    if (e && *e && !(g_check = fopen(e, "w"))) die("DM_MODS_CHECK: cannot write %s: %s", e, strerror(errno));
    e = getenv("DM_MODS");
    if (e && *e) snprintf(base, sizeof g_base, "%s", e);
    else { e = getenv("DM_ROOT"); if (e && *e) snprintf(base, sizeof g_base, "%s/mods", e); }
    if (!base[0] || !is_dir(base)) return;
    static char found[MOD_MAX * 4][256], tops[MOD_MAX * 4][256], subs[MOD_MAX][256]; static char taken[MOD_MAX * 4];
    char tid[17]; snprintf(tid, sizeof tid, "%016llX", (unsigned long long)DM_GAME_PROGRAM_ID);
    int nfound = 0, ntops = list_dirs(base, tops, MOD_MAX * 4);
    for (int i = 0; i < ntops && nfound < MOD_MAX * 4; i++) {
        char p[1280], q[1500]; snprintf(p, sizeof p, "%s/%s", base, tops[i]);
        int nsubs = has_content(p, tid) ? 0 : list_dirs(p, subs, MOD_MAX), variants = 0;
        for (int k = 0; k < nsubs && nfound < MOD_MAX * 4; k++) {
            snprintf(q, sizeof q, "%s/%s", p, subs[k]);
            if (has_content(q, tid)) { snprintf(found[nfound++], sizeof found[0], "%s/%s", tops[i], subs[k]); variants++; }
        }
        if (!variants) strcpy(found[nfound++], tops[i]);
    }
    static char overlay[4096];
    e = getenv("DM_ROMFS_OVERLAY");
    if (e && *e) strlcpy(overlay, e, sizeof overlay);
    strlcpy(g_overlay_first, overlay, sizeof g_overlay_first);
    char op[1280], line[512]; snprintf(op, sizeof op, "%s/order.txt", base);
    FILE *f = fopen(op, "r");
    int off = 0;
    while (f && fgets(line, sizeof line, f)) {
        char *s = trim(line);
        int disabled = *s == '#';
        if (disabled) s = trim(s + 1);
        if (!*s) continue;
        for (int i = 0; i < nfound; i++) if (!taken[i] && !strcmp(found[i], s)) {
            taken[i] = 1;
            mod_entry *m = list_mod(base, s, tid, 0);
            if (!m) break;
            if (!disabled && alternative_on((int)(m - g_all))) { LOG("mods: %s is left off: a variant of its pack that replaces the same files is on", s); disabled = 1; }
            m->on = !disabled;
            if (disabled) off++; else add_mod(base, s, tid, overlay, sizeof overlay);
            break;
        }
    }
    if (f) fclose(f);
    for (int i = 0; i < nfound; i++) if (!taken[i]) {
        mod_entry *m = list_mod(base, found[i], tid, 0);
        if (!m) break;
        int on = !alternative_on((int)(m - g_all));
        m->on = on;
        if (on) add_mod(base, found[i], tid, overlay, sizeof overlay); else off++;
    }
    if (overlay[0]) setenv("DM_ROMFS_OVERLAY", overlay, 1);
    LOG("mods: %s: %d on, %d off (order.txt)", base, g_nmods, off);
}

// highest priority, not in the Mods menu or order.txt; before load_modules, after dm_mods_init
void dm_mods_add_builtin(const char *name, const char *dir) {
    if (g_nmods == MOD_MAX) { LOG("[RED] mods: more than %d mods: %s is not loaded", MOD_MAX, name); return; }
    int idx = g_nmods++, before = g_npfiles;
    mod_t *m = &g_mods[idx];
    snprintf(m->name, sizeof m->name, "%s", name);
    snprintf(m->dir, sizeof m->dir, "%s", dir);
    snprintf(m->root, sizeof m->root, "%s", dir);
    m->builtin = 1;
    scan_patch_dir(dir, idx);
    int added = g_npfiles - before;   // the files applied last win, and dm_mods_patch_module applies from the end
    pfile_t *tmp = added ? malloc((size_t)added * sizeof *g_pfiles) : NULL;
    if (added && !tmp) die("mods: patch file list allocation failed");
    if (added) {
        memcpy(tmp, g_pfiles + before, (size_t)added * sizeof *g_pfiles);
        memmove(g_pfiles + added, g_pfiles, (size_t)before * sizeof *g_pfiles);
        memcpy(g_pfiles, tmp, (size_t)added * sizeof *g_pfiles);
    }
    free(tmp);
    LOG("mods: %s (built in): %d exefs patch file(s) from %s, before the mods folder's", name, added, dir);
}

const char *dm_mods_dir_path(void) { return g_base; }
int dm_mods_count(void) { return g_nall; }
const char *dm_mods_name(int i) { return i >= 0 && i < g_nall ? g_all[i].name : ""; }
int dm_mods_on(int i) { return i >= 0 && i < g_nall && g_all[i].on; }
int dm_mods_edited(void) { return g_edited; }

// RomFS follows at once (loaded files stay until reloaded); code patches only at the start
void dm_mods_set(int i, int on) {
    if (i < 0 || i >= g_nall) return;
    for (int k = 0; on && k < g_nall; k++) if (g_all[k].on && alternatives(i, k)) { g_all[k].on = 0; if (g_all[k].at_start) g_edited = 1; }
    g_all[i].on = on; if (g_all[i].at_start) g_edited = 1;
    static char overlay[4096]; strlcpy(overlay, g_overlay_first, sizeof overlay);
    for (int k = 0; k < g_nall; k++) if (g_all[k].on && g_all[k].romfs[0] && strlen(overlay) + strlen(g_all[k].romfs) + 2 <= sizeof overlay) {
        if (overlay[0]) strlcat(overlay, ":", sizeof overlay);
        strlcat(overlay, g_all[k].romfs, sizeof overlay);
    }
    dm_fs_overlay_set(overlay);
    char p[1280], tmp[1290];
    snprintf(p, sizeof p, "%s/order.txt", g_base);
    snprintf(tmp, sizeof tmp, "%s.tmp", p);
    FILE *f = fopen(tmp, "w");
    if (!f) { LOG("[RED] mods: cannot write %s: %s", tmp, strerror(errno)); return; }
    for (int k = 0; k < g_nall; k++) fprintf(f, "%s%s\n", g_all[k].on ? "" : "# ", g_all[k].name);
    if (fclose(f) || rename(tmp, p)) LOG("[RED] mods: cannot write %s: %s", p, strerror(errno));
    else LOG("mods: %s turned %s%s", g_all[i].name, on ? "on" : "off", g_all[i].at_start ? " (its code patches follow at the next start)" : "");
}


// A patch file's records, read by the Rust (mods_rs.h); -1: an IPS file that is not whole
static int recs_read(recs_t *rs, int ips, const uint8_t *buf, size_t n) {
    uint64_t bytes = 0;
    long count = dm_mods_parse(ips, buf, n, NULL, 0, NULL, 0, &bytes);
    if (count < 0) return -1;
    rs->r = calloc((size_t)count + 1, sizeof *rs->r); rs->data = calloc(bytes + 1, 1);
    if (!rs->r || !rs->data) die("mods: patch record allocation failed");
    rs->n = (int)dm_mods_parse(ips, buf, n, rs->r, (size_t)count, rs->data, bytes, &bytes);
    return 0;
}
static void recs_free(recs_t *rs) { free(rs->r); free(rs->data); *rs = (recs_t){0}; }

typedef struct { uint32_t (*run)[2]; int n, ok; } changed_t;

static void changed_read(changed_t *c, const module_t *m, const char *dir) {
    *c = (changed_t){0};
    char p[1280]; snprintf(p, sizeof p, "%s/%s.changed.tsv", dir, m->name);
    FILE *f = fopen(p, "r");
    if (!f) return;
    char line[256], bid[40] = ""; int cap = 0; unsigned long off, len;
    while (fgets(line, sizeof line, f)) {
        if (sscanf(line, "# BUILD_ID %39s", bid) == 1) continue;
        if (sscanf(line, "%lx %lx", &off, &len) != 2) continue;
        if (c->n == cap) {
            cap = cap ? cap * 2 : 1024;
            c->run = dm_realloc(c->run, (size_t)cap * sizeof *c->run, "a module's changed-words list (mods)");
        }
        c->run[c->n][0] = (uint32_t)off; c->run[c->n][1] = (uint32_t)len; c->n++;
    }
    fclose(f);
    c->ok = !strcasecmp(bid, m->build_id);
}

static void note_applied(const module_t *m, uint64_t off, uint64_t len, int mod) {
    for (int i = 0; i < g_napplied; i++) {
        applied_t *a = &g_applied[i];
        if (a->m == m && a->mod != mod && a->off < off + len && off < a->off + a->len)
            LOG("mods: %s overrides %s at %s+%#llx", g_mods[mod].name, g_mods[a->mod].name, m->name, (unsigned long long)off);
    }
    if (g_napplied == g_applied_cap) {
        g_applied_cap = g_applied_cap ? g_applied_cap * 2 : 256;
        g_applied = dm_realloc(g_applied, (size_t)g_applied_cap * sizeof *g_applied, "the mods' applied patches");
    }
    g_applied[g_napplied++] = (applied_t){m, off, len, mod};   // NOLINT(clang-analyzer-security.ArrayBound): the table grows when full
}

static void sha256_hex(const uint8_t *buf, size_t n, char out[65]) {
    uint8_t d[CC_SHA256_DIGEST_LENGTH]; CC_SHA256(buf, (CC_LONG)n, d);
    for (int k = 0; k < CC_SHA256_DIGEST_LENGTH; k++) snprintf(out + 2 * k, 3, "%02x", d[k]);
}

// <name>.mods.tsv (dm/tools/mods_rewrite.py): "baked" and "refused" rows
static baked_t *baked_read(const module_t *m, const char *dir, int *n) {
    *n = 0;
    char p[1280]; snprintf(p, sizeof p, "%s/%s.mods.tsv", dir, m->name);
    FILE *f = fopen(p, "r");
    if (!f) return NULL;
    baked_t *b = NULL; char line[2400];
    while (fgets(line, sizeof line, f)) {
        char *fld[4] = {0}; int nf = 0;
        for (char *t = line; t && nf < 4; nf++) { fld[nf] = t; t = strchr(t, '\t'); if (t) *t++ = 0; }
        if (nf < 3 || (strcmp(fld[0], "baked") && strcmp(fld[0], "refused"))) continue;
        b = dm_realloc(b, (size_t)(*n + 1) * sizeof *b, "the mods' baked list");
        baked_t *e = &b[(*n)++]; *e = (baked_t){0};
        e->refused = fld[0][0] == 'r';
        strlcpy(e->sha, trim(fld[1]), sizeof e->sha); strlcpy(e->path, trim(fld[2]), sizeof e->path);
        if (fld[3]) strlcpy(e->why, trim(fld[3]), sizeof e->why);
    }
    fclose(f);
    return b;
}

static void check_file(const module_t *m, const pfile_t *p, const char *status, const char *sha, const char *why, const recs_t *rs) {
    if (!g_check) return;
    fprintf(g_check, "file\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n", m->name, m->build_id, status, g_mods[p->mod].name, p->path, sha, why ? why : "-");
    for (int k = 0; rs && k < rs->n; k++) {
        fprintf(g_check, "rec\t%llx\t", (unsigned long long)(rs->r[k].off - NSO_HEADER));
        for (uint64_t j = 0; j < rs->r[k].len; j++) fprintf(g_check, "%02x", rs->data[rs->r[k].at + (rs->r[k].fill ? 0 : j)]);
        fputc('\n', g_check);
    }
}

int dm_mods_has_for_build(const char *build_id) {
    for (int i = 0; i < g_npfiles; i++)
        if (dm_mods_bid_matches(g_pfiles[i].bid, build_id)) return 1;
    return 0;
}

// While the image is writable, before sealing and relocation, as Horizon's loader; a file applies whole or not at all
void dm_mods_patch_module(module_t *m, const char *dir) {
    changed_t changed = {0}; int read_changed = 0, nbaked = 0;
    baked_t *baked = baked_read(m, dir, &nbaked);
    for (int i = g_npfiles - 1; i >= 0; i--) {
        pfile_t *p = &g_pfiles[i];
        if (!dm_mods_bid_matches(p->bid, m->build_id)) continue;
        size_t n; uint8_t *buf = read_file(p->path, &n);
        if (!buf) { LOG("[RED] mods: %s: cannot read %s (or it is larger than %u bytes)", g_mods[p->mod].name, p->path, PATCH_FILE_MAX); continue; }
        char sha[65]; sha256_hex(buf, n, sha);
        baked_t *in = NULL;
        for (int k = 0; k < nbaked && !in; k++) if (!strcmp(baked[k].path, p->path)) in = &baked[k];
        if (in) {
            in->seen = 1; free(buf);
            if (strcmp(in->sha, sha)) LOG("[RED] mods: %s: %s changed after %s was rewritten with it: the older patch runs. Start the game through its launch script, which rewrites the module again (dm/tools/mods_rewrite.py)", g_mods[p->mod].name, p->path, m->name);
            else if (in->refused) LOG("[RED] mods: %s: %s is not applied: %s", g_mods[p->mod].name, p->path, in->why);
            else LOG("mods: %s: %s is in the code of %s, rewritten with it (build %s)", g_mods[p->mod].name, strrchr(p->path, '/') + 1, m->name, m->build_id);
            check_file(m, p, in->refused ? "rewriter-refused" : "baked", sha, in->why[0] ? in->why : NULL, NULL);
            continue;
        }
        recs_t rs = {0};
        int whole = !recs_read(&rs, p->ips, buf, n);
        free(buf);
        if (!whole) { LOG("[RED] mods: %s: %s is not a whole IPS or IPS32 file: not applied", g_mods[p->mod].name, p->path); continue; }
        if (!read_changed) { changed_read(&changed, m, dir); read_changed = 1; }
        dm_mods_image im = {m->base, m->key_page_off, m->text_end, m->ro_off, changed.run, (size_t)changed.n, changed.ok, m->k18_off};
        uint64_t tramp_sim = m->mod_tramp_off, *tramp_arg = m->k18_off && m->mod_tramp_off < m->mod_tramp_end ? &tramp_sim : NULL;
        const char *why = NULL; uint64_t at = 0; int refused = 0, final = 0;
        for (int k = 0; k < rs.n; k++) {
            uint64_t a = 0; int fin = 0; const char *w = dm_mods_refusal(&im, rs.r[k].off, rs.data + rs.r[k].at, rs.r[k].len, (int)rs.r[k].fill, tramp_arg, m->mod_tramp_end, &a, &fin);
            if (w && (!refused++ || (fin && !final))) { why = w; at = a; }
            if (w && fin) final = 1;
        }
        if (refused) {
            LOG("[RED] mods: %s: %s is not applied: %d of its %d patches cannot be made in the running image, the first at %s+%#llx, which %s.%s",
                g_mods[p->mod].name, p->path, refused, rs.n, m->name, (unsigned long long)at, why,
                final ? "" : " It needs the module rewritten with the patch before the game starts (dm/tools/mods_rewrite.py)");
            check_file(m, p, final ? "invalid" : "refused", sha, why, final ? NULL : &rs);
        } else {
            uint64_t code_end = m->ro_off > m->text_end ? m->ro_off : m->text_end;
            int need_tramp = tramp_arg && tramp_sim > m->mod_tramp_off, ntramp = 0;
            for (int k = 0; k < rs.n; k++) {
                if (!dm_mods_apply(m->base, m->key_page_off, rs.r[k].off, rs.data + rs.r[k].at, rs.r[k].len, (int)rs.r[k].fill)) die("mods: a patch that passed its checks lies outside %s", m->name);
                if (need_tramp) {
                    int got = dm_mods_rewrite_x18(m->base, m->size, code_end, rs.r[k].off, rs.r[k].len, m->k18_off, &m->mod_tramp_off, m->mod_tramp_end);
                    if (got < 0) die("mods: x18 trampoline rewrite failed on %s", m->name);
                    ntramp += got;
                }
                note_applied(m, rs.r[k].off - NSO_HEADER, rs.r[k].len, p->mod);
            }
            char extra[48] = "";
            if (ntramp) snprintf(extra, sizeof extra, " (%d x18 trampoline(s))", ntramp);
            LOG("mods: %s: %d patch(es) from %s applied to %s (build %s)%s", g_mods[p->mod].name, rs.n, strrchr(p->path, '/') + 1, m->name, m->build_id, extra);
            check_file(m, p, "applied", sha, NULL, &rs);
        }
        recs_free(&rs);
    }
    for (int k = 0; k < nbaked; k++) if (!baked[k].seen && !baked[k].refused)
        LOG("[RED] mods: %s was rewritten with %s, a patch of a mod that is not on now: it still runs. Start the game through its launch script, which picks the module for the mods that are on (dm/tools/mods_rewrite.py)", m->name, baked[k].path);
    free(baked);
    free(changed.run);
}

void dm_mods_report_unmatched(void) {
    for (int i = 0; i < g_npfiles; i++) {
        pfile_t *p = &g_pfiles[i]; int hit = 0;
        for (int k = 0; k < g_nmod && !hit; k++) hit = dm_mods_bid_matches(p->bid, g_mod[k].build_id);
        if (!hit) LOG("[RED] mods: %s: %s is for build %s, which no loaded module has (main is %s): made for another version of the game, not applied", g_mods[p->mod].name, p->path, p->bid, dm_main_build());
    }
}

// DM_MODS_CHECK=<file>: the verdicts, then the host ends before the game starts
void dm_mods_check_done(void) {
    if (!g_check) return;
    fclose(g_check);
    LOG("mods: DM_MODS_CHECK: the patch files' verdicts are written, the game is not started");
    exit(0);
}
