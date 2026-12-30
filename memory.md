# Typefree — Project Memory / Handoff Log

> Purpose of this file: a precise, offline record of **what we built, why, what
> works, what's left, and what we want next** — so that a future session (me, the
> user, or another AI) can resume *without re-deriving context*. Read this first.

Last updated: 2026-06-07 (reliable autostart + configurable hotkey; default now
**Right Ctrl**, not Alt+Z. Repo pushed to GitHub. About to test a clean reinstall.)

---

## 1. What the user wants (the goal, in their words)

- A mic-to-text tool on **Linux** that works like Windows' **`Win+H`**.
- Must work **everywhere** — wherever the text cursor is blinking (browser,
  terminal/CLI, editor, chat). Output to **both** the cursor *and* the clipboard.
- **Always on** (background daemon, auto-start on boot).
- **Free** and prefer **offline**.
- Hotkey: **customizable**, chosen at install. Default is now **Right Ctrl**
  (was Alt+Z — see §4f for why letter hotkeys leak and F-keys can need Fn).
- Recording style: **hold-to-talk** (hold to record, release to transcribe).
  Toggle (press to start / press again to stop) is also acceptable.
- The user is **not technical about internals** — wants it to "just work",
  minimal manual steps, and does **not** want to approve command after command.
- The user runs commands as **the logged-in user** (`hero`), not as root/Claude.

## 2. Environment (verified facts about the machine)

- Host: `TheBeast`. User: `hero`. Email: iamhero337@gmail.com.
- OS: KDE **neon** / Ubuntu 24.04 (noble) base. Kernel 6.17.
- **Session: Wayland** (`XDG_SESSION_TYPE=wayland`, `XDG_CURRENT_DESKTOP=KDE`).
  There's an XWayland display at `:1` but the compositor is Wayland (KWin).
- `sudo` password is known to the user; for non-interactive installs the script
  accepts `STT_PASSWORD=...` and pipes to `sudo -S`. **Do NOT commit the password.**
- Groups before install: hero was NOT in `input`. We added it (needs relogin).
- Audio: PipeWire/Pulse present; input devices include `sof-hda-dsp`, `pulse`,
  `default`. Mic capture via sounddevice/PortAudio works.

## 3. Why the design changed (the key lesson)

The **first attempt** used `pynput` (global hotkey) + `xclip` (clipboard) +
`print()` to stdout. **This cannot work on Wayland:**
- Wayland blocks apps from grabbing **global** hotkeys → pynput can't see Alt+Z
  system-wide.
- `xclip` only talks to the **X11** clipboard, not Wayland-native apps.
- A daemon's `print()` goes to the **journal/log**, NOT to the focused input —
  it does not "type where the cursor is".

So we **re-architected around kernel-level mechanisms** that bypass Wayland's
restrictions and work on **both Wayland and X11**:
- **evdev** reads the keyboard from `/dev/input/event*` (sees the hotkey globally).
- **ydotool + ydotoold** inject keystrokes via `/dev/uinput` (types at the cursor).
- **wl-copy** (Wayland) / **xclip** (X11 fallback) for the clipboard.
- **OpenAI Whisper** (local model) does the speech→text, offline.

### The ydotool gotcha (important)
Ubuntu's apt ships **ydotool 0.1.8**, which has **no daemon** — it recreates the
virtual uinput device on every call, so the **first characters get dropped**
("ydotoold backend unavailable… latency+delay issues"). We **build ydotool 1.x
from source** so `ydotoold` keeps a persistent warm device. **Verified**: a full
test string round-tripped with **zero dropped characters**.

## 4. What was built (current state — all committed to git)

Repo: `/home/hero/Documents/Gits/typefree` — on GitHub at
`git@github.com:Iamhero337/typefree.git` (`origin/main`).

Files:
- `typefree.py` — the daemon. evdev hotkey loop (hold/toggle), sounddevice
  recording, Whisper transcription, output via ydotool (type) + wl-copy/xclip.
  Config from `~/.config/typefree/config.json` + `TYPEFREE_*` env overrides.
- `requirements.txt` — openai-whisper, evdev, sounddevice, scipy, numpy.
- `install.sh` — full installer (apt deps, builds ydotool 1.x, pip install,
  adds user to `input`, installs udev rule, installs+enables user services).
  Supports `STT_PASSWORD` for non-interactive sudo.
