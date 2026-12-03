---
name: perf-hunt
description: Hunt a frame-rate or GPU / CPU time gain in Ocarina of Time on the Mac the way this repository measures one (File 1 of a frozen save, a frame-keyed route, a test host, runs taken in turn, cheap probes before a chain rebuild, numbers and refuted leads written to the game note). Use it whenever the user asks for more fps, 60 fps, a faster scene, lower GPU or frame time, "pourquoi ça rame", "gagner des ms", a profile of a place in the game, an A/B of a performance change, or asks whether a change made the game faster or slower, even when they only want a measurement.
---

# Hunting a performance gain

The aim is the game's own frame rate at its own output resolution
([AGENTS.md](../../../AGENTS.md)): a gain that lowers resolution, drops an
effect or changes the picture is not one. A hunt is a loop: measure where the
time goes, state one hypothesis, test it the cheapest way that can refute it,
build the real change only once the probe shows the gain, measure again in
turn with the old build, write the numbers down.

Read first: the game note's Frame rate section
(`dm/games/0400486024DEC000/README.md`: what was measured, what is open, what
was already refuted), then
[05-debugging.md](../../../docs/agents/05-debugging.md#gpu-time-on-the-device)
for `DM_NVN_GPUPROF`, `DM_AB` and `DM_GPU_CAPTURE`.

## 1. The scene: always File 1

Every comparison loads **File 1**: the first entry of the game's "Charger"
(Load) list, which the cursor starts on. Numbers taken on another file do not
compare with the note's.

- Freeze it: copy the player's save folder
  (`~/Library/Application Support/NativeNavi/0400486024DEC000/save`) into the
  hunt's run folder once (`save0`), and give every run its own copy of that
  copy (`scripts/run.sh` does). The player's live folder changes when they
  play, and an automatic save made later would take the first place.
- Say in the note which place File 1 loads into and on which date it was
  copied. If the user wants another scene measured, they save there on File 1.
- The route that loads it: `A` at the title, `A` on "Charger", `A` on the
  first entry, `A` on the confirmation. Key the presses by frame under the
  deterministic clock, with gaps wide enough for a slow start (the Hyrule Field
  route: `f1740:A~f6,f2040:A~f6,f2220:A~f6,f2640:A~f6`, in play from about
  frame 2700). Take one screenshot early in a hunt to check the run is where
  you think.

## 2. A run

`scripts/run.sh <run folder> <seconds> <host>` runs the installed app's data
headless with a test host, on a copy of `SAVE`, and writes `log.txt` and
`frames.tsv`. `scripts/fstats.py <run>… --win name:lo:hi` gives fps, frame
time, GPU span and counters over frame windows; `scripts/series.py` gives the
GPU span per 200-frame bucket (how a run evolves).

- **One game at a time.** Before a run or a heavy suite:
  `pgrep -fl "/Applications/.*/MacOS/dmhost|run.sh h_|/t_[a-z_0-9]+"` must
  print nothing (`run.sh` refuses otherwise). Two games swap on 16 GB, and a
  GPU test of another session shares the GPU. A Mac in use distorts runs too:
  the log's `GPU by process … other processes N ms/s` must say 0, and a batch
  taken while the user worked is taken again.
- **The route** is frame-keyed under `DM_DETCLOCK=16666667 DM_DETCLOCK_PACE=1
  DM_FPS_HOLD=off`, so the same frame numbers are the same game moments in
  every run. Compare windows of frames, never whole runs: a standing window
  for the number, a walking one for pipeline compiles and streaming.
- **The number** is the GPU span p50 of the standing window (first encoder's
  start to last end), with fps and frame p95 beside it. Summed encoder times
  overlap and are not the frame's time.
- **The host** for the installed 1.0.0 app is built with the derived profile:
  `DM_GAMES_DIR=<build>/profile DM_GAMES_FIRST=1 make -C dm/host dmhost`, copy
  it into the run folder's `hosts/` under its chain's name, then rebuild with
  the repository's profile (`dm/host/gen` is shared). A host built with the
  repository's profile carries 1.1.1's key lists and silently measures another
  path (MetalFX "not taking" a kernel was that).
- **A library of another chain** needs its own pipeline archive
  (`pso_offline.py --msl <cache>/b-<chain>`, the folder, not the cache root;
  about 20 min) and a profile copy whose `c1_full.tsv` / `cb_extent.tsv` carry
  that chain's stamp: a full shader build rewrites the profile's tables, so
  keep a copy for the old chain's host before building the new one.
- In zsh `env A=1 $VAR cmd` does not split `$VAR`; pass variables one by one or
  through a script. Do not wait with `sleep` or a `pgrep` loop (it matches the
  waiting shells): run in the background and be notified.

## 3. Where the time goes

1. `fstats.py` on two base runs: is the frame GPU-bound (span above 16.7 ms)
   or CPU-bound (`sub cpu`, frame time above span)?
2. `DM_NVN_GPUPROF=every:60` and `python3 dm/tools/gpuprof.py <log>
   --timeline <frame>`: the encoders, their vertex and fragment stage times,
   and the gaps. Stage times overlap between passes and rank work without
   adding up. Task and mesh stages run before their pass's start stamp: they
   show as a gap after the previous encoder.
3. Sort the cost by what moves it before choosing a lead: a run at
   `DM_RENDER_SCALE=0.70` and one at `0.50` tell what follows the pixel count
   (in Hyrule Field only about 5.5 ms of 24 did). What no scale moves is
   vertex, mesh, compute or encoder boundaries.
4. Name the shaders of the costly pass (pass dump, `DM_NVN_HILITE`), and read
   their build notes and their MSL before guessing.

## 4. Test a hypothesis cheaply

A chain change retranslates 42,850 shaders, then an archive: about an hour per
attempt. Refute first, in minutes:

- **A probe library**: edit one shader's `_b.metal`, compile it with
  `dmsh_chain.MAC_METAL[4:]` plus `-fbracket-depth=1024`, `metallib`, and put
  it over the key's file in an expanded copy of `b-<chain>/` given as
  `DM_MSL_DIR`. An unchanged source reproduces the library's bytes: check that
  first. Probe the ceiling before the fix (the stage with an empty body, the
  work compiled out): if the ceiling is 0.2 ms the change is not worth a chain
  version.
- **A diagnostic host** (counters, a switch that turns the suspected path
  off). Restore the file afterwards and check no diagnostic text is left.
- `DM_AB=<frames>` for a host switch: both sides in one process and scene.

Several probes "obviously right" gained nothing here (threadgroup memory for
the mesh scratch, zeroing less, writing only referenced vertices, lookup hint
collisions). Write each refuted probe in the note with its number so nobody
runs it again. Group every chain edit of a hunt into one rebuild
([AGENTS.md](../../../AGENTS.md), the chain procedure); any byte of a chain
file changes the chain, comments too.

## 5. A/B that holds

- Take the two builds **in turn** (old, new, old, new …), at least three
  pairs for a gain under 1 ms, and report ranges and the per-pair difference,
  not one run each. Run-to-run noise standing in the field is about 0.3 ms.
- **The slow state**: about one headless run in six or seven is 13–18 % slower
  in GPU time for its whole visit, with the same draws, passes and counters,
  on every chain; the cause is open (game note). Never conclude from a single
  run. Drop such a run from an A/B, say that you did, and count it. To see
  the GPU's clock beside a run, start `scripts/gpufreq.m` (IOReport, no root;
  build line in its header) with it: normal runs sit at the top state in the
  field, so a slow run's samples say whether that state is a clock state.
