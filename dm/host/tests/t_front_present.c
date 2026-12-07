// The Mac front end's policies (../front_mac_present.h): the Metal layer non-opaque only in fullscreen on a mirrored display, or as DM_MAC_COMPOSITED forces;
// the screen's mode in fullscreen (DM_SCREEN_MATCH, front_mac_keep_vrr).
#include "../front_mac_present.h"
#include <stdio.h>
#include <string.h>

static int checks, fails;
#define CHECK(c, msg) do { checks++; if (!(c)) { fails++; fprintf(stderr, "FAIL: %s (line %d)\n", msg, __LINE__); } } while (0)

int main(void) {
    CHECK(front_mac_composited_mode(NULL) == FRONT_MAC_COMP_AUTO, "NULL -> auto");
    CHECK(front_mac_composited_mode("") == FRONT_MAC_COMP_AUTO, "empty -> auto");
    CHECK(front_mac_composited_mode("auto") == FRONT_MAC_COMP_AUTO, "auto -> auto");
    CHECK(front_mac_composited_mode("0") == FRONT_MAC_COMP_OFF, "0 -> forced opaque");
    CHECK(front_mac_composited_mode("1") == FRONT_MAC_COMP_ON, "1 -> forced non-opaque");
    CHECK(front_mac_composited_mode("2") == FRONT_MAC_COMP_ON, "nonzero -> forced non-opaque");
    CHECK(front_mac_composited_mode("bogus") == FRONT_MAC_COMP_AUTO, "invalid -> auto");

    CHECK(front_mac_layer_opaque(FRONT_MAC_COMP_AUTO, 0, 0) == 1, "auto window unmirrored -> opaque");
    CHECK(front_mac_layer_opaque(FRONT_MAC_COMP_AUTO, 0, 1) == 1, "auto window mirrored -> opaque");
    CHECK(front_mac_layer_opaque(FRONT_MAC_COMP_AUTO, 1, 0) == 1, "auto fullscreen unmirrored -> opaque");
    CHECK(front_mac_layer_opaque(FRONT_MAC_COMP_AUTO, 1, 1) == 0, "auto fullscreen mirrored -> non-opaque");

    for (int fs = 0; fs <= 1; fs++) {
        for (int mir = 0; mir <= 1; mir++) {
            CHECK(front_mac_layer_opaque(FRONT_MAC_COMP_ON, fs, mir) == 0, "DM_MAC_COMPOSITED=1 -> always non-opaque");
            CHECK(front_mac_layer_opaque(FRONT_MAC_COMP_OFF, fs, mir) == 1, "DM_MAC_COMPOSITED=0 -> always opaque");
        }
    }

    CHECK(!strcmp(front_mac_layer_opaque_why(FRONT_MAC_COMP_ON, 0, 0), "DM_MAC_COMPOSITED=1"), "why ON");
    CHECK(!strcmp(front_mac_layer_opaque_why(FRONT_MAC_COMP_OFF, 1, 1), "DM_MAC_COMPOSITED=0"), "why OFF");
    CHECK(!strcmp(front_mac_layer_opaque_why(FRONT_MAC_COMP_AUTO, 0, 1), "window"), "why window");
    CHECK(!strcmp(front_mac_layer_opaque_why(FRONT_MAC_COMP_AUTO, 1, 0), "fullscreen on an unmirrored display"), "why fullscreen unmirrored");
    CHECK(!strcmp(front_mac_layer_opaque_why(FRONT_MAC_COMP_AUTO, 1, 1), "fullscreen on a mirrored display"), "why fullscreen mirrored");

    CHECK(front_mac_screen_match_mode(NULL) == FRONT_MAC_MATCH_AUTO, "DM_SCREEN_MATCH unset -> auto");
    CHECK(front_mac_screen_match_mode("0") == FRONT_MAC_MATCH_OFF, "0 -> keeps every mode");
    CHECK(front_mac_screen_match_mode("1") == FRONT_MAC_MATCH_FIXED, "1 -> a fixed-rate mode for variable-refresh screens too");
    CHECK(front_mac_screen_match_mode("") == FRONT_MAC_MATCH_AUTO, "empty -> auto");
    CHECK(front_mac_screen_match_mode("2") == FRONT_MAC_MATCH_AUTO, "other -> auto");

    // kept only by default, for 30 / 60 Hz requests, where the 120 Hz link paces the screen and no fixed candidate of 120 Hz or more exists
    CHECK(front_mac_keep_vrr(FRONT_MAC_MATCH_AUTO, 1, 60, 60, 1) == 1, "auto, VRR, 60 Hz asked, fixed 60 candidate, 120 Hz link -> kept");
    CHECK(front_mac_keep_vrr(FRONT_MAC_MATCH_AUTO, 1, 30, 60, 1) == 1, "auto, VRR, 30 Hz asked, fixed 60 candidate, 120 Hz link -> kept");
    CHECK(front_mac_keep_vrr(FRONT_MAC_MATCH_AUTO, 1, 60, 0, 1) == 1, "auto, VRR, 60 Hz asked, no fixed candidate, 120 Hz link -> kept");
    CHECK(front_mac_keep_vrr(FRONT_MAC_MATCH_AUTO, 1, 60, 120, 1) == 0, "240 Hz VRR with a fixed 120 Hz candidate -> fixed 120 Hz");
    CHECK(front_mac_keep_vrr(FRONT_MAC_MATCH_AUTO, 1, 30, 120, 1) == 0, "240 Hz VRR at 30 Hz asked with a fixed 120 Hz candidate -> fixed 120 Hz");
    CHECK(front_mac_keep_vrr(FRONT_MAC_MATCH_AUTO, 1, 120, 60, 1) == 0, "120 Hz asked -> the mode search decides");
    CHECK(front_mac_keep_vrr(FRONT_MAC_MATCH_FIXED, 1, 60, 60, 1) == 0, "DM_SCREEN_MATCH=1 -> fixed-rate mode");
    CHECK(front_mac_keep_vrr(FRONT_MAC_MATCH_FIXED, 1, 30, 60, 1) == 0, "DM_SCREEN_MATCH=1 at 30 Hz asked -> fixed-rate mode");
    CHECK(front_mac_keep_vrr(FRONT_MAC_MATCH_AUTO, 0, 60, 60, 1) == 0, "a fixed-rate mode is not kept as VRR");
    CHECK(front_mac_keep_vrr(FRONT_MAC_MATCH_AUTO, 1, 60, 60, 0) == 0, "no 120 Hz link (144 Hz, or DM_PRESENT_LINK set) -> fixed-rate mode");
    CHECK(front_mac_keep_vrr(FRONT_MAC_MATCH_AUTO, 1, 0, 60, 1) == 0, "nothing asked -> not kept");

    CHECK(!front_mac_window_top(NULL) && !front_mac_window_top("") && !front_mac_window_top("0") && !front_mac_window_top("bogus"), "DM_WINDOW_TOP unset, empty, 0 or junk -> off");
    CHECK(front_mac_window_top("1") && front_mac_window_top("2"), "DM_WINDOW_TOP non-zero -> on");
    CHECK(!front_mac_want_fullscreen(NULL, 0) && !front_mac_want_fullscreen("0", 0), "DM_FULLSCREEN unset or 0 -> a window");
    CHECK(front_mac_want_fullscreen("1", 0) && front_mac_want_fullscreen("yes", 0), "DM_FULLSCREEN any other value -> fullscreen");
    CHECK(!front_mac_want_fullscreen("1", 1) && !front_mac_want_fullscreen("yes", 1), "DM_WINDOW_TOP drops a startup DM_FULLSCREEN");

    CHECK(front_mac_keep_focus(NULL, NULL, NULL) == 0, "DM_FOCUS_KEEP unset without scripts -> off");
    CHECK(front_mac_keep_focus(NULL, "24:A", NULL) == 1, "DM_KEYS keeps focus by default");
    CHECK(front_mac_keep_focus(NULL, NULL, "/tmp/ctl") == 1, "DM_CTL keeps focus by default");
    CHECK(front_mac_keep_focus("0", "24:A", "/tmp/ctl") == 0, "explicit DM_FOCUS_KEEP=0 overrides scripted input");
    CHECK(front_mac_keep_focus("1", NULL, NULL) == 1, "explicit DM_FOCUS_KEEP=1 keeps focus");
    CHECK(front_mac_pause_on_focus_loss(NULL, 0) == 0, "DM_PAUSE_ON_FOCUS_LOSS unset -> off");
    CHECK(front_mac_pause_on_focus_loss("0", 0) == 0, "DM_PAUSE_ON_FOCUS_LOSS=0 -> off");
    CHECK(front_mac_pause_on_focus_loss("1", 0) == 1, "DM_PAUSE_ON_FOCUS_LOSS=1 -> on");
    CHECK(front_mac_pause_on_focus_loss("1", 1) == 0, "DM_FOCUS_KEEP overrides DM_PAUSE_ON_FOCUS_LOSS");
    CHECK(front_mac_window_hold(0, 0, 0) == FRONT_MAC_WINDOW_RUNNING, "disabling focus pause resumes an unfocused window");
    CHECK(front_mac_window_hold(1, 0, 0) == FRONT_MAC_WINDOW_PAUSED, "enabling focus pause holds an unfocused window");
    CHECK(front_mac_window_hold(1, 1, 0) == FRONT_MAC_WINDOW_RUNNING, "a key window plays even with focus pause enabled");
    CHECK(front_mac_window_hold(0, 0, 1) == FRONT_MAC_WINDOW_MINIMIZED, "disabling focus pause still holds a minimized window");
    CHECK(front_mac_window_hold(1, 0, 1) == FRONT_MAC_WINDOW_PAUSED, "enabling focus pause also stops the minimized audio sink");

    // DM_SCREEN selection: all-ASCII digits = CGDirectDisplayID (NSScreenNumber), #<n> = 0-based index, else case-insensitive substring
    const front_mac_screen_info screens[] = {
        {1u, "Built-in Retina Display"},
        {3u, "DELL S2725QC"},
        {69734662u, "Studio Display #3"},
        {0u, NULL},
    };
    const int nscreens = (int)(sizeof screens / sizeof screens[0]);
    CHECK(front_mac_pick_screen(NULL, screens, nscreens) == -1, "DM_SCREEN unset -> none");
    CHECK(front_mac_pick_screen("", screens, nscreens) == -1, "DM_SCREEN empty -> none");
    CHECK(front_mac_pick_screen("1", screens, 0) == -1, "empty screen list -> none");
    CHECK(front_mac_pick_screen("1", NULL, nscreens) == -1, "NULL screen list -> none");

    CHECK(front_mac_pick_screen("1", screens, nscreens) == 0, "DM_SCREEN=1 -> display_id 1 (index 0)");
    CHECK(front_mac_pick_screen("3", screens, nscreens) == 1, "DM_SCREEN=3 -> display_id 3 (index 1)");
    CHECK(front_mac_pick_screen("69734662", screens, nscreens) == 2, "DM_SCREEN=69734662 -> large display_id (index 2)");
    CHECK(front_mac_pick_screen("0", screens, nscreens) == -1, "DM_SCREEN=0 (kCGNullDirectDisplay) -> none");
    CHECK(front_mac_pick_screen("2", screens, nscreens) == -1, "unmatched display ID does not fall through to S2725QC");
    CHECK(front_mac_pick_screen("27", screens, nscreens) == -1, "all-digit string does not fall through to substring match");
    CHECK(front_mac_pick_screen("4294967297", screens, nscreens) == -1, "uint32 overflow does not wrap to display_id 1");
    CHECK(front_mac_pick_screen("99999999999999999999999999", screens, nscreens) == -1, "huge digit string -> none");

    CHECK(front_mac_pick_screen("#0", screens, nscreens) == 0, "DM_SCREEN=#0 -> index 0");
    CHECK(front_mac_pick_screen("#1", screens, nscreens) == 1, "DM_SCREEN=#1 -> index 1");
    CHECK(front_mac_pick_screen("#3", screens, nscreens) == 3, "DM_SCREEN=#3 -> index 3 (even with NULL name)");
    CHECK(front_mac_pick_screen("#4", screens, nscreens) == -1, "DM_SCREEN=#4 out of range -> none");
    CHECK(front_mac_pick_screen("#3", screens, 3) == -1, "out-of-range #<n> does not fall through to 'Studio Display #3'");
    CHECK(front_mac_pick_screen("#4294967296", screens, nscreens) == -1, "overflowed #<n> -> none");

    CHECK(front_mac_pick_screen("dell", screens, nscreens) == 1, "DM_SCREEN=dell -> DELL S2725QC");
    CHECK(front_mac_pick_screen("BUILT-IN", screens, nscreens) == 0, "DM_SCREEN=BUILT-IN -> Built-in Retina Display");
    CHECK(front_mac_pick_screen("s2725qc", screens, nscreens) == 1, "DM_SCREEN=s2725qc -> DELL S2725QC");
    CHECK(front_mac_pick_screen("display", screens, nscreens) == 0, "first matching screen wins");
    CHECK(front_mac_pick_screen("Studio", screens, nscreens) == 2, "DM_SCREEN=Studio -> Studio Display #3");
    CHECK(front_mac_pick_screen("nonexistent", screens, nscreens) == -1, "unmatched name -> none");
    CHECK(front_mac_pick_screen("#", screens, nscreens) == 2, "bare '#' treated as name substring");
    CHECK(front_mac_pick_screen("#foo", screens, nscreens) == -1, "non-digit '#foo' treated as name substring");
    CHECK(front_mac_pick_screen("\xff\xfe", screens, nscreens) == -1, "invalid UTF-8 -> none without crash");
    CHECK(front_mac_pick_screen("\xd9\xa1", screens, nscreens) == -1, "non-ASCII Unicode digit is not treated as index 0");

    printf("front present policy: %d checks, %d failed\n", checks, fails);
    return fails != 0;
}