- `uninstall.sh`, `status.sh`, `logs.sh` — helpers.
- `typefree.service` — user service running the daemon (Wants/After ydotoold).
- `ydotoold.service` — user service for ydotoold (`/usr/local/bin/ydotoold`,
  socket at `$XDG_RUNTIME_DIR/.ydotool_socket`, perm 0660, owned by user).
- `99-typefree-uinput.rules` — udev rule: `/dev/uinput` → group `input`, 0660.
- `config.example.json` — default config (copied to ~/.config on install).
- `README.md` — user-facing docs. `architecture.md` — deep technical docs.
- `LICENSE` (MIT), `.gitignore`.

### Verified working (on this machine)
- ✅ ydotool 1.x typing — exact string round-trip, no dropped chars
  (proved with an evdev capture script reading the virtual device).
- ✅ Whisper loads `base` and transcribes (tested via espeak-ng synthetic audio).
- ✅ evdev `find_keyboards()` finds both real keyboards.
- ✅ mic input devices present; sounddevice imports/queries fine.
- ✅ wl-copy/wl-paste clipboard round-trip.
- ✅ udev rule applied: `/dev/uinput` is `crw-rw---- root input`.
- ✅ Both services `enabled` for auto-start.

## 4b. User feedback (added after reboot — the "how do I know it's running?" fix)

After the reboot cleared the `input`-group blocker, both services auto-started
and a live mic test **worked end-to-end** (hold Alt+Z → speech typed at cursor +
on clipboard). The user's next concern: a silent background daemon gives **no
indication** it's recording/working — all status went only to the journal.

So we added **two-channel feedback** (both toggleable in config: `notify`, `sound`):
- **On-screen toasts** via `notify-send` (libnotify-bin). Uses
  `x-canonical-private-synchronous:typefree` hint so toasts replace in one slot
  instead of stacking. States: 🎤 ready (on boot) · 🎙️ Listening… (record start)
  · ⏳ Transcribing… (release) · 📝 Typed: <preview> (success) · 🔇 No speech /
  🤚 Too short / ⚠️ failed (problems).
- **Sound cues** via `paplay` (already present) playing freedesktop `.oga`:
  `message-new-instant` (start) · `dialog-warning` (empty/error). Files live in
  `/usr/share/sounds/freedesktop/stereo/`. **User preference (asked & confirmed):
  only the START sound — success is SILENT (the 📝 toast is enough). Do not add a
  "done" chime back.** The warn tone only fires on failure.

Helpers `_notify()` / `_play()` in `typefree.py` are best-effort & non-blocking
(`subprocess.Popen`, swallow errors) so feedback never breaks dictation.
`libnotify-bin` added to `install.sh` apt deps. Service env already has
`DBUS_SESSION_BUS_ADDRESS` + `WAYLAND_DISPLAY`, so toasts reach the screen from
the `systemd --user` unit. **User confirmed: "it works perfectly, I got what I
wanted."**

## 4c. System-tray icon (added after feedback)

Native **KDE Plasma tray icon** via **PyQt5 `QSystemTrayIcon`** (already installed;
speaks the StatusNotifierItem/SNI spec that Plasma Wayland uses — no AppIndicator
needed). Qt inits fine from the `systemd --user` env with `QT_QPA_PLATFORM`
defaulting to wayland; `QSystemTrayIcon.isSystemTrayAvailable()` → True.

Design (in `typefree.py`, method `_make_tray`):
- Qt **must own the main thread**, so when the tray is on, the evdev select loop
  moves to a background thread (`_evdev_loop`) and `app.exec_()` blocks in main.
  Tray off → evdev loop runs in main thread as before (graceful fallback if PyQt
  missing / headless; logs a warning, keeps toasts+sound).
- Icon is drawn at runtime with QPainter (a white mic glyph on a colored disc) —
  no icon files. Colors encode state: blue=ready, red=listening, amber=
  transcribing, grey=paused. Tooltip mirrors the state.
- Cross-thread updates are marshaled via a `pyqtSignal(str)` (`set_state()` is
  safe to call from the evdev/worker threads; the slot runs on the GUI thread).
- Right-click menu: header (hotkey·mode), **Pause dictation** (checkable → sets
  `daemon.paused`, which short-circuits `_on_key`), **Quit Typefree** (`os._exit(0)`;
  service is `Restart=on-failure` so a clean exit stays down).
- Config flag `tray` (default true). `python3-pyqt5` added to install.sh deps.
- Verified: SNI item registered with `org.kde.StatusNotifierWatcher`, and the
  owning DBus connection PID == the typefree MainPID.

