// speedrun.c: nodes laid out as the profile's speedrun.tsv says (an AINB instance, its resource, the file's header and string pool), handed to the gates' callbacks
// as the game's calcs hand them over; the start and the end, the presses they take, the GameData flag, the time's format, host resets and the times file.
#include "../speedrun.c"
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

module_t *g_mod;
int g_nmod;
uint64_t g_t0_ns;
static module_t g_main = {.name = "main", .build_id = "33fa6c2c23848282a77e8b88a0a93f48"};

static int checks, fails;
#define CHECK(c, s) do { checks++; int ok_ = !!(c); fails += !ok_; printf("%s %s\n", ok_ ? "✓" : "✗", s); } while (0)

// ---- what speedrun.c takes from the rest of the host ----
static void (*g_cb[OBS_MAX])(uint64_t *, int);
static uint64_t g_reg = (1ull << OBS_AINB_BUTTON) | (1ull << OBS_AINB_TRIG) | (1ull << OBS_AINB_INT) | (1ull << OBS_AINB_ENTER);
static int g_have_build = 1;
void gate_obs_set(int id, void (*fn)(uint64_t *regs, int param)) { g_cb[id] = fn; }
int gate_obs_registered(int id) { return id > 0 && id < OBS_MAX && (g_reg >> id & 1); }
int dm_gd_have_build(void) { return g_have_build; }
static uint64_t g_now = 100000000000ull, g_press[16];
uint64_t now_ns(void) { return g_now; }
uint64_t dm_input_pressed_ns(int b) { return b >= 0 && b < 16 ? g_press[b] : 0; }
static int g_armed = 1;
static uint32_t g_armed_asked;
static uintptr_t g_guard_lo, g_guard_hi;
int dm_gd_bool(uint32_t hash) { g_armed_asked = hash; return g_armed; }
int dm_gd_peek(uint64_t a, void *out, uint64_t n) {
    if (a < 0x1000) return 0;
    if (g_guard_lo && a + n > g_guard_lo && a < g_guard_hi) return 0;
    memcpy(out, (void *)(uintptr_t)a, n);
    return 1;
}

// ---- a node of an AINB file: node -> owner -> resource -> the file's start; the name at the pool + its offset ----
typedef struct { uint8_t node[0x110], owner[0x40], res[0x60], file[0x200]; char button[0x80]; uint64_t mask_slot; uint32_t mask, ui; } fake_node;
static void put64(uint8_t *p, uint64_t v) { memcpy(p, &v, 8); }
static void put32(uint8_t *p, uint32_t v) { memcpy(p, &v, 4); }
static fake_node *fake(const char *file, uint16_t index) {
    fake_node *f = calloc(1, sizeof *f);
    put64(f->node + g_node[N_OWNER], (uint64_t)(uintptr_t)f->owner);
    memcpy(f->node + g_node[N_INDEX], &index, 2);
    put64(f->owner + g_node[N_RES], (uint64_t)(uintptr_t)f->res);
    put64(f->res + g_node[N_FILE], (uint64_t)(uintptr_t)f->file);
    put32(f->file + g_node[N_POOL], 0x100);   // the string pool
    put32(f->file + g_node[N_NAME], 0x10);    // the name, 0x10 into it
    strcpy((char *)f->file + 0x110, file);
    put64(f->node + 0x48, (uint64_t)(uintptr_t)f->button);   // the button wait's decided button (patches.py: param 0x48)
    f->mask_slot = (uint64_t)(uintptr_t)&f->mask;
    put64(f->node + 0x20, (uint64_t)(uintptr_t)&f->mask_slot);   // the checker's mask input (param 0x20)
    return f;
}
static void decide(fake_node *f, const char *button) {
    strcpy(f->button, button);
    uint64_t r[31] = {(uint64_t)(uintptr_t)f->node};
    g_cb[OBS_AINB_BUTTON](r, 0x48);
}
static void trig(fake_node *f, uint32_t mask) {
    f->mask = mask;
    uint64_t r[31] = {(uint64_t)(uintptr_t)f->node};
    g_cb[OBS_AINB_TRIG](r, 0x20);
}
static void ui(fake_node *f, uint32_t type) {   // the full-screen UI type's setter: an int behind a tagged pointer at +0x20 (patches.py: param 0x20)
    f->ui = type;
    put64(f->node + 0x20, (uint64_t)(uintptr_t)&f->ui | 1);
    uint64_t r[31] = {(uint64_t)(uintptr_t)f->node};
    g_cb[OBS_AINB_INT](r, 0x20);
}
static void enter(fake_node *f) {   // a node entered
    uint64_t r[31] = {(uint64_t)(uintptr_t)f->node};
    g_cb[OBS_AINB_ENTER](r, 0);
}
static const sr_start *start_row(const char *file) { for (int i = 0; i < DM_GAME_SR_NSTARTS; i++) if (!strcmp(g_starts[i].file, file)) return &g_starts[i]; return NULL; }

