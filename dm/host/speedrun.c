// The speedrun timer: from the press that starts a new file to the press of the final blow, in host time (the game's note, "Speedrun timer"), twice: real time (RTA)
// and the time without the game's loading screens. The game's own AINB nodes say when. Observation gates (patches.py OBS) hand over a screen button wait as it decides
// a button (OBS_AINB_BUTTON), a controller trigger checker as it reads its trigger mask (OBS_AINB_TRIG), the full-screen UI type's setter as it reads its value
// (OBS_AINB_INT), x0 the node, the gate's parameter the field's offset, and a node as it is entered (OBS_AINB_ENTER); the profile's speedrun.tsv names the nodes by AINB
// file and node index, the button, mask and GameData flag that count, and the nodes that begin and end a map load. A movie the game plays during a load (a new file's
// prologue, which hides the opening's load) counts as time: only the rest of the load is left out. The time taken is that of the press the game read (hle_hid.c
// dm_input_pressed_ns), not the frame's. It runs on through resets and returns to the title, as save warps need; a new file starts it again from 0. Every read of guest
// memory is dm_gd_peek's, which fails instead of faulting: the layout is the profile's, checked on the builds it names.
#include "dm.h"
#include "dm_input.h"
#include "gamedata.h"
#include "speedrun.h"
#include <pthread.h>
#include <stdatomic.h>
#include <sys/stat.h>
#include <time.h>

typedef struct { const char *file; unsigned node; const char *button; int key; } sr_start;
typedef struct { const char *file; unsigned node; uint32_t mask; int key; uint32_t armed; } sr_end;
static const sr_start g_starts[] = {DM_GAME_SR_STARTS};
static const sr_end g_ends[] = {DM_GAME_SR_ENDS};
static const uint64_t g_node[6] = {DM_GAME_SR_NODE};
static const struct { const char *file; unsigned node; int type; const char *end_file; unsigned end_node; } g_load = DM_GAME_SR_LOAD;
enum { N_OWNER, N_INDEX, N_RES, N_FILE, N_NAME, N_POOL };
// the game acts on a press it has read, at most a long frame and a decide animation later: an older press is not that one, and the game's own time is taken
#define PRESS_WINDOW_NS 30000000000ull
// as hle_movie.c MD_PLAYING_NS: a playing movie decodes a picture within half a second, brief stalls included; a longer gap is no movie
#define MOVIE_GAP_NS 500000000ull
#define PEEK_NS 3000000000ull

static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
static _Atomic int g_state;   // DM_SR_*; the rest under g_lock
static uint64_t g_t0, g_t1;
static int g_loading;   // the game shows its loading screen, run or not
static uint64_t g_load_from, g_paused, g_pause_from;   // this load's start; the run's time in loads, and since when one runs (0: none)
static uint64_t g_movie, g_pic_ns, g_load_movie;   // the movie time inside the run's loads; the last movie picture; the movie time in this load
static unsigned g_loads;
static _Atomic int g_on = -1, g_used;   // g_on: -1 until DM_SPEEDRUN is read; g_used: shown at any point in this run, so hiding it does not drop the time
static _Atomic uint64_t g_peek_until;
static _Atomic unsigned g_scene_gen;

static uint64_t sub_sat(uint64_t a, uint64_t b) { return a > b ? a - b : 0; }
static int need_gd(void) {
    for (int i = 0; i < DM_GAME_SR_NENDS; i++) if (g_ends[i].armed) return 1;
    return 0;
}
int dm_speedrun_have(void) {
    return DM_GAME_SR_NSTARTS > 0 && DM_GAME_SR_NENDS > 0 && gate_obs_registered(OBS_AINB_BUTTON) && gate_obs_registered(OBS_AINB_TRIG)
           && (!need_gd() || dm_gd_have_build());
}
int dm_speedrun_on(void) {
    int on = atomic_load(&g_on);
    if (on < 0) {
        const char *e = getenv("DM_SPEEDRUN");
        on = dm_speedrun_have() && e && !strcmp(e, "1");
        if (on) atomic_store(&g_used, 1);
        atomic_store(&g_on, on);
    }
    return on;
}
void dm_speedrun_set_on(int on) {
    int v = on && dm_speedrun_have();
    atomic_store(&g_on, v);
    if (v) atomic_store(&g_used, 1);
    else atomic_fetch_add(&g_scene_gen, 1);
}

