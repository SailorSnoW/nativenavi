// The amiibo library (nfp) with no tag and with a scanned amiibo file.
// Exercise the real forced registrations, no guest SDK.
#include "../hle_sdk16.c"
#include "t_files.h"

static int checks, fails;
#define CHECK(c, msg) do { checks++; if (!(c)) { fails++; fprintf(stderr, "FAIL: %s\n", msg); } } while (0)
module_t *g_mod;
int g_nmod;
uint64_t g_t0_ns;
static _Atomic uint64_t test_now = 1000000000ull;
static _Atomic int test_real_clock;
uint64_t now_ns(void) {
    if (atomic_load(&test_real_clock)) return clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    return atomic_load(&test_now);
}
int dm_game_imports(const char *prefix) { (void)prefix; return 0; }
module_t *module_of(const void *p) { (void)p; return NULL; }
void dm_backtrace(uint64_t fp) { (void)fp; }
void hle_bind_system_event(void *ev, int autoclear) { (void)ev; (void)autoclear; }
void hle_signal_system_event(void *ev) { (void)ev; }
// The included SDK source also registers vsync hooks; nfp must never enter them.
uint64_t hle_system_event_binding(void *ev) { (void)ev; abort(); }
int hle_signal_system_event_binding(uint64_t binding) { (void)binding; abort(); }
uint32_t hle_hid_connected_npad(void) { return 0; }
void dm_mii_default_charinfo(void *out) { memset(out, 0, 0x58); }
const char *dm_system_dir(char *buf, size_t n) { (void)buf; (void)n; const char *v = getenv("DM_SYSTEM_DIR"); return v ? v : "build/t_nfc.none"; }
void dm_host_helper_qos(qos_class_t q) { (void)q; }
static _Atomic int g_race_stop;
static void *race_reader(void *arg) {   // the menu's name and the game's state polls against scans and removals
    const NfpDeviceHandle *h = arg; char name[128];
    while (!atomic_load(&g_race_stop)) { dm_amiibo_name(name, sizeof name); (void)h_nfp_State(h); }
    return NULL;
}
static void *forced(const hle_force_ent *e, const char *name) {
    // ASan places redzones between section globals; inspect the emitted registration
    // objects individually instead of treating the Mach-O section as a packed array.
    CHECK(!strcmp(e->name, name) && e->fn, "forced registration has the exact public symbol and a function");
    CHECK(e->why && e->why[0], "forced hook has a reason");
    return e->fn;
}