## 4d. GOTCHA: installed copy vs repo (BIT US ONCE — now fixed)

`typefree.service` ExecStart runs **`%h/.local/share/typefree/typefree.py`**, the
**installed** copy — NOT the repo. install.sh does `cp typefree.py "$SHARE_DIR/"`.
So editing the repo + `systemctl --user restart` ran **stale code**: the first
round of toast/sound edits never actually executed in the daemon (only the manual
`notify-send`/`paplay` test commands did). **Fix applied on this machine:** the
installed file is now a **symlink** → the repo
(`~/.local/share/typefree/typefree.py -> /home/hero/Documents/Gits/typefree/typefree.py`),
so every repo edit + restart is live. (A fresh `install.sh` run would replace the
symlink with a copy again — re-symlink after installing if developing.)

## 4e. Reliable autostart (fixed a once-per-boot crash)

Fresh install + reboot: the daemon **core-dumped once on every boot**, then
systemd's `Restart` brought it back ~3s later — so `status.sh` always looked
healthy and the failure hid in the journal (`qt.qpa.xcb: could not connect to
display` → `qFatal` → SIGABRT core dump).

Root cause: the user unit was `WantedBy=default.target`, so it started at early
login **before** the KDE compositor exported `WAYLAND_DISPLAY`/`DISPLAY`. The
`After=graphical-session.target` line was inert because the unit wasn't *wanted
by* that target. Qt's tray init then hit no-display and aborted at the **C++
level** — uncatchable by the Python `try/except` (so the "run headless" fallback
never fired).

Fixes (commit `49927fc`):
- `typefree.service`: `PartOf=graphical-session.target` + `WantedBy=graphical-session.target`
  so the `After=` ordering is effective and it starts only once a display exists.
- `typefree.py`: `_wait_for_display()` guards Qt init (polls `WAYLAND_DISPLAY`/
  `DISPLAY` up to 8s) — never touches Qt without a display, so it falls back to
  the headless toasts+sound path instead of crashing.
- `typefree-launch.sh` (new) + `.desktop`: clicking the app icon is now
  **idempotent + self-healing** — `systemctl --user enable` (autostart) + `start`
  + a confirmation toast. Installer fills the launcher's absolute path into the
  `.desktop` (Exec can't expand `$HOME`). This is the manual fallback if boot
  autostart ever doesn't take (e.g. first login before the `input` group is live).
- **User CONFIRMED** clean autostart on a real reboot ("done it started").

## 4f. Configurable hotkey + safe default (Alt+Z → Right Ctrl)

Two real bugs with letter hotkeys, both because the daemon reads evdev
**passively** (it never *consumes* the keystroke, so the focused app sees it too):
1. **Leak:** pressing Alt+Z fast enough that `Z` registers before `Alt` types a
   literal `z`. The user hit this hard in KDE's app-search field: **autorepeat
   flooded `ZZZZZZ`** while held.
2. **Fn trap:** F9 (a leak-proof function key) needs **Fn+F9** on media-key
   keyboards — annoying. The user's keyboard does this.

Also checked the user's idea of **Super+Z**: it's already KDE `MinimizeAll=Meta+Z`
*and* still a letter combo (same leak) — rejected. (Scanned `kglobalshortcutsrc`;
`Meta+Space`, `Ctrl+Space`, `Meta+grave`, `Menu`, `Pause` are FREE on this box.)

Resolution:
- **Default is now `rightctrl` / `none`** — no Fn, no character (can't leak),
  and the desktop doesn't grab a lone Right Ctrl. The user is running it; the
  daemon announces `🎤 Typefree ready — Right Ctrl`.
- `typefree.py`: added non-letter keys to `KEYCODE` (`rightctrl`, `rightalt`,
  `rightshift`, `menu`, `capslock`, `insert`, `home`, `end`, `pageup`, `pagedown`,
  `pause`, `scrolllock`, `printscreen`), plus a `KEY_LABELS` map so the UI shows
  "Right Ctrl" not "RIGHTCTRL". DEFAULT_CONFIG updated.
- **`config.json` is now the single source of truth** for the hotkey: the
  service unit **no longer** sets `TYPEFREE_HOTKEY/MODIFIER/MODE` (those env vars
  would override config, defeating the picker). Env override still works if you
  set it yourself. Only `YDOTOOL_SOCKET` stays in the unit.
- `install.sh`: new **`choose_hotkey()`** picker (mirrors `choose_model()`),
  written into config.json at install. Options: 1) Right Ctrl (recommended)
  2) F9 (with Fn caveat) 3) Alt+Z 4) Menu 5) custom (`key` or `modifier+key`).
  Honors `$TYPEFREE_HOTKEY`/`$TYPEFREE_MODIFIER`; defaults `rightctrl none` non-TTY.