int dm_speedrun_loads(void) {
    return g_load.type >= 0 && gate_obs_registered(OBS_AINB_INT) && (!g_load.end_file || gate_obs_registered(OBS_AINB_ENTER));
}
int dm_speedrun_read(uint64_t *rta_ns, uint64_t *lrt_ns, int *loading) {
    pthread_mutex_lock(&g_lock);
    int st = atomic_load(&g_state);
    uint64_t now = st == DM_SR_RUNNING ? now_ns() : g_t1, rta = st == DM_SR_IDLE ? 0 : sub_sat(now, g_t0);
    uint64_t out = g_paused + (st == DM_SR_RUNNING && g_pause_from ? sub_sat(now, g_pause_from) : 0);
    out = sub_sat(out, g_movie);
    if (rta_ns) *rta_ns = rta;
    if (lrt_ns) *lrt_ns = sub_sat(rta, out);
    if (loading) *loading = st == DM_SR_RUNNING && g_pause_from && !(g_pic_ns && sub_sat(now, g_pic_ns) < MOVIE_GAP_NS);
    pthread_mutex_unlock(&g_lock);
    return st;
}
void dm_speedrun_reset(const char *why) {
    pthread_mutex_lock(&g_lock);
    int was = atomic_exchange(&g_state, DM_SR_IDLE);
    g_paused = g_pause_from = g_movie = g_pic_ns = 0;
    g_loads = 0;
    atomic_store(&g_used, dm_speedrun_on());
    atomic_store(&g_peek_until, 0);
    atomic_fetch_add(&g_scene_gen, 1);
    pthread_mutex_unlock(&g_lock);
    if (was != DM_SR_IDLE) LOG("speedrun: timer reset (%s); the next new file starts it", why);
}
void dm_speedrun_format(uint64_t ns, int ms, char *out, size_t n) {
    uint64_t t = ns / 1000000, h = t / 3600000, m = t / 60000 % 60, s = t / 1000 % 60, f = t % 1000;
    if (ms) snprintf(out, n, "%llu:%02llu:%02llu.%03llu", (unsigned long long)h, (unsigned long long)m, (unsigned long long)s, (unsigned long long)f);
    else if (h) snprintf(out, n, "%llu:%02llu:%02llu.%02llu", (unsigned long long)h, (unsigned long long)m, (unsigned long long)s, (unsigned long long)f / 10);
    else snprintf(out, n, "%llu:%02llu.%02llu", (unsigned long long)m, (unsigned long long)s, (unsigned long long)f / 10);
}