int main(void) {
    g_mod = &g_main; g_nmod = 1;
    char t[32];
    dm_speedrun_format(0, 0, t, sizeof t); CHECK(!strcmp(t, "0:00.00"), "0 s: 0:00.00");
    dm_speedrun_format(61234567890ull, 0, t, sizeof t); CHECK(!strcmp(t, "1:01.23"), "61.23 s: 1:01.23, centiseconds cut, not rounded");
    dm_speedrun_format(3723456000000ull, 0, t, sizeof t); CHECK(!strcmp(t, "1:02:03.45"), "an hour and more: H:MM:SS.cc");
    dm_speedrun_format(3723456000000ull, 1, t, sizeof t); CHECK(!strcmp(t, "1:02:03.456"), "with ms: H:MM:SS.mmm");
    CHECK(dm_speedrun_have() && dm_speedrun_loads() && g_cb[OBS_AINB_BUTTON] && g_cb[OBS_AINB_TRIG] && g_cb[OBS_AINB_INT] && g_cb[OBS_AINB_ENTER],
          "the profile has a timer and a loading screen, and all four gates have their callbacks");
    g_reg = 0;
    CHECK(!dm_speedrun_have() && !dm_speedrun_loads(), "an unregistered build without the gates offers neither timer nor loads");
    g_reg = (1ull << OBS_AINB_BUTTON) | (1ull << OBS_AINB_TRIG) | (1ull << OBS_AINB_INT) | (1ull << OBS_AINB_ENTER);
    g_have_build = 0;
    CHECK(!dm_speedrun_have(), "a build missing from gamedata.tsv offers no timer when an end row needs a flag");
    g_have_build = 1;

    // the rows of the profile: the confirmation's Start and the no-save menu's New Game; the final blow
    const sr_start *yes = start_row("ConfirmationNewGame.module"), *menu = start_row("NormalTitle.module");
    const sr_end *blow = &g_ends[0];
    CHECK(yes && menu && DM_GAME_SR_NENDS == 1 && !strcmp(blow->file, "GameSystemActor.event.root") && blow->mask == 0x80000 && blow->key == 3, "speedrun.tsv: two starts and the final blow on Y");

    fake_node *conf = fake(yes->file, (uint16_t)yes->node), *other = fake(yes->file, (uint16_t)(yes->node + 1)), *title = fake(menu->file, (uint16_t)menu->node);
    fake_node *with_save = fake(menu->file, 0), *gsa = fake(blow->file, (uint16_t)blow->node), *seq = fake("Event.module", (uint16_t)blow->node);
    uint64_t elapsed;

    decide(conf, "Pa_Button_01");
    CHECK(dm_speedrun_read(&elapsed, NULL, NULL) == DM_SR_IDLE, "Cancel (Pa_Button_01) starts nothing");
    decide(other, yes->button);
    CHECK(dm_speedrun_read(&elapsed, NULL, NULL) == DM_SR_IDLE, "the same button of another node of the file starts nothing");
    decide(with_save, menu->button);
    CHECK(dm_speedrun_read(&elapsed, NULL, NULL) == DM_SR_IDLE, "Continue, the first button of the menu with a save (node 0), starts nothing");
    trig(gsa, 0x80000);
    CHECK(dm_speedrun_read(&elapsed, NULL, NULL) == DM_SR_IDLE && !g_armed_asked, "a final blow before any start ends nothing and reads no GameData");

    // a button name right before an unmapped page (< 64 bytes readable) still starts the timer
    size_t blen = strlen(yes->button) + 1;
    g_guard_lo = (uintptr_t)conf->button + blen;
    g_guard_hi = g_guard_lo + 0x1000;
    g_press[yes->key] = g_now - 26000000;
    decide(conf, yes->button);
    g_guard_lo = g_guard_hi = 0;
    CHECK(dm_speedrun_read(&elapsed, NULL, NULL) == DM_SR_RUNNING && g_t0 == g_now - 26000000 && elapsed == 26000000,
          "Start starts it at the press, 26 ms before the game took it, even right before an unmapped page");
    g_now += 5000000000ull;
    g_press[menu->key] = g_now - 6300000000ull;   // a long frame read it late (6.3 s in a windowed run)
    decide(title, menu->button);
    CHECK(dm_speedrun_read(&elapsed, NULL, NULL) == DM_SR_RUNNING && g_t0 == g_now - 6300000000ull, "New Game again starts it from 0, at its press though the game read it 6.3 s later");
    g_now += 5000000000ull;
    g_press[menu->key] = g_now - 40000000000ull;   // older than the window: not the press the game acted on
    decide(title, menu->button);
    CHECK(dm_speedrun_read(&elapsed, NULL, NULL) == DM_SR_RUNNING && g_t0 == g_now, "a press 40 s old is not the one: the game's time");

    // loading screens: the profile's setter setting Loading stops the time without loads until another type replaces it
    uint64_t rta, lrt;
    int paused;
    const uint32_t loading = (uint32_t)g_load.type;
    fake_node *setter = fake(g_load.file, (uint16_t)g_load.node), *after = fake("AfterChangeBanc.module", 80), *prepare = fake("PrepareScreensOfLoading.module", 14);
    g_now += 1000000000ull;
    ui(prepare, loading);
    g_now += 9000000000ull;
    uint64_t rta0, lrt0;
    dm_speedrun_read(&rta0, &lrt0, &paused);
    CHECK(!paused && rta0 == lrt0, "Loading set by another node (the screen before the opening movie) stops nothing");
    g_now += 1000000000ull;
    ui(setter, loading);
    g_now += 2500000000ull;
    dm_speedrun_read(&rta, &lrt, &paused);
    CHECK(paused && rta - lrt == 2500000000ull, "a loading screen stops the time without loads, not the real time");
    ui(setter, loading);
    g_now += 500000000ull;
    ui(after, 0);
    g_now += 1000000000ull;
    dm_speedrun_read(&rta, &lrt, &paused);
    CHECK(!paused && rta - lrt == 3000000000ull && g_loads == 1, "Loading set again changes nothing; None ends it: 3 s out, one loading screen");
    ui(after, 18);
    CHECK(g_loads == 1 && rta - lrt == 3000000000ull, "another type after None changes nothing");
    // a movie during a load (a new file's prologue hides the opening's load): its time counts, brief stalls included, the rest of the load does not
    ui(setter, loading);
    g_now += 1000000000ull;
    for (int i = 0; i < 600; i++) { dm_speedrun_picture(); g_now += 16666666ull; }   // 10 s of a 60-pictures-a-second movie
    dm_speedrun_picture();
    g_now += 250000000ull;   // a 250 ms stall mid-movie still counts as movie time (under 500 ms)
    dm_speedrun_picture();
    dm_speedrun_read(&rta, &lrt, &paused);
    CHECK(!paused, "a movie playing in a load (brief stall included): the time without loads runs");
    g_now += 2000000000ull;
    dm_speedrun_read(&rta, &lrt, &paused);
    CHECK(paused, "the movie over, the load still on: it stops");
    ui(after, 0);
    dm_speedrun_read(&rta, &lrt, &paused);
    CHECK(!paused && rta - lrt == 3000000000ull + 1000000000ull + 2000000000ull && g_loads == 2, "the load before and after the movie is out, 3 s more; the movie's time counts");
    fake_node *icon = fake(g_load.end_file, (uint16_t)g_load.end_node), *icon_elsewhere = fake("CloseLoadingFade.module", (uint16_t)g_load.end_node);
    ui(setter, loading);
    g_now += 2000000000ull;
    enter(icon_elsewhere);
    CHECK(g_loading, "the end node's number in another file ends nothing");
    enter(icon);
    g_now += 150000000000ull;   // the map's boot event, before the type goes back to None
    ui(after, 0);
    dm_speedrun_read(&rta, &lrt, &paused);
    CHECK(!paused && rta - lrt == 8000000000ull && g_loads == 3, "the loading icon's fade-out ends a load: the boot event after it counts, 2 s out");

    // Reset Game (⌘R) during a loading screen ends the interrupted load while keeping the run going
    ui(setter, loading);
    g_now += 1000000000ull;
    dm_speedrun_host_reset();
    g_now += 4000000000ull;   // rebooting back to the title: counts as real play time, not a map load
    dm_speedrun_read(&rta, &lrt, &paused);
    CHECK(!paused && rta - lrt == 9000000000ull && g_loads == 4, "a host reset during a load ends that load and keeps the run counting");

    uint64_t t0 = g_t0;
    g_now += 3600000000000ull;
    trig(gsa, 0x1);
    CHECK(dm_speedrun_read(&elapsed, NULL, NULL) == DM_SR_RUNNING && !g_armed_asked, "A (bit 0) at the key wait ends nothing");
    trig(seq, 0x80000);
    CHECK(dm_speedrun_read(&elapsed, NULL, NULL) == DM_SR_RUNNING && !g_armed_asked, "Y read by another file's checker ends nothing");
    g_armed = 0;
    trig(gsa, 0x80000);
    CHECK(dm_speedrun_read(&elapsed, NULL, NULL) == DM_SR_RUNNING && g_armed_asked == blow->armed, "Y at an earlier key wait, its flag clear, ends nothing");
    g_armed = -1;
    trig(gsa, 0x80000);
    CHECK(dm_speedrun_read(&elapsed, NULL, NULL) == DM_SR_RUNNING, "an unread flag ends nothing");

    char dir[] = "/tmp/t_speedrun.XXXXXX", save[96], path[96], line[256] = "";
    CHECK(mkdtemp(dir) != NULL, "a scratch data folder");
    snprintf(save, sizeof save, "%s/save/", dir);   // trailing slash included
    snprintf(path, sizeof path, "%s/speedrun.tsv", dir);
    setenv("DM_SAVE", save, 1);
    dm_speedrun_set_on(1);
    dm_speedrun_set_on(0);   // hidden again before the final blow: the run was shown, so it still records
    g_armed = 1;
    g_press[blow->key] = g_now - 17000000;
    // tagged AINB input pointers on both indirections
    gsa->mask_slot = (uint64_t)(uintptr_t)&gsa->mask | 2;
    put64(gsa->node + 0x20, (uint64_t)(uintptr_t)&gsa->mask_slot | 1);
    trig(gsa, 0x80000 | 0x1);
    CHECK(dm_speedrun_read(&elapsed, &lrt, NULL) == DM_SR_DONE && elapsed == g_now - 17000000 - t0 && elapsed - lrt == 9000000000ull,
          "Y at the final key wait (tagged pointers, flag set) ends it at the press; the time without loads 9 s less");
    uint64_t done = elapsed, done_lrt = lrt;
    g_now += 1000000000ull;
    CHECK(dm_speedrun_read(&elapsed, NULL, NULL) == DM_SR_DONE && elapsed == done, "a finished time stays still");
    trig(gsa, 0x80000);
    CHECK(dm_speedrun_read(&elapsed, NULL, NULL) == DM_SR_DONE && elapsed == done, "the next frame's read changes nothing");

    FILE *f = fopen(path, "r");
    int rows = 0;
    if (f) { while (fgets(line, sizeof line, f)) rows++; fclose(f); }
    char want[32], want_lrt[32];
    dm_speedrun_format(done, 1, want, sizeof want);
    dm_speedrun_format(done_lrt, 1, want_lrt, sizeof want_lrt);
    CHECK(rows == 2 && strstr(line, want) && strstr(line, want_lrt) && strstr(line, "\t4\t33fa6c2c23848282a77e8b88a0a93f48"),
          "both times are appended to speedrun.tsv beside the save, under a header, even when hidden mid-run");

    // a second finished run appends without repeating the header; a run started during a load with an earlier press keeps lrt == 0 through the load
    dm_speedrun_reset("test");
    CHECK(dm_speedrun_read(&elapsed, &lrt, NULL) == DM_SR_IDLE && elapsed == 0 && lrt == 0, "a reset clears it");
    dm_speedrun_set_on(1);
    ui(setter, loading);
    g_now += 1000000000ull;
    g_press[yes->key] = g_now - 26000000;
    decide(conf, yes->button);
    g_now += 2000000000ull;
    CHECK(dm_speedrun_read(&rta, &lrt, &paused) == DM_SR_RUNNING && paused && rta == 2026000000ull && lrt == 0,
          "a new file started during a loading screen (press 26 ms earlier): its time without loads stays 0 until the screen's end");
    ui(after, 0);
    CHECK(dm_speedrun_read(&rta, &lrt, &paused) == DM_SR_RUNNING && !paused && g_loads == 1, "and runs once it ends");
    g_now += 5000000000ull;
    g_press[blow->key] = g_now;
    trig(gsa, 0x80000);
    rows = 0;
    int headers = 0;
    f = fopen(path, "r");
    if (f) { while (fgets(line, sizeof line, f)) { rows++; headers += line[0] == '#'; } fclose(f); }
    CHECK(rows == 3 && headers == 1, "a second finished run appends a row without writing a second header");
    dm_speedrun_set_on(0);
    CHECK(!dm_speedrun_on(), "Game > Speedrun Timer turns it off");

    free(conf); free(other); free(title); free(with_save); free(gsa); free(seq);
    free(setter); free(after); free(prepare); free(icon); free(icon_elsewhere);
    unlink(path); rmdir(dir);
    printf("%d checks, %d failed\n", checks, fails);
    return fails != 0;
}
