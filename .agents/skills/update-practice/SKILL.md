---
name: update-practice
description: >-
  Update PracticeROM's sloperinaGZ practice tools pinned in
  dm/games/0400486024DEC000/practice.tsv: fetch and verify the release zip,
  audit subsdk9 (imports, NVN names, SVCs, system registers, segments) and both
  IPS32 patches (records, instructions, collisions with main's tables) against
  the previous release, fix any host or rewriter gaps at root cause, verify the
  packing stage on 1.0.0 and 1.1.1, run headless live tests with remote control
  and DM_LOADHASH checks, and update the game note. Use whenever the user asks
  to update, bump, test, or inspect a new sloperinaGZ or practice tools release
  (e.g. "update sloperinaGZ", "met à jour sloperinaGZ", "nouvelle version
  sloperina", "bump practice tools").
---

# Updating sloperinaGZ practice tools

`dm/games/0400486024DEC000/practice.tsv` pins the official release of
[sloperinaGZ](https://github.com/PracticeROM/sloperina) (`subsdk9` + per-build
IPS32 patches of `main` for 1.0.0 `33FA6C2C…` and 1.1.1 `E0F3CCFA…`) by URL and
SHA-256. Read first if you need context:
[AGENTS.md](../../../AGENTS.md),
the game note's [Practice tools](../../../dm/games/0400486024DEC000/README.md#practice-tools)
section, [dm/host/hle_practice.c](../../../dm/host/hle_practice.c), and
[06-dev-loop.md](../../../docs/agents/06-dev-loop.md).

Talk to the user in their language. Repository files, commits, docs and code
comments stay in English.

## 0. Preflight

1. Read `dm/games/0400486024DEC000/practice.tsv` to get the current `<old>`
   release.
2. Check `git status -s` and ensure no game is running:
   `pgrep -fl "MacOS/dmhost|MacOS/nativenavi"` must print nothing.
3. Locate `<work-dir>` (typically `~/Library/Developer/NativeNavi/Build`,
   confirmed by `sources` in
   `/Applications/The Legend of Zelda - Ocarina of Time.app.key`) and check the
   installed app's `Info.plist` (`CFBundleShortVersionString`, `DMCommit`,
   `DMChain`).
4. Use `.venv/default/bin/python3` (or `nix develop -c python3`) for Python 3.12+
   with `capstone`, `zstd`, and `zbic`. If Metal tests or host builds report
   `missing Metal Toolchain` despite Xcode having it installed, run once outside
   the sandbox: `xcrun -k -sdk macosx metal --version`.

## 1. Fetch release metadata, zip, and upstream diff

1. Query GitHub Releases for the target version `<new>` (or latest if omitted):
   ```sh
   curl -fsSL "https://api.github.com/repos/PracticeROM/sloperina/releases/tags/v<new>"
   ```
   Record the asset `sloperinaGZ-<new>.zip` `browser_download_url` and `digest`
   (`sha256:...`).
2. Download the zip into a scratch folder under `<work-dir>/tmp/sloperina-<new>/`
   (do not overwrite `<work-dir>/practice/` yet so the old zip stays available
   for diffing) and verify its SHA-256 with `shasum -a 256` against GitHub's
   asset digest.
3. Fetch the source compare JSON from the previous pinned release:
   ```sh
   curl -fsSL "https://api.github.com/repos/PracticeROM/sloperina/compare/v<old>...v<new>" \
     -o "<work-dir>/tmp/sloperina-<new>/compare.json"
   ```
4. **Never trust release-note boilerplate** claiming "this release changes only
   the module: the game patches are the same as …" — 0.0.18 said that while
   growing both IPS files from 347 B (13 records, patch v6) to 635 B (15
   records, patch v7). Always run the binary audit below.

## 2. Binary and source audit

Run the bundled audit script [scripts/audit_practice.py](./scripts/audit_practice.py):

```sh
.venv/default/bin/python3 .agents/skills/update-practice/scripts/audit_practice.py \
  --old-zip "<work-dir>/practice/sloperinaGZ-<old>.zip" \
  --new-zip "<work-dir>/tmp/sloperina-<new>/sloperinaGZ-<new>.zip" \
  --build-dir "<work-dir>" \
  --compare-json "<work-dir>/tmp/sloperina-<new>/compare.json" \
  --rewrite-out "<work-dir>/tmp/sloperina-<new>/rewrite-out"
```

Review every section of its report:

- **Zip layout**: confirm `sloperinaGZ-<new>/files/exefs/subsdk9`,
  `sloperinaGZ-<new>/files/exefs/<bid>.ips` (both 1.0.0 and 1.1.1), and
  `sloperinaGZ-<new>/LICENSE` exist.
- **`subsdk9` segments**: note text / rodata / data / bss growth.
- **Dynamic imports**: any newly added import must bind to an existing host
  takeover or `HLE_ADDON` entry (`dm/host/hle.h`, `dm/host/hle_*.c`).
- **NVN strings (`nvn[A-Z]...`)**: check any new name against `dm/gfx/nvn/`.
- **SVCs and system registers**: check whether new SVCs or `mrs`/`msr` live in a
  path reached on this host (e.g., `sd_ipc.c` kaiHEN fallback is unreached
  because `MountSdCard` succeeds via `HLE_ADDON`) and confirm `patch_nso.py`
  rewrites `subsdk9` cleanly with exit code 0.
- **IPS32 records (both 1.0.0 and 1.1.1)**:
  - Check patch version marker (`OOTGZ\0\0\0<ver>`), record count, and new/changed
    records.
  - Confirm zero collisions with `patched_v0/main.{changed,cuts,gates,obs}.tsv`
    and `patched_v131072/main.{changed,cuts,gates,obs}.tsv`.
  - Inspect disassembled new/changed code-cave stubs for `svc`, `mrs`/`msr`,
    exclusives, `sub sp, sp, xN`, and `x18`/`w18`.
  - Remember: `dm/host/rust/src/mods.rs` rewrites 64-bit load/store `x18`
    save/restore instructions (`stp`/`ldp` signed-offset with non-negative
    `[sp, #imm]` and distinct `ldp` regs, `str`/`ldr` unsigned-offset,
    `rn != 18`) into 28-byte `K18` trampolines; any other `x18` or forbidden
    instruction will refuse the IPS at load time.
- **`z64hd_builds.h` addresses**: confirm no new `main` address collides with
  cuts or gates on 1.0.0 or 1.1.1.
- **SDK-module lookups**: check if new features call `got_module_of` /
  `sdfs_sdk_module()` (which returns 0 here because imports bind to the host;
  save backups and lank/lonk mode intentionally stay off).

## 3. Fix host or rewriter gaps (if any)

If the audit or `DM_MODS_CHECK` exposes a host, Rust, or rewriter gap, fix the
root cause in its proper subsystem (`dm/host/`, `dm/host/rust/`, `dm/gfx/nvn/`,
or `dm/tools/patch_nso.py`) — never add a symptom-hiding workaround or hardcode
game addresses in host code.

- Add unit tests covering the fix (Rust unit + FFI tests in `dm/host/rust/`,
  C/ARM64 tests in `dm/host/tests/`, Python tests in `dm/tools/tests/`).
- Document any new host or tool mechanism in `docs/reference/<subsystem>.md`
  (Symptom, Cause, Fix, Found on), run `python3 dm/tools/docs_symptoms.py`, and
  add a one-line link under `## Found on this game` in the game note.

## 4. Pin in `practice.tsv` and verify the packing stage

1. Update `dm/games/0400486024DEC000/practice.tsv` with the new `release`,
   `url`, `sha256`, `module`, `patches`, and `license`.
2. Rebuild `dmhost` (`make -C dm/host dmhost`) and run `test_nsp_practice.py`:
   ```sh
   .venv/default/bin/python3 -m unittest dm/tools/tests/test_nsp_practice.py
   ```
3. Run `scripts/build_app.py`'s `practice_tools()` stage in a scratch directory
   under `<work-dir>/tmp/sloperina-<new>/` against **both**
   `<work-dir>/patched_v0` (1.0.0) and `<work-dir>/patched_v131072` (1.1.1) —
   for 1.1.1, if `extract/v131072/ExeFS/main` is absent, create a minimal 0x60-byte
   `NSO0` stub carrying build ID `e0f3ccfaf50065ae4ea01eb5aeb13b1a`.
   Verify both succeed with `red=None`, `VERDICT: applied`, and zero new `[RED]`
   lines beyond 1.0.0's four forced-takeover lines.

## 5. Live headless game test

1. **Choose the live test `dmhost`**:
   - Compare `DMSH_CHAIN` in `dm/gfx/nvn/dmsh_chain.h` with `DMChain` in the
     installed app's `Info.plist`.
   - If they match and you changed the host, build with the derived 1.0.0
     profile:
     `DM_GAMES_DIR="<work-dir>/profile" DM_GAMES_FIRST=1 make -C dm/host dmhost`
     (then rebuild `dm/host` with the repo profile afterward).
   - If `DMSH_CHAIN` differs from the installed app's `DMChain` (so `HEAD`'s
     host cannot load the app's shader library or prewarmed pipeline archives),
     create a detached `git worktree` at the app's `DMCommit`, apply only your
     `dm/host` diff (`git diff HEAD -- dm/host | git -C <wt> apply --3way`),
     build `dmhost` with `DM_GAMES_DIR="<work-dir>/profile" DM_GAMES_FIRST=1`,
     copy the binary to `<work-dir>/tmp/sloperina-<new>/dmhost-live`, and remove
     the worktree. This boots against the installed app's `romfs.img`,
     `b-<DMChain>.img`, and prewarmed `pso/` in ~7 s without a shader rebuild.
2. **Verify `DM_PRACTICE=0` invariance**:
   Run both the unmodified installed app's `dmhost` and your test `dmhost` with
   `DM_PRACTICE=0 DM_LOADHASH=1` on a copy of the player's save and a fresh
   `DM_SDCARD`. Confirm `DM_LOADHASH` for `main`, `subsdk0`, and `sdk` are
   byte-identical and no `sloperinaGZ/` folder is created.
3. **Run headless with `DM_PRACTICE=1`**:
   - Copy `~/Library/Application Support/NativeNavi/0400486024DEC000/save` into
     a scratch run folder (never touch the player's live save).
   - Put `remote_control=1` in `<scratch>/sdcard/sloperinaGZ/settings.ini`.
   - Launch with `DM_PRACTICE=1`, `DM_CTL=<scratch>/ctl.txt`,
     `DM_ROMFS` / `DM_MSL_DIR` / `DM_PSO_BUNDLE` / `DM_NVN_SHMAP` /
     `DM_PSO_MANIFEST` / `DM_PSO_PAIRS` / `DM_FONT_DIR` pointing into the
     installed `.app`, `DM_PSO_ARCHIVE=off`, `DM_MODS=<nonexistent>`, and
     `DM_WINDOW` unset.
   - Confirm `sloperinaGZ/log.txt` prints `running on game 1.0.0 (patch v<N>)`
     and `gpu drawing ready`.
   - Load File 1 (`A~0.2` via `DM_CTL`), then drive new release features via
     atomic renames to `sloperinaGZ/remote/cmd.txt` (reading `out.txt`), take at
     least one screenshot (`shot <path>` via `DM_CTL`) and inspect it visually,
     and end with `title`.
   - Check `dmhost.log` for zero unexpected `[RED]` lines or crashes.

## 6. Test suites, lints, docs, and cleanup

Run the full set of checks enforced by CI (`.github/workflows/tests.yml`,
`lint-c.yml`, `lint-python.yml`) and [06-dev-loop.md](../../../docs/agents/06-dev-loop.md)
before claiming the update is complete:

- **If Rust changed** (`dm/host/rust`):
  - `cargo test --manifest-path dm/host/rust/Cargo.toml --locked --offline`
  - `cargo clippy --manifest-path dm/host/rust/Cargo.toml --locked --offline --all-targets -- -D warnings`
  - `cargo clippy --manifest-path dm/host/rust/Cargo.toml --locked --offline --release --target aarch64-apple-darwin -- -D warnings`
  - `cargo fmt --manifest-path dm/host/rust/Cargo.toml --check`
- **If C/host changed** (`dm/host`):
  - `make -C dm/host dmhost`
  - `make -C dm/host/tests run`
  - `make -C dm/host/tests asan` (ASan + UBSan) and `make -C dm/host/tests tsan`
    (or at minimum the touched tests under ASan+UBSan and TSan, e.g. `t_mods`)
  - `python3 dm/tools/lint_c.py compdb && python3 dm/tools/lint_c.py tidy <modified C files>`
- **Always**:
  - `.venv/default/bin/python3 scripts/test.py python`
  - `.venv/lint/bin/python3 dm/tools/lint_python.py`
  - `.venv/default/bin/python3 -m unittest dm/tools/tests/test_docs.py`
  - If you changed `scripts/audit_practice.py`, also run
    `.venv/lint/bin/python3 -m ruff check .agents/skills/update-practice/scripts/audit_practice.py`.

Update `dm/games/0400486024DEC000/README.md` (`Practice tools`: `What it does`,
`What the IPS does`, `What the host needed`, move previous `Current` to a
compact `Release <old>` entry, write the new `Current` with date, SHA-256,
audit facts, tested features, and red-line count, update `Packing` and `Open`).

Remove only the scratch folders you created under
`<work-dir>/tmp/sloperina-<new>/` (never delete files you did not write).

Do **not** commit, push, or repack `/Applications/*.app` unless the user asks
(suggest using the `build-app` skill if they want to repack the installed app).