- Measure the settings players use as well as the defaults (the note's
  "player's settings": render scale 0.70, MetalFX, `DM_NVN_BARRIER=game`). A
  gain can vanish there: MetalFX replaces the NDSR network, so a faster
  network gains nothing for those players.
- With a new chain, the walking window still compiles some pipelines (the
  app's prewarm archives belong to the packed chain): compare p50s or standing
  windows, and read `new pipelines`.
- The picture: screenshots of the field do not compare pixel for pixel between
  two runs of one build (wind, fog, Navi). Check by eye, plus a static proof
  (the shader's outputs bit-identical in a harness, or identical MSL).
  `DM_NVN_CAPTURE` refuses the game in play.

## 6. Disk and cleanup

- Check `df` before a batch. A run that compiles pipelines leaves a
  `pso_archive/` of up to 150 MB in its folder, beside the host and save
  copies; sixty runs filled the disk, and a host on a full disk hangs in its
  crash handler instead of ending. Delete those archives after each batch, by literal paths, and only what you wrote.
- A full library is 9.4 GB a chain, an offline archive 4–5 GB. Packing the app
  needs about 19 GB free (the build rewrites a cloned library image, and the
  pack copies it). Ask before deleting anything in the build folder that is
  not yours (`obsolete/` included).
- `test_tree_tar.py` fails under 20 GiB free: free space, do not report a
  regression.

## 7. Before saying it is faster

- The suites of [06-dev-loop.md](../../../docs/agents/06-dev-loop.md), in
  `nix develop`; the lints; a run of the game with its red lines counted
  against the known ones.
- The numbers go in the game note's Frame rate entry, each variant with before
  and after, the count of runs and the date; the mechanism as a reference
  entry, then `python3 dm/tools/docs_symptoms.py`; open and refuted leads in
  the note's Open list.
- The report to the user: before / after for each variant, what was verified
  and what was not (name runs dropped and paths not exercised), the state of
  the repository (committed or not, app rebuilt or not), and the next lead
  with its measured ceiling. If the target is not reached, say so with the
  distance left.