static int peek64(uint64_t a, uint64_t *v) { return dm_gd_peek(a, v, 8); }
// node index `index` of the AINB file named `file`
static int node_is(uint64_t node, const char *file, unsigned index) {
    uint16_t idx;
    uint64_t owner, res, base;
    uint32_t pool, name;
    char s[64];
    size_t n = strlen(file) + 1;
    if (n > sizeof s || !dm_gd_peek(node + g_node[N_INDEX], &idx, 2) || idx != index) return 0;
    if (!peek64(node + g_node[N_OWNER], &owner) || !peek64(owner + g_node[N_RES], &res) || !peek64(res + g_node[N_FILE], &base)
        || !dm_gd_peek(base + g_node[N_POOL], &pool, 4) || !dm_gd_peek(base + g_node[N_NAME], &name, 4)) return 0;
    return dm_gd_peek(base + pool + name, s, n) && !memcmp(s, file, n);
}
// the press of key the game is acting on now, or now
static uint64_t press_at(int key, uint64_t now) {
    uint64_t p = dm_input_pressed_ns(key);
    return p && p <= now && now - p <= PRESS_WINDOW_NS ? p : now;
}
static void record(uint64_t d, uint64_t lrt, unsigned loads) {
    const char *save = getenv("DM_SAVE");
    if (!save || !*save) { LOG("speedrun: no DM_SAVE, so no speedrun.tsv beside it"); return; }
    char dir[1024], path[1100], when[32], t[32], tl[32];
    strlcpy(dir, save, sizeof dir);
    size_t len = strlen(dir);
    while (len > 1 && dir[len - 1] == '/') dir[--len] = 0;
    char *sl = strrchr(dir, '/');
    const char *parent = !sl ? "." : sl == dir ? "/" : (*sl = 0, dir);
    snprintf(path, sizeof path, "%s/speedrun.tsv", parent);
    time_t now = time(NULL);
    struct tm tm;
    when[0] = 0;
    if (localtime_r(&now, &tm)) strftime(when, sizeof when, "%Y-%m-%d %H:%M:%S", &tm);
    dm_speedrun_format(d, 1, t, sizeof t);
    dm_speedrun_format(lrt, 1, tl, sizeof tl);
    FILE *f = fopen(path, "a");
    if (!f) { LOG("[RED] speedrun: cannot append to %s: %s", path, strerror(errno)); return; }
    struct stat st;
    if (fstat(fileno(f), &st) == 0 && st.st_size == 0) fprintf(f, "# finished\treal time\twithout loads\treal ms\twithout loads ms\tloading screens\tmain build\n");
    fprintf(f, "%s\t%s\t%s\t%llu\t%llu\t%u\t%s\n", when, t, dm_speedrun_loads() ? tl : "-", (unsigned long long)(d / 1000000),
            (unsigned long long)(dm_speedrun_loads() ? lrt / 1000000 : 0), loads, dm_main_build());
    fclose(f);
    LOG("speedrun: time written to %s", path);
}

