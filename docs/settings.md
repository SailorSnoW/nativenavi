# Settings

The Mac app shows the game's settings in a [window](#the-mac-settings-window) before the game starts. A setting that only matters while another is on appears under it and disappears when that one is turned off. Click **Play** to start; the app remembers your choices for the next start. The settings are grouped under **Graphics**, **Controls**, **Speedrun**, **General** and **Performance**, the tabs of the window.

- [Tested defaults](#tested-defaults)
- [Graphics](#graphics): [Display mode](#display-mode), [Console mode](#console-mode), [Frame rate](#frame-rate), [Frame generation](#frame-generation), [Render scale](#render-scale), [Dynamic resolution](#dynamic-resolution), [Screen upscaling](#screen-upscaling), [3D upscaler](#3d-upscaler), [3D upscaler sharpness](#3d-upscaler-sharpness), [HDR](#hdr)
- [Controls](#controls): [Switch 2 controllers](#switch-2-controllers), [Press a button to join](#press-a-button-to-join), [Buttons by letter](#buttons-by-letter), [Stick dead zone](#stick-dead-zone), [Game rumble](#game-rumble), [Rumble strength](#rumble-strength), [Rumble cutoff](#rumble-cutoff), [Microphone](#microphone), [Microphone gain](#microphone-gain)
- [Speedrun](#speedrun): [Speedrun timer](#speedrun-timer), [Hide during gameplay](#hide-during-gameplay), [Practice tools](#practice-tools), [Practice save](#practice-save)
- [General](#general): [Game language](#game-language), [Discord status](#discord-status), [Pause when the game window loses focus](#pause-when-the-game-window-loses-focus), [Reset to tested defaults](#reset-to-tested-defaults)
- [Performance](#performance): [Frame buffering](#frame-buffering), [Metal 4 pipelines](#metal-4-pipelines), [Pipeline prebuild](#pipeline-prebuild), [Encode thread](#encode-thread), [Hold frames when late](#hold-frames-when-late), [Performance HUD](#performance-hud)
- [The Mac settings window](#the-mac-settings-window)
- [Settings in a file](#settings-in-a-file)

## Tested defaults

The game comes with the settings it was tested with: its profile in this repository says, for example, that Ocarina of Time runs at 60 fps with a 3D upscaler sharpness of 70 %. Those are the defaults the settings window shows the first time.

When you change a setting and click **Play**, the app keeps your choice, also when a later build of the app ships other defaults. A setting you leave at its default is not stored: it follows the defaults of the build you have, so a newer build's tested settings reach you without doing anything. **Reset to tested defaults**, in the General tab, sets every setting back to its default, and **Play** then forgets your choices, so the game's defaults apply again. For testing, a line in the app's `env.txt` overrides any setting ([Settings in a file](#settings-in-a-file)).

The app carries the list as `Contents/Resources/dm/launcher.json`, for a front end that starts the app with the chosen values ([Front ends](frontends.md)).

## Graphics

### Display mode

**Window** (the default) or **Fullscreen**: how the game's window opens. ⌃⌘F or the green button changes it while you play. In an `env.txt`: `DM_FULLSCREEN=1` or `0`.

### Console mode

**Docked** (the default) renders at the console's TV resolution, **Handheld** at its lower handheld resolution, which is lighter on the GPU and can give a higher frame rate.

### Frame rate

**30 fps** or **60 fps** (the default). 60 is smoother; 30 uses less power. The game runs at real speed either way.

### Frame generation

Offered with **30 fps**. The game draws 30 frames a second and the screen shows 60: between each two of the game's frames, the host synthesizes the halfway picture and shows it on the first 60 Hz tick, followed by the game's own picture on the next tick. Motion looks like 60 fps for roughly the CPU/GPU work and heat of 30.

- **Cost:** a few milliseconds of GPU time per generated frame, and half a frame (about 16.7 ms) more display delay than real 60 fps. Fast motion or parallax can smear or show edge artifacts.
- **When frames drop**, generation pauses and shows the game's own frames until three consecutive presents arrive on time, avoiding flicker between generated and held pictures.
- **When to use it:** when 60 fps drops frames or makes the Mac hot, and 30 looks too choppy.

### Render scale

**1.0**, the default, renders the 3D picture at the game's own size. Below it, from **0.5**, the 3D views are drawn at that fraction of their size and upscaled as the game does, to the same output resolution: a lighter GPU load for a slower Mac, and a softer picture. While it is below 1.0 the game's dynamic resolution stays at its top level. The game's note has the measurements ([Render scale](../dm/games/0400486024DEC000/README.md#render-scale)).

### Dynamic resolution

Off, the default, keeps the 3D picture at full size. On lets the game lower its resolution when frames run heavy and raise it again when they fit: steadier frame rate, at times a softer picture. The game's note has the measurements ([Dynamic resolution](../dm/games/0400486024DEC000/README.md#dynamic-resolution)).

### Screen upscaling

A game that renders below the screen's resolution is scaled up to the screen. **Standard**, the default, scales smoothly; **MetalFX** uses Apple's MetalFX upscaler, which sharpens edges and text as it scales.

```mermaid
flowchart LR
    G["Game's finished picture"] --> S{Screen upscaling}
    S -->|Standard| B["Smooth scaling"]
    S -->|MetalFX| M["MetalFX: sharper edges and text"]
    B --> D["Window or screen"]
    M --> D
```

- **When to change it:** turn it on if the picture looks soft and the Mac has GPU time to spare. It helps in a large window or on a 4K screen.
- **Cost:** more GPU time each frame. Nothing changes while the game's picture is as large as its place on the screen. Unsupported sizes use Standard scaling.
- **Where:** Graphics in the [settings window](#the-mac-settings-window), or `DM_PRESENT_UPSCALE=metalfx` in the app's `env.txt`.

### 3D upscaler

The game upscales its own 3D picture with a network of its own before the app sees it (agl's NDSR networks). **Game's own**, the default, keeps the game's upscaler. **MetalFX** replaces it with Apple's MetalFX spatial scaler: the same input and output sizes, at less GPU time, but Apple's scaler's picture rather than the game's.

```mermaid
flowchart LR
    R["Game's render<br/>e.g. 1440x810"] --> U{3D upscaler}
    U -->|Game's own| N["The game's network"]
    U -->|MetalFX| M["MetalFX spatial scaler"]
    N --> O["Game's output, e.g. 1920x1080<br/>then the game draws its HUD"]
    M --> O
```

- **When to change it:** when the game falls short of its frame rate in busy scenes because of GPU time. The game's note has the measurements ([Frame rate](../dm/games/0400486024DEC000/README.md#frame-rate)). Compare the look side by side before keeping it.
- **Cost:** none in GPU time; the picture is Apple's scaler's rather than the game's.
- **Not the same as [Screen upscaling](#screen-upscaling):** that one scales the finished picture, HUD included, to the screen; this one replaces the game's own step inside the frame. Both can be on.

### 3D upscaler sharpness

Shown under [3D upscaler](#3d-upscaler) while it is on **MetalFX**. MetalFX's spatial scaler gives a crisper picture than the network the game upscales with, and has no strength setting of its own, so the app blends its picture with a plain smooth one of the same input: 100 % is MetalFX's picture alone, lower values are softer. The starting value is the one tested against the game's own upscaler, 70 %.

- **When to change it:** by taste. Lower it when edges and fine textures look harsher than with the game's own upscaler, raise it when the picture looks soft.
- **Cost:** none measurable; it changes one draw the swap already makes.

### HDR

For a screen that shows HDR (Apple calls it EDR: a MacBook Pro's XDR screen, an HDR monitor). **Off**, the default, is the usual picture.

- **Game's HDR:** the game is told the screen has HDR and draws its own HDR picture, as a Switch 2 does on an HDR TV: highlights brighter than white, while menus and text stay at the screen's usual white. The game sets how far highlights go from how far above its usual white the screen can go now, which follows the screen's brightness setting: at a low brightness setting there is more room above white than at full brightness.
- **On a screen without HDR** nothing changes: the picture is the same as with Off. Moving the window to such a screen goes back to SDR within about a second, and back to Game's HDR on an HDR screen.
- **While you play:** Window › HDR switches between Off and Game's HDR at once; the current one is ticked. Game's HDR is greyed out while the window is on a screen without HDR (your choice stays and comes back on an HDR screen). The choice is kept for the next start, as the settings window keeps it.
- **Cost:** a bright picture uses more of the screen's power, which matters on a battery; the GPU time is a fraction of a millisecond.
- **Where:** Graphics in the [settings window](#the-mac-settings-window), or `DM_HDR=2` in the app's `env.txt` ([the game's note](../dm/games/0400486024DEC000/README.md#hdr)).

## Controls

### Switch 2 controllers

**Off** by default. On, the game takes Joy-Con 2 and Pro Controller 2 over Bluetooth: hold the small Sync button on one during the game, until its player lights sweep, to pair it with this Mac; after that a press of any of its buttons connects it ([Switch 2 controllers](playing.md#switch-2-controllers)). macOS asks for Bluetooth access the first time, and again after the app is packed again. In an `env.txt`: `DM_SW2=1`.

### Press a button to join

Off by default: each controller is a player as soon as it connects, in the order the system lists them. On: a controller becomes a player only when you press one of its buttons, as the lowest player free, so the players choose their order and how many play. That press also reaches the game. When a game asks for more players than have joined, a prompt over the game waits for the others to press a button; B closes it.

### Buttons by letter

Off by default: the face buttons work by position, as on a Switch controller, where A is the right-hand button, B the bottom one, X the top one and Y the left one, so on an Xbox controller the right-hand B presses the game's A. On: a controller lettered as an Xbox controller is (A bottom, B right, X left, Y top) presses the game's button of the letter it shows, so the game's prompts match the letters: an Xbox or PlayStation controller (cross as A, circle as B, square as X, triangle as Y), a controller read as raw HID or wired USB Xbox One / Xbox 360 on the Mac, and Steam's virtual controller. Nintendo's controllers already have the Switch's letters in the Switch's places and do not change. Do not also swap A and B or X and Y in the Mac's Game Controllers settings: the two swaps undo each other.

### Stick dead zone

A round zone around each stick's centre, from 0 to 50 % of its travel, **0 % by default**. Inside the zone the stick reads as centred, so a stick's rest drift sends nothing; past it the input grows from zero, with no jump at the edge. At 0 % each controller keeps its own dead zone (raw HID pads 12 %, Pro Controllers and Joy-Cons read from their own reports 7 % per axis, Switch 2 controllers their calibration's; controllers read through macOS's GameController, like a DualSense, had none).

Under the setting the window draws both sticks of the first connected controller: dot = raw stick, ring = the zone, green = the input the game receives. Move a stick in and out of the ring to see when input starts and stops.

### Game rumble

The game's vibration on a connected controller. On by default.

### Rumble strength

How strong the game's vibration is, from 0 to 1600 %, in steps of 50 %. Shown while Game rumble is on. The game sends very quiet vibration, written for the Switch 2's controllers: on a Switch Pro Controller it feels right at about 1200 %.

### Rumble cutoff

Shown under Game rumble while it is on. A controller's vibration weaker than this stays off, and the rest is spread over the full range. Off (0 %) by default. A controller with rotating motors can rumble all the time in a game that sends a quiet texture: Mario Kart 8 Deluxe needed about 45 % to rumble only on crashes and drifts.

### Microphone

Shown when the game's code can take microphone input. Off by default. Turn it on and click Play to grant macOS access. The first enabled launch can ask even if the settings window is hidden. Choose an input device while the switch is on.

### Microphone gain

Shown under Microphone while it is on: from 100 to 800 %, 100 % by default. Raise it only for a quiet microphone: the game's Humming mode ends a phrase on silence, which room noise boosted 400 % never reached.

## Speedrun

**Speedrun timer** is shown when the game's build carries its start and end sites. **Practice tools** is shown in an app that carries them: the packing script puts them in unless it is given `--no-practice`. **Practice save** is always shown.

### Speedrun timer

**Off** by default. On, two times show in the top-left corner of the game's window: **RTA**, real time, and **LRT**, the same time without the game's loads (each map change, from its start until the loading icon fades out, less any movie the game plays meanwhile, such as a new file's prologue), dimmed while one stops it. They start at the press that begins a new file, **Start** in the window that asks to overwrite the autosaves, or **New Game** on a console with no save, and stop at the press of Y that deals Ganon the final blow. Each time is the press's, not the frame the game acts on. They keep running through **Reset Game** (⌘R), returns to the title and save reloads, as save warps need; a new file starts them again from 0. They are grey until a run starts, white while it runs and gold once it stops. Game > **Speedrun Timer** (⇧⌘T) shows or hides them while you play and remembers the choice, and Game > **Reset Speedrun Timer** clears them. Each finished run is added to `speedrun.tsv` in the game's data folder, beside the save folder: the date, both times and the number of loading screens. The app's settings show the row only when the game's profile and build carry the timer's start and end sites. In an `env.txt`: `DM_SPEEDRUN=1` or `0` ([the game's note](../dm/games/0400486024DEC000/README.md#speedrun-timer)).

### Hide during gameplay

**Off** by default; shown while Speedrun timer is on. On, a run keeps the times out of your way: they show only while the game shows a loading screen or plays a cutscene, and for a moment after, so that a cutscene leading into a load shows them once. A cutscene is one of the game's own: a scene played with its camera or a movie, with any dialogue between its shots; a talk with a character is play. The times fade in from just above as their blur clears and drift up as they fade out; with **Reduce motion** on in the Mac's Accessibility settings they only fade. Before a new file and once the final blow stops them they stay on screen, and they show for 3 seconds when a run starts and when you turn the timer or this option on. Game > **Hide Timer During Gameplay** changes it while you play and remembers the choice. In an `env.txt`: `DM_SPEEDRUN_HIDE=1` or `0` ([the game's note](../dm/games/0400486024DEC000/README.md#speedrun-timer)).

### Practice tools

**Off** by default. On, the game starts with sloperinaGZ, PracticeROM's practice menu for speedrunners ([the game's note](../dm/games/0400486024DEC000/README.md#practice-tools)): in the game, hold **R** and push the **right stick down** to open or close it. While it is open, the game does not see your controller. It keeps its own settings and log in `~/Library/Application Support/NativeNavi/<title ID>/sdcard/sloperinaGZ/`. Off, none of it is loaded: the game runs as in an app without the practice tools. In an `env.txt`: `DM_PRACTICE=1`.

### Practice save

**Off** by default: the game plays your own save. Choose a save from an imported save pack to practise one part of a run: the game then starts on a copy of that save instead of yours, and you load it from the title screen (**Continue**, then the one save the **Load** screen lists). The copy is made again at every start and at **Reset Game** (⌘R), so each reset brings the save back as the pack has it, whatever the game saved meanwhile. Your own save is not changed, and the game's options come from it. Turn it back to **Off** to play your own save again.

**Import Save Pack…** takes a pack as runners share them: a folder of saves, each a save manager's backup of a whole save (`option.sav`, `account.sav` and the `slot_` folders), or that folder's zip. Name it (such as Any%); the menu then lists its saves under that name, by their folder names without the backup's date. Importing a pack under a name already there replaces it, and the old one goes to the Trash. Of each backup's six slots the game gets the one manual save, the save its runner made at the start of that part, as the save's own record says ([the game's note](../dm/games/0400486024DEC000/README.md#practice-saves)). **Show in Finder** opens the packs' folder, `~/Library/Application Support/NativeNavi/<title ID>/practice/packs/`. In an `env.txt`: `DM_PRACTICE_SAVE=<a save's folder>`.

## General

### Game language

The game's own languages. The app was packed with one of them; pick another here without repacking. A NUP may come without the game's list of languages: every language is offered then, with a note, and a game that lacks the one you pick may show another.

### Discord status

**On** by default. While the Discord app runs on the Mac, your Discord profile shows the game as what you are playing (under the game's name, with its picture): where Link is, in the game's language (Kokiri Forest, Lake Hylia), then his age, hearts and rupees and "Paused" on the pause screen, and the file's play time counting on. At the title screen it says so, with the time since the game started. The app's settings show the row only when the game's profile names the Discord application the activity appears under. Off, the game does not talk to Discord. Discord's own **Activity Privacy** settings decide who sees it. In an `env.txt`: `DM_DISCORD=0` or `1` ([the game's note](../dm/games/0400486024DEC000/README.md#discord-presence)).

### Pause when the game window loses focus

On the Mac, this option pauses the game, graphics, and audio while another window has focus or the game is minimized. The game resumes when its window is active again. Off by default. In `env.txt`, set `DM_PAUSE_ON_FOCUS_LOSS=1`. `DM_FOCUS_KEEP=1` (including scripted runs via `DM_KEYS` or `DM_CTL`, unless overridden with `DM_FOCUS_KEEP=0`) takes precedence.

During play, **Window › Pause When Unfocused** toggles this setting for the current session.

### Reset to tested defaults

Under **This window**: sets every setting back to the game's tested default; **Play** then forgets your choices, so those defaults apply, and those of later builds too ([Tested defaults](#tested-defaults)). Settings fixed by an `env.txt` or by the program that started the app stay as they are.

## Performance

These settings change how the app hands frames to the screen and how it prepares the GPU's work. The game's tested defaults are a good start; change them when the game stutters or you want less latency.

### Frame buffering

Each finished frame is copied into a buffer of two images that the screen shows from, so the game can start its next frame at once instead of waiting for the screen to give its image back. Off by default for Ocarina of Time.

```mermaid
sequenceDiagram
    participant Game as Game (CPU)
    participant GPU
    participant Screen
    Note over Game,Screen: Frame buffering off
    Game->>GPU: frame 1
    GPU->>Screen: frame 1, shown at the next refresh
    Note over GPU: idle until the screen gives the image back
    Screen-->>Game: image free again
    Game->>GPU: frame 2
    Note over Game,Screen: Frame buffering on
    Game->>GPU: frame 1, then a copy into the buffer
    Note over Game: image free once copied
    Game->>GPU: frame 2
    GPU->>Screen: frame 1 from the buffer, at the next refresh
    Note over GPU: keeps working: frame 2 while frame 1 is on screen
```

- **Cost:** up to one frame more latency between your input and the screen, and two more frame-sized images in memory.

### Metal 4 pipelines

Before the GPU can draw something, the app has to build a *pipeline* for it: the game's shaders compiled for the Mac's GPU, with the drawing settings. Building one takes tens of milliseconds, so a scene full of new ones stutters. With Metal 4 pipelines, on by default, the app keeps what it built in a pipeline archive on the Mac, and builds most pipelines in a few microseconds from a shared base.

```mermaid
flowchart TD
    start([Game starts]) --> prepare["Prepare, before the first frame:<br/>build what the archive<br/>and the prewarm lists name"]
    prepare --> pre{"Prebuild done for<br/>this game version?"}
    pre -->|no: first start,<br/>game or app update| prebuild["Pipeline prebuild:<br/>a stand-in for every shader pair<br/>(Preparing pipelines, a few minutes, once)"]
    prebuild --> archive
    pre -->|yes| draw
    draw{"A draw needs<br/>a pipeline"}
    draw -->|built already| ok[Draw]
    draw -->|never seen| stand{"Stand-in for its<br/>shader pair?"}
    stand -->|yes| hybrid["Draw with the stand-in<br/>(hybrid pipeline)"]
    hybrid --> bg[Build the real pipeline<br/>in the background]
    stand -->|no| wait["Build it now:<br/>the game waits, a stutter"]
    bg --> archive[(Pipeline archive<br/>and prewarm list)]
    wait --> archive
    archive -.->|next start| prepare
```

At start, before the game's first frame, the app prepares what it already knows: the pipelines in the archive and those the prewarm lists name (one comes with the game, one grows on the Mac as you play). A pipeline never seen before is drawn meanwhile with a stand-in for its pair of shaders, a *hybrid* pipeline that reads the draw's vertices in a general way and draws the same picture, while the real pipeline is built in the background and archived for the next start.

- **When to change it:** turn it off only if the game crashes or runs out of memory with it.
- **Cost:** memory for the archive while the game runs, and storage on the Mac.

### Pipeline prebuild

Builds a stand-in for every pair of shaders the game has and puts them into the pipeline archive, so that a scene you have never seen has a stand-in for each of its draws instead of a stutter. It runs before the game's first frame, behind a **Preparing pipelines** screen: the first start waits a few minutes for it, once, and so does the first start after a game update or an app update that brings new shaders. Every other start skips it. An app packed with its pipeline archive (the packing script's default) brings the stand-ins with it, so its first start builds none. It needs Metal 4 pipelines, and its row shows only while that option is on. On by default.

- **When to change it:** turn it off if you don't want to wait at that first start.
- **Cost:** on, a wait of a few minutes once. Off, no wait, but a pipeline seen for the first time makes the game stall briefly while it is built, until the archive holds it.

### Encode thread

The app turns the game's graphics commands into Metal commands on a thread of its own instead of the game's submitting thread, so the game's thread can go on sooner. It is on by default.

- **When to change it:** leave it on unless the game misbehaves with it; turning it off is a diagnostic step.

### Hold frames when late

With 60 fps chosen ([Frame rate](#frame-rate)), each frame is meant to stay on screen for one refresh. When a frame comes late, the app can either slow the game down to 30 fps for a while, or keep 60 and show late frames as they come.

```mermaid
flowchart LR
    subgraph on["Hold frames when late: on"]
        direction LR
        a60["60 fps:<br/>each frame shown<br/>for 1 refresh"] -->|3 late frames in a row| a30["30 fps:<br/>each frame shown<br/>for 2 refreshes"]
        a30 -->|frames fit again| a60
    end
    subgraph off["Hold frames when late: off"]
        direction LR
        b60["60 fps:<br/>each frame shown<br/>for 1 refresh"] -->|a late frame| late["shown one<br/>refresh later"]
        late --> b60
    end
```

- **On** (the default): an even 30 fps (or 20) in heavy scenes instead of a mix of 30 and 60.
- **Off:** the game keeps aiming at 60; a late frame is shown one refresh later and the next one goes on as usual, so heavy scenes look less even but stay closer to 60 on average.
- **When to change it:** turn it off if the game often falls to 30 fps although it is only slightly late.

### Performance HUD

Apple's performance overlay shows frame rate, frame and GPU times, and memory. It helps compare settings. Leave it off for play.

## The Mac settings window

The Mac app ([A Mac app](development.md#a-mac-app)) shows its settings in a window before the game starts: the game's icon, name and version with **Play** at the top, then a tab for each group of settings, **Graphics**, **Controls**, **Speedrun**, **General** and **Performance** (⌘1 to ⌘5), each in cards such as Display and Picture. The window opens on the tab you last used, at the size you left it. A setting that only matters while another has a given value (Frame generation at 30 fps, Hide during gameplay with the timer on) appears indented under it. **General** also has the window's own options, **Show this window at launch** and **Reset to tested defaults**.

Click **Play** (or press Return) to start the game. ⌘Q or closing the window ends the app without the game. The app remembers your choices, and a game started without the window, from a front end or with the window turned off, uses them too ([Saved choices](frontends.md#saved-choices)). A setting fixed by an `env.txt` or by the program that started the app is shown greyed out with a lock.

Turn off **Show this window at launch** to start the game at once with your choices. Hold Option while the app opens to see the window again. `DM_LAUNCHER=0` in the app's `env.txt` or in its environment, or opening it with `open <app> --args --no-launcher`, also skips the window; your choices still apply. `DM_SAVED_CHOICES=0` starts with the tested defaults instead.

## Settings in a file

A line like `DM_PRESENT_SNAP=1` in the app's `env.txt` (`~/Library/Application Support/NativeNavi/<title ID>/env.txt`) sets a setting from the file: the settings window shows it greyed out, and the file wins over your choice and the game's default. Quit and reopen the app after editing the file. The variables:

| Setting | Variable | Values |
|---|---|---|
| Frame rate | `DM_FPS_TARGET` | `30`, `60` |
| Frame generation | `DM_FRAMEGEN` | `1`, `0` |
| Dynamic resolution | `DM_DYNAMIC_RESOLUTION` | `1`, `0` |
| Render scale | `DM_RENDER_SCALE` | `0.5` to `1.0` |
| Console mode | `DM_OPMODE` | `1` docked, `0` handheld |
| Screen upscaling | `DM_PRESENT_UPSCALE` | `off`, `metalfx` |
| 3D upscaler | `DM_UPSCALER` | `game`, `metalfx` |
| 3D upscaler sharpness | `DM_UPSCALER_SHARPNESS` | `0.0` to `1.0` |
| HDR | `DM_HDR` | `0` Off, `2` Game's HDR |
| Game language | `DM_LANG` | a language code, such as `ja` |
| Display mode | `DM_FULLSCREEN` | `1` fullscreen, `0` a window |
| Pause when the game window loses focus | `DM_PAUSE_ON_FOCUS_LOSS` | `1` on, `0` off |
| Screen | `DM_SCREEN` | the screen the window opens and goes fullscreen on: its display ID (`NSScreenNumber`), `#<n>` for its 0-based index in macOS's screen list (`#0` the main one), or a part of its name, any case (`DELL`); unset, macOS places it |
| Discord status | `DM_DISCORD` | `1`, `0` |
| Speedrun timer | `DM_SPEEDRUN` | `1`, `0` |
| Hide during gameplay | `DM_SPEEDRUN_HIDE` | `1`, `0` |
| Game rumble | `DM_RUMBLE` | `1`, `0` |
| Rumble strength | `DM_RUMBLE_GAIN` | `0` to `16` |
| Rumble cutoff | `DM_RUMBLE_MIN` | `0` to `0.9` |
| Press a button to join | `DM_PAD_PRESS_TO_JOIN` | `1`, `0` |
| Buttons by letter | `DM_PAD_LETTERS` | `1`, `0` |
| Switch 2 controllers | `DM_SW2` | `1`, `0` |
| Stick dead zone | `DM_PAD_DEADZONE` | `0` to `0.5` |
| Microphone | `DM_MIC` | `1`, `0` |
| Microphone gain | `DM_MIC_GAIN` | `1` to `8` |
| Frame buffering | `DM_PRESENT_SNAP` | `1`, `0` |
| Metal 4 pipelines | `DM_PSO_MTL4` | `1`, `0` |
| Pipeline prebuild | `DM_PSO_PREBUILD` | `1`, `0` |
| Encode thread | `DM_NVN_ENC_THREAD` | `1`, `0` |
| Hold frames when late | `DM_FPS_HOLD` | `on`, `off` |
| Performance HUD | `DM_METAL_HUD` | `1`, `0` |
| Practice tools | `DM_PRACTICE` | `1`, `0` |
| Practice save | `DM_PRACTICE_SAVE` | a save's folder, such as one of a pack's in `practice/packs/` |

`DM_LAUNCHER=0` skips the settings window; the choices you saved there still apply. `DM_SAVED_CHOICES=0` starts with the tested defaults and keeps your saved choices for later. How the settings are listed for the game: [dm/games/settings.tsv](../dm/games/settings.tsv).
