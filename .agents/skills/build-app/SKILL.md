---
name: build-app
description: >-
  Build or rebuild The Legend of Zelda: Ocarina of Time as a Mac app (.app) or
  development build with scripts/build_app.py, reusing existing caches and work
  directories and handling Nix, Xcode/Metal, version selection (1.0.0 v0 vs
  1.1.1 v131072), and git refs cleanly. Use whenever the user asks to build,
  rebuild, repack, install, or update the app (e.g. "build the app", "rebuild
  the app in Applications", "pack mac-app", "build l'app", "rebuild l'app 1.0
  dans Applications avec main", "repack l'app", "mettre à jour l'app").
---

# Building or rebuilding the Mac app

`scripts/build_app.py` packs Ocarina of Time from its NUP container into a
self-contained Mac app (`--platform mac-app`, default) or a development build
(`--platform mac`). Read first if you need details on a stage:
[AGENTS.md](../../../AGENTS.md),
[the packing script](../../../docs/development.md#the-packing-script-in-detail),
[A Mac app](../../../docs/development.md#a-mac-app),
[A Mac-only build for development](../../../docs/development.md#a-mac-only-build-for-development),
[The Nix shells](../../../docs/development.md#the-nix-shells), and
[game.tsv](../../../dm/games/0400486024DEC000/game.tsv).

Talk to the user in their language. Repository files, commits and code comments
stay in English.

## 1. Fast discovery (before asking the user anything)

Most rebuild requests omit paths that are already on disk. Check these first so
the build reuses existing unpacked game data, rewritten modules, shader caches
and pipeline archives:

1. **Inspect an existing installed app** (default:
   `/Applications/The Legend of Zelda - Ocarina of Time.app`, or the path the
   user named):
   - `plutil -p "<app>/Contents/Info.plist"` gives the installed version
     (`CFBundleShortVersionString`), `DMLanguage`, `DMCommit`, `DMChain`,
     `CFBundleIdentifier` and whether a custom icon (`CFBundleIconFile`) was
     bundled.
   - Read `<app>.key` (JSON sidecar written by `pack_app.py`): its `sources`
     keys reveal the exact `--work-dir` used before (commonly
     `~/Library/Developer/NativeNavi/Build` when built from the launcher, or
     `<NUP folder>/0400486024DEC000_build`).
   - Check `<work-dir>/logs/mac_app.log` to confirm prior signing mode (ad-hoc
     vs Developer ID) and output path.
2. **Locate the `.nup` file** if the user did not give a path:
   - Run `mdfind 'kMDItemFSName == "*.nup"'` and match title ID
     `0400486024dec000` (case-insensitive) or "Ocarina of Time" and the
     requested version.
   - Version mapping from
     [game.tsv](../../../dm/games/0400486024DEC000/game.tsv):
     - `1.1.1` → `v131072` (registered profile; default when present in the NUP).
     - `1.0` / `1.0.0` → `v0` (base game; pass `--package v0`, which
       automatically builds from a derived profile in
       `<work-dir>/profile/0400486024DEC000`).
   - Always pass the specific `.nup` file path — never a folder containing
     multiple `.nup` files (`build_app.py` refuses an ambiguous folder).
   - If no matching `.nup` is found or the requested version is ambiguous, ask
     the user instead of guessing.
3. **Choose `--work-dir` and `--out`**:
   - Prefer the work directory found in `<app>.key` (reuses the ~25 GB unpacked
     `RomFS.img`, shader cache and pipeline archives). Otherwise use
     `~/Library/Developer/NativeNavi/Build` if it already has `extract/`, else
     omit `--work-dir` so `build_app.py` defaults to
     `<NUP folder>/0400486024DEC000_build`.
   - When the user asks to install/rebuild in Applications, pass
     `--out /Applications`. For a development build (no `.app`), pass
     `--platform mac` and omit `--out`.
4. **Respect git state**:
   - If the user names the branch currently checked out (e.g. `main` while
     already on `main`), build directly from the checkout. **Never** stash,
     commit, reset or discard uncommitted changes unless explicitly asked
     (`DMCommit` will record `<sha>+dirty`).
   - If the user asks for a *different* branch or commit — or explicitly asks
     for a clean ref while the working tree is dirty — create a temporary
     `git worktree` (e.g. under `<work-dir>/tmp/wt-<ref>`), build from it, and
     remove the worktree afterward.
5. **Check no game is running** before overwriting an installed `.app`:
   - `pgrep -fl "MacOS/dmhost|MacOS/nativenavi"` should print nothing. If a
     game instance is running, warn the user before replacing the app.

## 2. Environment & prerequisites

- `scripts/build_app.py` requires **Python 3.12+** with
  `.github/requirements/tools.txt` (Apple's `/usr/bin/python3` is 3.9 and
  fails), Rust (`cargo`), `zstd`, and the locked Xcode + Metal toolchain
  (`dm/gfx/tools/dmsh_chain.lock`).
- Run through the repository's default Nix shell:
  `nix develop -c python3 scripts/build_app.py ...`. If `nix` is not on `PATH`,
  invoke `/nix/var/nix/profiles/default/bin/nix develop -c ...`. If direnv
  already activated `.venv/default/bin/python3` with `cargo` and `zstd` on
  `PATH`, verify `python3 --version` >= 3.12 and run directly.
- **Stale `xcrun_db` pitfall**: if `xcrun -sdk macosx metal --version` fails
  with `cannot execute tool 'metal' due to missing Metal Toolchain` while
  `xcodebuild -showComponent MetalToolchain` reports `Status: installed`, a
  stale `$TMPDIR/xcrun_db` entry (often cached by an earlier sandboxed probe)
  is pointing to Xcode's fallback stub. Run once outside the sandbox:
  ```sh
  xcrun -k -sdk macosx metal --version
  ```
  and confirm the reported version matches `dm/gfx/tools/dmsh_chain.lock`.
- **Disk space on chain changes**: compare `DMSH_CHAIN` in
  `dm/gfx/nvn/dmsh_chain.h` with `DMChain` in the existing app's `Info.plist`.
  If they differ, check `df -h` (~20+ GB free needed for a new shader library
  and compile cache) and warn the user before starting, because all ~42,850
  shaders and the offline pipeline archive will rebuild.

## 3. Run the build

Standard Mac app rebuild command:

```sh
nix develop -c python3 scripts/build_app.py "<path/to/game.nup>" \
  --platform mac-app --package <v0|v131072> \
  --work-dir "<work-dir>" --out /Applications
```

Common options to add only when requested by the user (or to match an existing
app's `Info.plist` / `mac_app.log`):

| Option | When to use |
|---|---|
| `--package v0` / `--package v131072` | Select 1.0.0 (`v0`) or 1.1.1 (`v131072`) |
| `--platform mac` | Development build instead of a `.app` (prints the `dmhost` run command) |
| `--out <path>` | Output `.app` path or destination folder (e.g. `/Applications`) |
| `--language <code>` | Game language (`fr`, `ja`, `en-US`, …; default `en-US`) |
| `--icon <image>` | Custom app icon (JPEG or PNG) |
| `--mac-sign "<identity>"` | Codesign identity (default: ad-hoc `-`) |
| `--no-motion` / `--no-practice` | Disable gyro or omit practice tools |
| `--no-prebake` | Skip offline prewarm pipelines (saves ~5–10 min; first launch compiles them instead — only when the user asks for a faster build) |
| `--seen-shaders` | Build only playtested shaders (incomplete areas — only when explicitly asked) |
| `--gpu none` | Omit offline pipeline archive (only when explicitly asked) |
| `--allow-other-metal` | Allow a Metal compiler other than `dmsh_chain.lock`'s (only when explicitly asked) |

Expected duration:

- **Same `DMSH_CHAIN`, unchanged `dmhost`**: seconds (nearly every stage is
  reused).
- **Same `DMSH_CHAIN`, updated `dmhost` or profile**: ~10–20 s host build +
  ~5–10 min prewarm pipelines (unless `--no-prebake`) + ~15–60 s repack and
  sign.
- **Changed `DMSH_CHAIN`**: full shader retranslation + offline pipeline
  archive + prewarm (much longer; inform the user first).

Run `build_app.py` in the background with a generous notification timeout and
wait for completion — do not poll in a loop. Never delete files in `<work-dir>`
(`build_app.py` manages `<work-dir>/obsolete/` itself).

## 4. Verify & report

1. Confirm `build_app.py` exited with code `0` and printed no `[RED]` lines.
2. Check `<app>/Contents/Info.plist`:
   ```sh
   plutil -p "<app>/Contents/Info.plist"
   ```
   Verify `CFBundleShortVersionString`, `CFBundleVersion`, `DMCommit`,
   `DMChain` and `DMLanguage`.
3. Check fresh timestamps on `Contents/MacOS/dmhost`,
   `Contents/MacOS/nativenavi` and `Contents/Resources/dm/launcher.json`, and
   read `<work-dir>/logs/mac_app.log` to confirm clean signing. Do **not** run
   `codesign --verify --deep` (it hashes the ~25 GB `romfs.img`).
4. Report concisely to the user (in their language): output path, game version,
   `DMCommit` (noting `+dirty` if built from uncommitted changes), `DMChain`,
   and which stages were reused vs rebuilt. Do not commit anything unless asked.