int main(void) {
    void (*nfp_init)(void) = forced(&hle_force_h_nfp_Init, "_ZN2nn3nfp10InitializeEv");
    void (*nfp_fini)(void) = forced(&hle_force_h_nfp_Fini, "_ZN2nn3nfp8FinalizeEv");
    Result (*list)(NfpDeviceHandle *, int *, int) = forced(&hle_force_h_nfp_List, "_ZN2nn3nfp11ListDevicesEPNS0_12DeviceHandleEPii");
    Result (*start)(const NfpDeviceHandle *) = forced(&hle_force_h_nfp_Start, "_ZN2nn3nfp14StartDetectionERKNS0_12DeviceHandleE");
    Result (*stop)(const NfpDeviceHandle *) = forced(&hle_force_h_nfp_Stop, "_ZN2nn3nfp13StopDetectionERKNS0_12DeviceHandleE");
    int (*device_state)(const NfpDeviceHandle *) = forced(&hle_force_h_nfp_State, "_ZN2nn3nfp14GetDeviceStateERKNS0_12DeviceHandleE");
    Result (*tag_info)(void *, const NfpDeviceHandle *) = forced(&hle_force_h_nfp_TagInfo, "_ZN2nn3nfp10GetTagInfoEPNS0_7TagInfoERKNS0_12DeviceHandleE");
    if (fails) return 1;
    nfp_init();
    struct { uint64_t before; NfpDeviceHandle handle; uint64_t after; } device;
    memset(&device, 0xa5, sizeof device);
    int count = -1;
    CHECK(list(&device.handle, &count, 1) == RES_OK && count == 1, "one NFP device is listed");
    CHECK(device.before == UINT64_C(0xa5a5a5a5a5a5a5a5) && device.after == UINT64_C(0xa5a5a5a5a5a5a5a5), "device enumeration respects output bounds");
    CHECK(start(&device.handle) == RES_OK && device_state(&device.handle) == NFP_STATE_SEARCH, "NFP detection can search without a tag");
    for (int pass = 0; pass < 3; pass++) {
        unsigned char output[0x80]; memset(output, 0x5a, sizeof output);
        CHECK(tag_info(output + 16, &device.handle) == (115u | 97u << 9), "tag access returns tag-not-found");
        int unchanged = 1; for (unsigned i = 0; i < sizeof output; i++) if (output[i] != 0x5a) unchanged = 0;
        CHECK(unchanged, "no-tag result neither fabricates tag data nor overwrites guards");
        CHECK(device_state(&device.handle) == NFP_STATE_SEARCH, "a tag query with no tag leaves the detection searching");
    }
    CHECK(stop(&device.handle) == RES_OK && device_state(&device.handle) == NFP_STATE_INIT, "NFP detection stops normally");
    nfp_fini();
    {   // A scanned amiibo file: found by a running or a later detection, read from the dump's plain blocks, its application area kept under DM_SYSTEM_DIR
        Result (*model_info)(uint8_t *, const NfpDeviceHandle *) = forced(&hle_force_h_nfp_ModelInfo, "_ZN2nn3nfp12GetModelInfoEPNS0_9ModelInfoERKNS0_12DeviceHandleE");
        Result (*mount)(const NfpDeviceHandle *, int, int) = forced(&hle_force_h_nfp_Mount, "_ZN2nn3nfp5MountERKNS0_12DeviceHandleENS0_9ModelTypeENS0_11MountTargetE");
        Result (*flush)(const NfpDeviceHandle *) = forced(&hle_force_h_nfp_Flush, "_ZN2nn3nfp5FlushERKNS0_12DeviceHandleE");
        Result (*common)(uint8_t *, const NfpDeviceHandle *) = forced(&hle_force_h_nfp_CommonInfo, "_ZN2nn3nfp13GetCommonInfoEPNS0_10CommonInfoERKNS0_12DeviceHandleE");
        Result (*reg)(uint8_t *, const NfpDeviceHandle *) = forced(&hle_force_h_nfp_RegInfo, "_ZN2nn3nfp15GetRegisterInfoEPNS0_12RegisterInfoERKNS0_12DeviceHandleE");
        Result (*open_area)(const NfpDeviceHandle *, uint32_t) = forced(&hle_force_h_nfp_OpenArea, "_ZN2nn3nfp19OpenApplicationAreaERKNS0_12DeviceHandleEj");
        Result (*create_area)(const NfpDeviceHandle *, const uint8_t *) = forced(&hle_force_h_nfp_CreateArea, "_ZN2nn3nfp21CreateApplicationAreaERKNS0_12DeviceHandleERKNS0_25ApplicationAreaCreateInfoE");
        Result (*recreate_area)(const NfpDeviceHandle *, const uint8_t *) = forced(&hle_force_h_nfp_RecreateArea, "_ZN2nn3nfp23RecreateApplicationAreaERKNS0_12DeviceHandleERKNS0_25ApplicationAreaCreateInfoE");
        Result (*get_area)(void *, uint64_t *, const NfpDeviceHandle *, uint64_t) = forced(&hle_force_h_nfp_GetArea, "_ZN2nn3nfp18GetApplicationAreaEPvPmRKNS0_12DeviceHandleEm");
        Result (*set_area)(const NfpDeviceHandle *, const void *, uint64_t) = forced(&hle_force_h_nfp_SetArea, "_ZN2nn3nfp18SetApplicationAreaERKNS0_12DeviceHandleEPKvm");
        char root[512], sys[560], blocked[600], path[600], cmd[700], name[128]; const char *tmp = getenv("TMPDIR");
        snprintf(root, sizeof root, "%s/t_nfc.%d", tmp && *tmp ? tmp : "/tmp", (int)getpid()); mkdir(root, 0755);
        snprintf(sys, sizeof sys, "%s/system", root); unsetenv("DM_ROOT"); setenv("DM_SYSTEM_DIR", sys, 1);
        uint8_t dump[540]; memset(dump, 0, sizeof dump);
        static const uint8_t head[] = {0x04, 0x11, 0x22, 0xBF, 0x33, 0x44, 0x55, 0x66, 0x44, 0x48, 0x0F, 0xE0, 0xF1, 0x10, 0xFF, 0xEE, 0xA5, 0x01, 0x02};
        static const uint8_t model[] = {0x01, 0x00, 0x00, 0x01, 0x03, 0x4B, 0x09, 0x02};   // character 0x0100, variant 0, figure type 1 (card), model 0x034B, series 9
        memcpy(dump, head, sizeof head); memcpy(dump + 0x54, model, sizeof model);
        snprintf(path, sizeof path, "%s/Link.bin", root);
        FILE *f = fopen(path, "wb"); fwrite(dump, 1, sizeof dump, f); fclose(f);
        snprintf(cmd, sizeof cmd, "%s/short.bin", root); f = fopen(cmd, "wb"); fwrite(dump, 1, 100, f); fclose(f);
        CHECK(dm_amiibo_scan(cmd) == 0 && !dm_amiibo_name(name, sizeof name) && !name[0], "a file that is no amiibo dump is refused");
        nfp_init();
        NfpDeviceHandle h = {NFP_DEVICE_ID, {0}}; uint8_t out[0x100];
        CHECK(dm_amiibo_scan(path) == 1 && dm_amiibo_name(name, sizeof name) && !strcmp(name, "Link"), "an amiibo dump goes on the reader");
        CHECK(device_state(&h) == NFP_STATE_INIT, "no detection runs: the game sees nothing yet");
        start(&h);
        CHECK(device_state(&h) == NFP_STATE_FOUND, "a detection finds the amiibo scanned before it");
        CHECK(dm_amiibo_scan(path) == -1, "no scan over an amiibo the game has found");
        CHECK(model_info(out, &h) == NFP_RES_WRONG_STATE, "model info needs a mounted tag");
        CHECK(tag_info(out, &h) == RES_OK && !memcmp(out, "\x04\x11\x22\x33\x44\x55\x66", 7) && out[0x0A] == 7 && out[0x20] == 1 && out[0x24] == 2, "tag info: the 7-byte UID without its check byte, NFC-A type 2");
        CHECK(mount(&h, 0, 3) == RES_OK && device_state(&h) == NFP_STATE_MOUNTED, "mount");
        CHECK(dm_amiibo_scan(path) == -1 && device_state(&h) == NFP_STATE_MOUNTED, "no scan over a mounted amiibo");
        CHECK(model_info(out, &h) == RES_OK && !memcmp(out, "\x01\x00\x00\x09\x4B\x03\x01", 7), "model info: the series at +3, the model number in host byte order at +4, the figure type at +6");
        CHECK(common(out, &h) == RES_OK && out[4] == 0x02 && out[5] == 0x01 && out[8] == 0xD8, "common info: the write counter and the application area size");
        CHECK(reg(out, &h) == RES_OK && !strcmp((char *)out + 0x5C, "NativeNavi"), "register info: the host's owner");
        CHECK(open_area(&h, 0x1019C800) == NFP_RES_AREA_NOT_CREATED, "a fresh amiibo has no application area");
        uint8_t info[0x48] = {0}, data[4] = {1, 2, 3, 4}; uint32_t id = 0x1019C800; uint64_t size = 4, huge = 1ull << 32 | 4; const void *dp = data;
        memcpy(info, &id, 4); memcpy(info + 8, &dp, 8); memcpy(info + 0x10, &huge, 8);
        CHECK(create_area(&h, info) == NFP_RES_WRONG_AREA_SIZE, "the create info's size is a size_t: 4 in its low word is not 4");
        CHECK(create_area(&h, NULL) == NFP_RES_WRONG_AREA_SIZE, "no create info");
        memcpy(info + 0x10, &size, 8);
        CHECK(create_area(&h, info) == RES_OK, "the application area is created");
        CHECK(create_area(&h, info) == NFP_RES_AREA_EXISTS, "and only once");
        uint64_t got = 1; uint8_t area[0xD8];
        CHECK(get_area(area, &got, &h, sizeof area) == NFP_RES_AREA_NOT_CREATED && got == 0, "a created area is opened before it is read");
        CHECK(open_area(&h, 0x1019C800) == RES_OK, "the created area opens");
        uint8_t nines[4] = {9, 9, 9, 9};
        CHECK(set_area(&h, nines, sizeof nines) == RES_OK, "a write without a flush");
        dm_amiibo_remove();
        CHECK(dm_amiibo_scan(path) == 1 && mount(&h, 0, 3) == RES_OK && open_area(&h, 0x1019C800) == RES_OK, "the amiibo scanned again");
        CHECK(get_area(area, &got, &h, sizeof area) == RES_OK && !memcmp(area, data, 4), "the write without a flush went with the amiibo");
        uint8_t five = 5; CHECK(set_area(&h, &five, 1) == RES_OK, "a write to the application area");
        CHECK(flush(&h) == RES_OK && device_state(&h) == NFP_STATE_MOUNTED, "a flush leaves the amiibo mounted");
        char area_file[640]; struct stat area_st;
        snprintf(area_file, sizeof area_file, "%s/host/amiibo/04112233445566.area", sys);
        CHECK(stat(area_file, &area_st) == 0 && area_st.st_size == (off_t)(4 + NFP_AREA_SIZE), "the application area file lives under DM_SYSTEM_DIR/host/amiibo");
        setenv("DM_SYSTEM_DIR", "", 1);
        CHECK(!nfp_area_path(area_file, sizeof area_file, 0), "an empty DM_SYSTEM_DIR does not resolve to /host/amiibo");
        setenv("DM_SYSTEM_DIR", sys, 1);
        snprintf(blocked, sizeof blocked, "%s/file", root); f = fopen(blocked, "wb"); if (f) fclose(f);
        strlcat(blocked, "/system", sizeof blocked); setenv("DM_SYSTEM_DIR", blocked, 1);   // under a file: no folder can be made
        uint32_t other = 0x20202020; memcpy(info, &other, 4);
        CHECK(recreate_area(&h, info) == NFP_RES_WRITE_FAILED && open_area(&h, 0x1019C800) == RES_OK, "a recreate that cannot be written leaves the area as it was");
        CHECK(set_area(&h, nines, sizeof nines) == RES_OK && flush(&h) == NFP_RES_WRITE_FAILED, "a flush that cannot be written says so");
        setenv("DM_SYSTEM_DIR", sys, 1);
        stop(&h);
        CHECK(!dm_amiibo_name(name, sizeof name), "the detection that found it ends the scan");
        start(&h);
        CHECK(device_state(&h) == NFP_STATE_SEARCH, "the next detection needs a new scan");
        CHECK(dm_amiibo_scan(path) && device_state(&h) == NFP_STATE_FOUND, "a scan during a detection is found at once");
        CHECK(mount(&h, 0, 3) == RES_OK && open_area(&h, 1) == NFP_RES_WRONG_AREA_ID && open_area(&h, 0x1019C800) == RES_OK, "the saved application area opens by its access ID only");
        CHECK(get_area(area, &got, &h, sizeof area) == RES_OK && got == 0xD8 && area[0] == 5 && area[1] == 0 && area[3] == 0, "the flushed area comes back from DM_SYSTEM_DIR, the rest of it zero");
        CHECK(recreate_area(&h, info) == RES_OK && open_area(&h, 0x1019C800) == NFP_RES_WRONG_AREA_ID && open_area(&h, other) == RES_OK, "a recreate replaces another game's area");
        dm_amiibo_remove();
        CHECK(device_state(&h) == NFP_STATE_REMOVED && tag_info(out, &h) == NFP_RES_TAG_NOT_FOUND, "taking the amiibo away is seen by the game");
        CHECK(dm_amiibo_scan(path) == 1 && device_state(&h) == NFP_STATE_FOUND, "a scan after a removal is found by the same detection");
        // Timed virtual tap lifecycle and Horizon Mount state contract
        atomic_fetch_add(&test_now, 10 * NFP_TAP_HOLD_NS);
        CHECK(device_state(&h) == NFP_STATE_FOUND, "an unmounted amiibo waits indefinitely until the game mounts it");
        CHECK(mount(&h, 0, 3) == RES_OK && device_state(&h) == NFP_STATE_MOUNTED, "first Mount enters mounted and arms the tap window");
        CHECK(mount(&h, 0, 3) == NFP_RES_WRONG_STATE && device_state(&h) == NFP_STATE_MOUNTED, "a second Mount while already mounted returns WrongDeviceState (Horizon contract)");
        atomic_fetch_add(&test_now, NFP_TAP_HOLD_NS);
        CHECK(mount(&h, 0, 3) == NFP_RES_TAG_NOT_FOUND && device_state(&h) == NFP_STATE_REMOVED && !dm_amiibo_name(name, sizeof name), "after the tap window, Mount lifts the tag");
        // OpenApplicationArea lifts after the tap window both when already open and when opening fails (area_open == 0)
        CHECK(dm_amiibo_scan(path) == 1 && mount(&h, 0, 3) == RES_OK, "scan and mount for OpenApplicationArea expiry (unopened/wrong ID)");
        CHECK(open_area(&h, 0x1019C800) == NFP_RES_WRONG_AREA_ID, "wrong access ID leaves area_open == 0 within the tap window");
        atomic_fetch_add(&test_now, NFP_TAP_HOLD_NS);
        CHECK(open_area(&h, 0x1019C800) == NFP_RES_TAG_NOT_FOUND && device_state(&h) == NFP_STATE_REMOVED, "OpenApplicationArea lifts after tap expiry even when area_open was 0");
        CHECK(dm_amiibo_scan(path) == 1 && mount(&h, 0, 3) == RES_OK, "scan and mount for OpenApplicationArea expiry (already open)");
        CHECK(open_area(&h, other) == RES_OK && open_area(&h, other) == RES_OK, "reopening an open area within the tap window succeeds");
        atomic_fetch_add(&test_now, NFP_TAP_HOLD_NS);
        CHECK(open_area(&h, other) == NFP_RES_TAG_NOT_FOUND && device_state(&h) == NFP_STATE_REMOVED, "OpenApplicationArea on an open area lifts after tap expiry");
        // Scanning a second amiibo directly after the previous tap expires succeeds
        CHECK(dm_amiibo_scan(path) == 1 && mount(&h, 0, 3) == RES_OK, "scan and mount before back-to-back scan");
        atomic_fetch_add(&test_now, NFP_TAP_HOLD_NS);
        CHECK(dm_amiibo_scan(path) == 1 && device_state(&h) == NFP_STATE_FOUND, "scanning another amiibo after tap expiry lifts the expired tag and activates the new one");
        // Unflushed SetApplicationArea defers lifting until Flush (which re-arms a follow-up window)
        CHECK(mount(&h, 0, 3) == RES_OK && open_area(&h, other) == RES_OK, "mount and open area for dirty-write deferral");
        uint8_t six = 6;
        CHECK(set_area(&h, &six, 1) == RES_OK, "dirty area write accepted");
        atomic_fetch_add(&test_now, 10 * NFP_TAP_HOLD_NS);
        CHECK(device_state(&h) == NFP_STATE_MOUNTED, "dirty area write defers tap expiry");
        CHECK(flush(&h) == RES_OK && device_state(&h) == NFP_STATE_MOUNTED, "Flush commits and re-arms the tap window");
        atomic_fetch_add(&test_now, NFP_TAP_HOLD_NS);
        CHECK(device_state(&h) == NFP_STATE_REMOVED, "tag lifts cleanly after Flush's follow-up window");
        // Async dispatch_after_f timer lifts without any guest NFP call (poll g_tag.present without calling nfp_expire_locked)
        g_nfp_tap_hold_ns = 20000000ull;   // 20 ms for a fast real-clock timer check
        atomic_store(&test_real_clock, 1);
        CHECK(dm_amiibo_scan(path) == 1 && mount(&h, 0, 3) == RES_OK, "scan and mount for async tap timer");
        int lifted_async = 0;
        for (int i = 0; i < 100 && !lifted_async; i++) {
            pthread_mutex_lock(&g_nfp_mu);
            lifted_async = !g_tag.present && g_nfp_state == NFP_STATE_REMOVED;
            pthread_mutex_unlock(&g_nfp_mu);
            if (!lifted_async) usleep(5000);
        }
        CHECK(lifted_async && device_state(&h) == NFP_STATE_REMOVED && !dm_amiibo_name(name, sizeof name), "async tap timer lifts without any guest NFP call");
        atomic_store(&test_real_clock, 0);
        g_nfp_tap_hold_ns = NFP_TAP_HOLD_NS;
        nfp_fini();
        CHECK(device_state(&h) == NFP_STATE_INIT && !dm_amiibo_name(name, sizeof name), "finalize ends the detection and the amiibo it found");
        nfp_init();
        CHECK(dm_amiibo_scan(path) == 1, "scanned before a reset");
        dm_sdk16_reset();
        start(&h);
        CHECK(device_state(&h) == NFP_STATE_FOUND && mount(&h, 0, 3) == RES_OK && open_area(&h, other) == RES_OK, "a reset keeps an amiibo the game had not found, with its saved area");
        stop(&h);
        pthread_t th; atomic_store(&g_race_stop, 0);
        CHECK(!pthread_create(&th, NULL, race_reader, &h), "a reader thread");
        for (int i = 0; i < 30; i++) { start(&h); dm_amiibo_scan(path); (void)mount(&h, 0, 3); dm_amiibo_remove(); stop(&h); }
        atomic_store(&g_race_stop, 1); pthread_join(th, NULL);
        nfp_fini();
        unsetenv("DM_SYSTEM_DIR");
        if (t_rmtree(root)) fails++;
    }
    printf("nfp: %d checks, %d failed\n", checks, fails);
    return fails != 0;
}
