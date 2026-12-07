#pragma once
#include <stdlib.h>
#include <string.h>

// Workaround: an opaque CAMetalLayer in native fullscreen on a mirrored display flickers a purple band on M4 Pro and M5 Pro Macs, a defect of
// macOS's Direct-to-Display scanout; a non-opaque layer is composited by the window server instead (one frame more latency), so only there.
// DM_MAC_COMPOSITED=1 / 0 forces either: docs/reference/rendering.md#purple-band-flickers-in-native-fullscreen-on-mirrored-hdmi-displays
enum {
    FRONT_MAC_COMP_AUTO = 0,
    FRONT_MAC_COMP_OFF = -1,
    FRONT_MAC_COMP_ON = 1,
};

static inline int front_mac_composited_mode(const char *env) {
    if (!env || !*env || !strcmp(env, "auto")) return FRONT_MAC_COMP_AUTO;
    if (!strcmp(env, "0")) return FRONT_MAC_COMP_OFF;
    if (!strcmp(env, "1") || atoi(env) != 0) return FRONT_MAC_COMP_ON;
    return FRONT_MAC_COMP_AUTO;
}

static inline int front_mac_layer_opaque(int mode, int fullscreen, int mirrored) {
    if (mode == FRONT_MAC_COMP_ON) return 0;
    if (mode == FRONT_MAC_COMP_OFF) return 1;
    return !(fullscreen && mirrored);
}

static inline const char *front_mac_layer_opaque_why(int mode, int fullscreen, int mirrored) {
    if (mode == FRONT_MAC_COMP_ON) return "DM_MAC_COMPOSITED=1";
    if (mode == FRONT_MAC_COMP_OFF) return "DM_MAC_COMPOSITED=0";
    if (!fullscreen) return "window";
    return mirrored ? "fullscreen on a mirrored display" : "fullscreen on an unmirrored display";
}

// The screen's mode in fullscreen (front_mac.m screen_match_once, DM_SCREEN_MATCH): 0 keeps every mode; 1 switches a variable-refresh screen to a fixed-rate mode at a
// multiple of the game's rate; unset (any other value) the same, except that a variable-refresh screen the 120 Hz link paces keeps its mode where the fixed one would be
// under 120 Hz (120 Hz ProMotion → 60): docs/reference/frame-rate.md#the-60-hz-link-at-40-fps-in-fullscreen-on-a-promotion-screen
enum {
    FRONT_MAC_MATCH_OFF = 0,
    FRONT_MAC_MATCH_FIXED = 1,
    FRONT_MAC_MATCH_AUTO = 2,
};

static inline int front_mac_screen_match_mode(const char *env) {
    if (env && !strcmp(env, "0")) return FRONT_MAC_MATCH_OFF;
    if (env && !strcmp(env, "1")) return FRONT_MAC_MATCH_FIXED;
    return FRONT_MAC_MATCH_AUTO;
}

// vrr: the current mode is variable-refresh; want: the rate link_sync asks for (30, 60 or 120); pick_hz: the best fixed-rate candidate (0 = none);
// link: the 120 Hz link paces this screen's rate (mtl_link_vrr_120_hz)
static inline int front_mac_keep_vrr(int mode, int vrr, int want, int pick_hz, int link) {
    return mode == FRONT_MAC_MATCH_AUTO && vrr && want > 0 && want <= 60 && pick_hz < 120 && link;
}

// DM_WINDOW_TOP=1 (front_mac.m): a floating window on every Space, which AppKit allows only without FullScreenPrimary, so it also
// drops a startup DM_FULLSCREEN: docs/reference/frame-rate.md#a-floating-window-on-another-space-is-measured-as-covered
static inline int front_mac_window_top(const char *env) { return env && atoi(env) != 0; }
static inline int front_mac_want_fullscreen(const char *fs_env, int window_top) { return !window_top && fs_env && strcmp(fs_env, "0") != 0; }

// DM_FOCUS_KEEP: explicit 0/1 wins; otherwise scripted runs (DM_KEYS / DM_CTL) keep focus by default.
static inline int front_mac_keep_focus(const char *env, const char *keys, const char *ctl) {
    if (env && *env) return atoi(env) != 0;
    return (keys && *keys) || (ctl && *ctl);
}

static inline int front_mac_pause_on_focus_loss(const char *env, int focus_keep) {
    return !focus_keep && env && atoi(env) != 0;
}

// Minimizing alone keeps the silent audio sink running. The optional focus pause stops it too.
enum { FRONT_MAC_WINDOW_RUNNING, FRONT_MAC_WINDOW_MINIMIZED, FRONT_MAC_WINDOW_PAUSED };
static inline int front_mac_window_hold(int pause_unfocused, int key, int minimized) {
    if (pause_unfocused && (minimized || !key)) return FRONT_MAC_WINDOW_PAUSED;
    return minimized ? FRONT_MAC_WINDOW_MINIMIZED : FRONT_MAC_WINDOW_RUNNING;
}