// a screen button wait deciding a button: the button's name is a pointer at the node + param
static void ainb_button(uint64_t *r, int param) {
    uint64_t node = r[0], p, seen = now_ns();
    if (!peek64(node + (unsigned)param, &p) || !p) return;
    for (int i = 0; i < DM_GAME_SR_NSTARTS; i++) {
        const sr_start *st = &g_starts[i];
        char b[64];
        size_t n = st->button ? strlen(st->button) + 1 : 0;
        if (!st->file || !n || n > sizeof b || !node_is(node, st->file, st->node) || !dm_gd_peek(p, b, n) || memcmp(b, st->button, n)) continue;
        uint64_t t = press_at(st->key, seen);
        int on = dm_speedrun_on();
        pthread_mutex_lock(&g_lock);
        int was = atomic_exchange(&g_state, DM_SR_RUNNING);
        g_t0 = t;
        g_paused = g_movie = 0;
        g_loads = 0;
        g_pause_from = g_loading ? (t > g_load_from ? t : g_load_from) : 0;
        atomic_store(&g_used, on);
        atomic_store(&g_peek_until, seen + PEEK_NS);   // the start: seen counting before the title gives way to the opening
        atomic_fetch_add(&g_scene_gen, 1);
        pthread_mutex_unlock(&g_lock);
        LOG("speedrun: started by %s of %s node %u, the press %.0f ms before the game took it%s", st->button, st->file, st->node, sub_sat(seen, t) / 1e6,
            was == DM_SR_RUNNING ? " (the run before is dropped)" : "");
        return;
    }
}
// a controller trigger checker reading its mask: the mask is a u32 two pointers (whose low tag bits may be set) from the node + param
static void ainb_trig(uint64_t *r, int param) {
    if (atomic_load(&g_state) != DM_SR_RUNNING) return;
    uint64_t node = r[0], in, p, seen = now_ns();
    uint32_t mask;
    if (!peek64(node + (unsigned)param, &in) || !peek64(in & ~3ull, &p) || !dm_gd_peek(p & ~3ull, &mask, 4)) return;
    for (int i = 0; i < DM_GAME_SR_NENDS; i++) {
        const sr_end *e = &g_ends[i];
        if (!e->file || !(mask & e->mask) || !node_is(node, e->file, e->node)) continue;
        int armed = e->armed ? dm_gd_bool(e->armed) : 1;
        if (armed < 0) {
            static _Atomic int said;
            if (!atomic_exchange(&said, 1)) LOG("[RED] speedrun: %s node %u saw its trigger but the GameData flag %#x could not be read: the timer runs on", e->file, e->node, e->armed);
            return;
        }
        if (!armed) return;   // another key wait of the file, before the final one
        uint64_t t = press_at(e->key, seen), d, lrt;
        unsigned loads;
        pthread_mutex_lock(&g_lock);
        int was = atomic_load(&g_state);
        if (was == DM_SR_RUNNING) {
            g_t1 = t > g_t0 ? t : g_t0;
            if (g_pause_from) g_paused += sub_sat(g_t1, g_pause_from);
            g_pause_from = 0;
            atomic_store(&g_state, DM_SR_DONE);
        }
        d = sub_sat(g_t1, g_t0);
        uint64_t out = sub_sat(g_paused, g_movie);
        lrt = sub_sat(d, out);
        loads = g_loads;
        pthread_mutex_unlock(&g_lock);
        if (was != DM_SR_RUNNING) return;
        char s[32], sl[32];
        dm_speedrun_format(d, 1, s, sizeof s);
        dm_speedrun_format(lrt, 1, sl, sizeof sl);
        LOG("speedrun: final blow (%s node %u), the press %.0f ms before the game took it: %s real time, %s without its %u loading screen%s", e->file, e->node,
            sub_sat(seen, t) / 1e6, s, sl, loads, loads == 1 ? "" : "s");
        if (dm_speedrun_on() || atomic_load(&g_used)) record(d, lrt, loads);
        return;
    }
}
// a load (a map change) begins or ends: the time without loads stops in between
static void load_set(int on) {
    uint64_t now, took = 0, movie = 0;
    int run, logged = 0;
    pthread_mutex_lock(&g_lock);
    now = now_ns();
    run = atomic_load(&g_state) == DM_SR_RUNNING;
    if (on && !g_loading) {
        g_load_from = now;
        g_load_movie = 0;
        if (run) g_pause_from = now;
    } else if (!on && g_loading) {
        took = sub_sat(now, g_load_from);
        movie = g_load_movie;
        logged = 1;
        if (run && g_pause_from) { g_paused += sub_sat(now, g_pause_from); g_loads++; }
        g_pause_from = 0;
    }
    g_loading = on;
    pthread_mutex_unlock(&g_lock);
    if (logged && took) LOG("speedrun: map load of %.0f ms (%.3f s to %.3f s), %.0f ms of it a movie%s", took / 1e6, (sub_sat(now, took) - g_t0_ns) / 1e9,
                            (now - g_t0_ns) / 1e9, movie / 1e6, run ? "; the rest is out of the time without loads" : "");
}
void dm_speedrun_host_reset(void) {
    load_set(0);
    pthread_mutex_lock(&g_lock);
    g_pic_ns = 0;
    atomic_fetch_add(&g_scene_gen, 1);
    pthread_mutex_unlock(&g_lock);
}
// a movie's picture (hle_movie.c): within a load, the time since the movie's previous picture is the movie's, and counts
void dm_speedrun_picture(void) {
    pthread_mutex_lock(&g_lock);
    uint64_t now = now_ns();
    if (g_loading && g_pic_ns && sub_sat(now, g_pic_ns) < MOVIE_GAP_NS) {
        uint64_t from = g_pic_ns > g_load_from ? g_pic_ns : g_load_from;
        g_load_movie += sub_sat(now, from);
        if (atomic_load(&g_state) == DM_SR_RUNNING && g_pause_from) g_movie += sub_sat(now, g_pic_ns > g_pause_from ? g_pic_ns : g_pause_from);
    }
    if (now > g_pic_ns) g_pic_ns = now;
    pthread_mutex_unlock(&g_lock);
}
// the full-screen UI type's setter reading its value: an int behind the tagged pointer at the node + param. The profile's setter setting the loading type starts a
// load; the same type set by another node (the screen before a new file's opening movie) starts none, and another type ends one (a reset back to the title)
static void ainb_int(uint64_t *r, int param) {
    uint64_t in;
    uint32_t v;
    if (g_load.type < 0 || !peek64(r[0] + (unsigned)param, &in) || !dm_gd_peek(in & ~3ull, &v, 4)) return;
    if (v != (uint32_t)g_load.type) load_set(0);
    else if (node_is(r[0], g_load.file, g_load.node)) load_set(1);
}
// a node entered: the profile's end node ends a load
static void ainb_enter(uint64_t *r, int param) {
    (void)param;
    if (g_load.type >= 0 && g_load.end_file && node_is(r[0], g_load.end_file, g_load.end_node)) load_set(0);
}
// ---- Hide during gameplay: what the game shows (the game's note, "Speedrun timer") ----
// The event manager through main's slot (speedrun.tsv event, per build) holds the main event that plays, 0 while none does; a main event is a list of events, a
// flowchart and the timelines and movies it can play, an index to the one playing, and each event's name (a sead string) and type. A main event that can play one
// of the profile's cutscene types is a cutscene throughout, its dialogue between shots included; one of flowcharts alone (a talk) is play.
typedef struct { const char *build; uint64_t manager; } sr_event_build;
static const sr_event_build g_ev_builds[] = {DM_GAME_SR_EVENT_BUILDS};
static const uint64_t g_ev[6] = {DM_GAME_SR_EVENT};
static const int g_cut_types[] = {DM_GAME_SR_CUTSCENES};
enum { E_CURRENT, E_LIST, E_COUNT, E_INDEX, E_NAME, E_TYPE };
#define EVENTS_MAX 256             // sanity bound on the events of one main event (the title's has 7)
#define RESCAN_NS 500000000ull     // the types of a main event's events are read again when it changes, and at least this often
#define SCENE_HOLD_NS 800000000ull // a cutscene leading into a load or a load into a map's opening cutscene, a moment apart, shows the timer once
static _Atomic int g_hide = -1;    // -1 until DM_SPEEDRUN_HIDE is read
static uint64_t g_seen_ns, g_cut_from;   // the visible tick's thread only
static unsigned g_seen_gen;
static struct { uint64_t cur, list, ns; int32_t n; uint32_t at; int cut; } g_ev_seen;
static char g_cut[64];             // the cutscene that plays, as the last read saw it