- **Multi-modifier (e.g. Ctrl+Alt+Z) is NOT supported yet** — daemon takes a
  single modifier only. Open if the user wants it.
- Docs (README, architecture, .desktop) updated to Right Ctrl.

## 5. The ONE remaining manual step (blocker) — RESOLVED

The user must **log out and back in** (or reboot) **once**. Reason: `hero` was
added to the `input` group, but Linux only applies new group membership on a
fresh login. Until then, the `systemctl --user` services can't open
`/dev/input` (evdev) or `/dev/uinput` (ydotoold) — both fail with permission /
exit-code errors and loop on restart. This is unavoidable from a script.

After relogin, both services auto-start. Verify with:
```bash
bash ~/Documents/Gits/typefree/status.sh
```
Then: **hold Alt+Z, speak, release** → text at cursor + on clipboard.

### How to test BEFORE relogin (for an AI/dev debugging)
Use `sg input -c '...'` to run a command in a shell that has the `input` group
immediately, e.g. the verification we used:
`sg input -c 'python3 /tmp/verify_typing.py'`.

## 6. What we want next / open ideas (not done yet)

- ✅ DONE: confirmed end-to-end after reboot (live mic test passed).
- ✅ DONE: recording-state feedback — toasts + sounds (see §4b). A persistent
  tray icon is still possible but toasts already cover the need.
- ✅ CONFIRMED: PortAudio reaches Pulse/PipeWire from the `--user` service.
- ✅ DONE: installer now asks accuracy-vs-RAM and writes the chosen Whisper model
  into config.json (`choose_model()` in install.sh; honors $TYPEFREE_MODEL, falls
  back to 'base' when non-interactive). Models & approx *resident* RAM: tiny ~0.6,
  base ~0.9, small ~1.3, medium ~2.5, large ~4.5 GB — model stays loaded (always-on
  daemon), runs on CPU not GPU.
- User's current machine runs the **`small`** model (~1.2 GB measured), chosen
  2026-06-07 for better laptop accuracy.
- ✅ DONE: hotkey is now chosen at install (`choose_hotkey()`), stored in
  config.json; default Right Ctrl. See §4f.
- ✅ DONE: reliable boot autostart + self-healing app launcher. See §4e.
- ✅ DONE: repo pushed to **GitHub** (`git@github.com:Iamhero337/typefree.git`,
  `origin/main`).
- Possible: **multi-modifier hotkeys** (Ctrl+Alt+Z) — not supported yet.
- Possible: a `typefree` CLI to change hotkey/model without editing JSON.
- Possible: auto-paste fallback (`ydotool key ctrl+v`) for apps where typing is
  slow; note terminals need ctrl+shift+v.
- Possible: VAD / silence trim, and a "type incrementally as you speak" mode.
- Audio in the user service: confirm PortAudio reaches Pulse/PipeWire under
  systemd `--user` (worked in a normal shell; re-check inside the service).

## 7. Gotchas / decisions to remember

- Keep everything **user-level** (user services + `input` group). We chose this
  over a root service because audio (Pulse) and the Wayland session live in the
  user session; a root daemon can't easily reach them.
- `pip` needs `--break-system-packages` on this Ubuntu (PEP 668).
- ydotool must be **1.x from source**; do not rely on apt's 0.1.8.
- Hotkey codes: `typefree.py` maps friendly names → evdev keycodes; modifier is
  one of alt/ctrl/shift/super/none.
- Default Whisper model is `base` (good speed/accuracy). Bigger = more accurate,
  slower, larger download.
- **Never commit the sudo password** or any secret to git.

## 8. Stable Anchor & The `dev.grab()` Trap
- **The Perfect Stable Build**: Commit `e77c94d` (from June 7, 2026). If anything goes wrong in the future or the app breaks inexplicably, **RESTORE TO `e77c94d`**.
- **The `dev.grab()` Trap**: In a later refactor (`f263b02` on June 23), an aggressive `dev.grab()` call was added to the `evdev` loop. This **broke the keyboard completely**, swallowing all keystrokes and causing the system to lock up / emit random presses without returning control to the OS. **DO NOT use `dev.grab()` in `typefree.py` without reinjecting keystrokes**, as it disables normal typing. The passive listening approach used in `e77c94d` is the correct architecture for this daemon.

