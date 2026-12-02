// The speedrun timer (speedrun.c): from the press that starts a new file to the press of the final blow, as the profile's speedrun.tsv names them; real time
// and the time without the game's loading screens.
#pragma once
#include <stddef.h>
#include <stdint.h>

enum { DM_SR_IDLE, DM_SR_RUNNING, DM_SR_DONE };
// the timer's state, its real time so far and that time without the game's loading screens (0 when idle), and whether a loading screen stops the second now;
// any pointer may be NULL; any thread
int dm_speedrun_read(uint64_t *rta_ns, uint64_t *lrt_ns, int *loading);
// the profile names the loading screen (speedrun.tsv load): there is a time without loads
int dm_speedrun_loads(void);
// a movie's picture was decoded (hle_movie.c): a movie the game plays during a load counts as time
void dm_speedrun_picture(void);
// a host reset (hle_reset.c): ends any interrupted loading screen while keeping the run going
void dm_speedrun_host_reset(void);
// back to idle: the next new file starts it again
void dm_speedrun_reset(const char *why);
// shown in the window and its finished times recorded: DM_SPEEDRUN=1 at start, Game > Speedrun Timer after
int dm_speedrun_on(void);
void dm_speedrun_set_on(int on);
// Hide during gameplay: DM_SPEEDRUN_HIDE=1 at start, Game > Hide Timer During Gameplay after
int dm_speedrun_hide(void);
void dm_speedrun_set_hide(int on);
enum { DM_SR_SCENE_LOAD = 1, DM_SR_SCENE_CUTSCENE = 2 };
// what the game shows now: a loading screen, a cutscene (a main event of one of the profile's cutscene types, speedrun.tsv), both or neither; one thread at a time
int dm_speedrun_scene(void);
// whether the timer is on screen now (the front end's tick): always without Hide during gameplay; with it, while no run is on, and in a run while dm_speedrun_scene
// has something and a moment after, so that a cutscene leading into a load shows it once; one thread at a time
int dm_speedrun_visible(void);
// shown for a moment whatever the game shows: turning the timer or Hide during gameplay on, and a run's start
void dm_speedrun_peek(void);
// the profile has a timer (speedrun.tsv)
int dm_speedrun_have(void);
// H:MM:SS.mmm with ms, else M:SS.cc under an hour and H:MM:SS.cc from one
void dm_speedrun_format(uint64_t ns, int ms, char *out, size_t n);