int dm_speedrun_hide(void) {
    int h = atomic_load(&g_hide);
    if (h < 0) {
        const char *e = getenv("DM_SPEEDRUN_HIDE");
        h = e && !strcmp(e, "1");
        atomic_store(&g_hide, h);
    }
    return h;
}
void dm_speedrun_set_hide(int on) {
    int v = !!on;
    atomic_store(&g_hide, v);
    if (!v) atomic_fetch_add(&g_scene_gen, 1);
}
void dm_speedrun_peek(void) { atomic_store(&g_peek_until, now_ns() + PEEK_NS); }
static void scene_sync(void) {
    unsigned gen = atomic_load(&g_scene_gen);
    if (gen == g_seen_gen) return;
    g_seen_gen = gen;
    g_seen_ns = 0;
    g_cut[0] = 0;
    memset(&g_ev_seen, 0, sizeof g_ev_seen);
}

// a printable ASCII text of at most n - 1 characters, read a page at a time (the last one may end before n; guest memory is written while read)
static int peek_text(uint64_t a, char *out, size_t n) {
    size_t k = 0;
    while (k + 1 < n) {
        size_t chunk = 0x1000 - ((a + k) & 0xfff);
        if (chunk > n - 1 - k) chunk = n - 1 - k;
        if (!dm_gd_peek(a + k, out + k, chunk)) return 0;
        for (size_t j = 0; j < chunk; j++) {
            unsigned char c = (unsigned char)out[k + j];
            if (!c) return 1;
            if (c < 0x20 || c >= 0x7f) return 0;
        }
        k += chunk;
    }
    out[n - 1] = 0;
    return 1;
}
static int cut_type(int32_t t) {
    for (size_t i = 0; i < sizeof g_cut_types / sizeof g_cut_types[0]; i++) if (g_cut_types[i] >= 0 && t == g_cut_types[i]) return 1;
    return 0;
}
// the main event that plays: 1 and *cut when one of its events has a cutscene type, with the playing one's name; 0 while none plays; -1 unread (no row for main's build)
static int main_event(int *cut, char name[64]) {
    uint64_t slot = 0;
    *cut = 0;
    name[0] = 0;
    const char *bid = dm_main_build();
    for (int i = 0; i < DM_GAME_SR_NEVENT_BUILDS; i++)
        if (!strcmp(g_ev_builds[i].build, bid))
            for (int m = 0; m < g_nmod; m++) if (!strcmp(g_mod[m].name, "main")) slot = (uint64_t)(uintptr_t)g_mod[m].base + g_ev_builds[i].manager;
    if (!slot) return -1;
    uint64_t mgr, cur, list, ev, text, now = now_ns();
    int32_t n, type;
    uint32_t at;
    if (!peek64(slot, &mgr) || !mgr || !peek64(mgr + g_ev[E_CURRENT], &cur)) return -1;
    if (!cur) return 0;
    if (!peek64(cur + g_ev[E_LIST], &list) || !list || !dm_gd_peek(cur + g_ev[E_COUNT], &n, 4) || !dm_gd_peek(cur + g_ev[E_INDEX], &at, 4) || n < 1 || n > EVENTS_MAX)
        return 1;   // one being set up: play until its events can be read
    if (cur != g_ev_seen.cur || list != g_ev_seen.list || n != g_ev_seen.n || at != g_ev_seen.at || now - g_ev_seen.ns >= RESCAN_NS) {
        int ok = 1, c = 0;
        for (int i = 0; i < n && !c; i++) {
            if (!peek64(list + 8ull * i, &ev) || !ev || !dm_gd_peek(ev + g_ev[E_TYPE], &type, 4)) ok = 0;
            else c = cut_type(type);
        }
        g_ev_seen.cut = c;
        if (c || ok) { g_ev_seen.cur = cur; g_ev_seen.list = list; g_ev_seen.n = n; g_ev_seen.at = at; g_ev_seen.ns = now; }
        else g_ev_seen.cur = 0;   // an event slot not filled in yet: look again on the next tick
    }
    *cut = g_ev_seen.cut;
    if (at < (uint32_t)n && peek64(list + 8ull * at, &ev) && ev && peek64(ev + g_ev[E_NAME], &text) && text && !peek_text(text, name, 64)) name[0] = 0;
    return 1;
}
int dm_speedrun_scene(void) {
    scene_sync();
    pthread_mutex_lock(&g_lock);
    int s = g_loading ? DM_SR_SCENE_LOAD : 0;
    pthread_mutex_unlock(&g_lock);
    int cut;
    char name[64];
    uint64_t now = now_ns();
    if (main_event(&cut, name) > 0 && cut) {
        s |= DM_SR_SCENE_CUTSCENE;
        if (!g_cut[0]) { g_cut_from = now; LOG("speedrun: cutscene %s", name[0] ? name : "(unnamed)"); }
        if (name[0]) strlcpy(g_cut, name, sizeof g_cut);
        else if (!g_cut[0]) strlcpy(g_cut, "(unnamed)", sizeof g_cut);
    } else if (g_cut[0]) {
        LOG("speedrun: cutscene over (%s last) after %.1f s", g_cut, sub_sat(now, g_cut_from) / 1e9);
        g_cut[0] = 0;
    }
    return s;
}
int dm_speedrun_visible(void) {
    scene_sync();
    uint64_t now = now_ns();
    int st = atomic_load(&g_state);
    if (!dm_speedrun_hide() || st != DM_SR_RUNNING) { g_cut[0] = 0; g_seen_ns = 0; return 1; }
    if (dm_speedrun_scene()) g_seen_ns = now;
    return (g_seen_ns && now - g_seen_ns < SCENE_HOLD_NS) || now < atomic_load(&g_peek_until);
}

__attribute__((constructor)) static void speedrun_attach(void) {
    gate_obs_set(OBS_AINB_BUTTON, ainb_button);
    gate_obs_set(OBS_AINB_TRIG, ainb_trig);
    gate_obs_set(OBS_AINB_INT, ainb_int);
    gate_obs_set(OBS_AINB_ENTER, ainb_enter);
}