## 9. July 2026 Memory Optimization (Zero-Leak Architecture)
- **The Problem**: Previously, `typefree` loaded PyTorch/Whisper on startup, permanently hoarding ~1-2GB of RAM. Even when we attempted dynamic loading and `gc.collect()`, PyTorch's C++ allocator and `glibc` refused to return the memory to the OS, leaving a 20% RAM footprint stranded.
- **The Fix**: The transcription logic (`whisper.load_model` and `model.transcribe`) was moved into an entirely separate subprocess using `multiprocessing.Process`.
- **The Result**: The background daemon now stays at an ultra-low **~0.6% RAM**. When the hotkey is released, the subprocess spawns, loads the model, transcribes, and then is forcefully killed by the OS. This physically guarantees 100% of the heavy AI memory is released instantly after every transcription. The trade-off is a 1-2s delay before typing as the model dynamically loads.

## 10. October 2026 Latency Overhaul (release → text in < 1 s)
- **Measured bottlenecks (before)**: (1) the per-dictation child process imported
  torch + loaded Whisper `small` only *after* key release (~2.5 s); (2) inference ran
  on CPU with openai-whisper (~3 s for 25 s of audio) although the laptop has an
  RTX 3050; (3) **`ydotool type` defaults to 20 ms delay + 20 ms hold = 40 ms per
  character** — a 420-char dictation took 16.8 s just to type. (3) was the biggest.
- **Fixes**: persistent `Transcriber` worker (spawn context, Pipe protocol) that is
  started on key **press** so the model loads while the user speaks; stays warm for
  `keep_warm_s` (default 300) then exits to free RAM (keeps the §9 RAM win).
  Engine = faster-whisper (CUDA float16 beam 5 → CPU int8 greedy fallback →
  openai-whisper fallback). `vad_filter=True` removes the "you"/"Thank you."
  hallucinations on silent clips. Audio goes over the pipe as float32 (no WAV/ffmpeg).
  Typing uses `ydotool type -d 1 -H 1 -f -` (stdin: no argv limit, no escape parsing).
- **Measured after**: warm release→text 0.15 s (short) / 0.56 s (25 s audio) /
  2.5 s (100 s audio); cold-but-prewarmed 0.64 s; typing 492 chars in 1.07 s,
  verified byte-exact by grabbing *only* the ydotoold virtual device and decoding it.
- **New config keys**: `device` (auto|cuda|cpu), `keep_warm_s`, `type_delay_ms`.

## 11. December 2026 Accuracy, GPU & Reliability Overhaul
- **Root causes found**:
  1. `~/.config/systemd/user/typefree.service` still had a stale June 26
     `Environment=CUDA_VISIBLE_DEVICES=` line, silently forcing Whisper onto CPU
     `int8` (`beam_size=1` greedy) instead of the RTX 3050 GPU.
  2. `condition_on_previous_text=True` + loosened `compression_ratio_threshold=2.8`
     + `no_speech_threshold=0.3` caused runaway repetition loops on >30s audio
     and noisy high-temperature fallbacks.
  3. GPU warmup ran with `vad_filter=True` on zeros, so Silero VAD skipped the
     buffer and left the first real dictation to pay CUDA/cuBLAS init cost.
  4. `find_keyboards()` was also opening `ydotoold virtual device`, lacked
     hotplug re-scanning, and `ydotool` dropped non-ASCII typographic quotes/dashes.
- **Fixes**:
  - `condition_on_previous_text=False`, restored `compression_ratio_threshold=2.4`,
    `log_prob_threshold=-1.0`, `no_speech_threshold=0.6`, tuned Silero VAD
    (`threshold=0.35`, `min_silence_duration_ms=500`, `speech_pad_ms=350`),
    added 200ms trailing silence pad + DC-offset removal.
  - Real CUDA warmup (`vad_filter=False`), smart `compute_type="auto"`
    (`int8_float16` first for `large`/`medium`, `float16` for smaller models),
    and fixed `_is_cache_miss()` so CUDA errors don't trigger false HF downloads.
  - Excluded `ydotoold`/virtual devices in `find_keyboards()`, added hotplug
    rescanning in `_evdev_loop`, multi-modifier set tracking, clean `SIGTERM`/Quit
    worker cleanup, `ydotool` ASCII normalization + clipboard rescue on failure.
  - Added `tests/test_typefree.py` (11 unit tests) and removed the stale
    `CUDA_VISIBLE_DEVICES=` from the installed service unit; switched local
    `config.json` model to `large-v3-turbo` (already cached).

## 12. December 26, 2026 UX, Chord Protection & Post-Processing
- **Bare-modifier hotkeys & chord protection**:
  - Added `leftctrl`, `leftalt`, and `leftshift` to `KEYCODE` and `KEY_LABELS`.
  - Added `cancel_on_other_key` (default `True`) and `chord_grace_ms` (default
    `180` ms) so holding a bare modifier like `leftctrl` in `hold` mode waits
    briefly before starting and cancels immediately if another key is pressed
    (preserving `Ctrl+C`, `Ctrl+V`, etc.).
- **MPRIS media auto-pause**:
  - Added `pause_media` (default `True`) using `playerctl` to pause active
    players when recording starts and resume only those players on stop, cancel,
    or shutdown.
- **Text post-processing (`post_process_text`)**:
  - Added `filter_filler_words` (default `True`, strips hesitation fillers like
    "um"/"uh" and cleans orphaned punctuation), `spoken_punctuation` (default
    `False`, converts "comma"/"period"/"new line"/etc.), and `replacements`
    (case-insensitive word/phrase map).
- **Permanent warm / prewarm & tray signals**:
  - `keep_warm_s < 0` keeps the Whisper worker loaded permanently;
    `prewarm_on_start` (default `False`, auto-enabled when `keep_warm_s < 0`)
    loads the model at daemon startup.
  - Added a 300 ms `QTimer` in the PyQt5 tray loop so `SIGTERM`/`SIGINT`
    handlers fire promptly.
- **Tests**: expanded `tests/test_typefree.py` to 14 unit tests (added chord
  grace/cancel and `post_process_text` coverage).

## 13. December 30, 2026 Return to On-Demand Unload (`keep_warm_s: 0`)
- **The Problem**: With `keep_warm_s: -1` and `prewarm_on_start: true` in the
  local `config.json`, `large-v3-turbo` stayed permanently loaded in the worker
  process (~1.76 GB RAM even when idle at login).
- **Fixes**:
  - Set local `~/.config/typefree/config.json` to `"keep_warm_s": 0` and
    `"prewarm_on_start": false` so the worker loads on hotkey press,
    transcribes, and exits immediately to return 100% of model RAM/VRAM.
  - Updated `DEFAULT_CONFIG["keep_warm_s"]` and `config.example.json` default
    from `300` to `0`, and added immediate worker cleanup (`_kill_if_not_kept_warm`)
    on chord cancel, dead-mic abort, and too-short recordings.
  - Updated `README.md`, `architecture.md`, and `memory.md` to reflect the
    on-demand load → transcribe → unload lifecycle.

## 14. December 30, 2026 Corrupt-Cache Hang Fix & English-Only Model Switch
- **Root Cause ("Still transcribing…" hang)**:
  - A reboot interrupted `faster-whisper`'s download of `large-v3-turbo`,
    leaving a 3.7 MB snapshot with no `model.bin`.
  - `_is_cache_miss()` didn't match `"Unable to open file 'model.bin'"`, so
    Typefree fell back to `openai-whisper` and silently downloaded a 1.3 GB
    `.pt` file while holding `self.busy = True` ("Still transcribing…").
- **Fixes**:
  - Updated `_is_cache_miss()` in `typefree.py` to match `"unable to open file"`
    and `"model.bin"` so incomplete caches trigger a clean `faster-whisper`
    re-download (added unit test in `tests/test_typefree.py`).
  - Switched local `~/.config/typefree/config.json` to **`distil-medium.en`**
    (394M params, 2 decoder layers, ~6.8× faster than Large, better English
    accuracy than `small.en` and Telegram `TinyASR`), cleared the broken
    `large-v3-turbo` HF snapshot + 1.3 GB `~/.cache/whisper/large-v3-turbo.pt`,
    and pre-downloaded `distil-medium.en` once.
  - Documented the English STT comparison (`distil-medium.en`, `distil-small.en`,
    Telegram `TinyASR`, `Moonshine`, `Parakeet TDT 0.6B`) in `README.md`.
