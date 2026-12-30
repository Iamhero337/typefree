# 🎤 Typefree

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
![Platform: Linux](https://img.shields.io/badge/platform-Linux-blue)
![Display: Wayland | X11](https://img.shields.io/badge/display-Wayland%20%7C%20X11-blueviolet)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-yellow)
![Offline](https://img.shields.io/badge/Whisper-100%25%20offline-orange)
[![Stars](https://img.shields.io/github/stars/Iamhero337/typefree?style=social)](https://github.com/Iamhero337/typefree/stargazers)

**Type with your voice, anywhere on Linux.** Hold a hotkey, speak, release — your
words are transcribed by [OpenAI Whisper](https://github.com/openai/whisper)
(fully offline) and typed straight at your cursor, in any app: browser,
terminal, editor, chat.

It's the Linux answer to Windows' `Win+H` — and it works on **Wayland** (KDE,
GNOME, …) *and* X11.

```
Hold Right-Ctrl →  speak  →  release  →  text appears where your cursor is
```

## Demo

![Typefree in action](docs/demo.gif)

---

## Why this exists

Wayland deliberately blocks apps from grabbing global hotkeys or injecting
keystrokes (the tricks `pynput`/`xdotool` rely on). Typefree works *with* the
kernel instead:

| Need              | How Typefree does it                                  |
|-------------------|-------------------------------------------------------|
| Global hotkey     | reads `/dev/input` directly via **evdev** (X11+Wayland)|
| Type at cursor    | **ydotool** + **ydotoold** inject via `/dev/uinput`    |
| Clipboard         | **wl-copy** (Wayland) / **xclip** (X11)               |
| Speech → text     | **OpenAI Whisper**, offline, on your machine          |

> ⚠️ Ubuntu ships `ydotool` 0.1.8, which has **no daemon** and drops the first
> few characters it types. The installer builds **ydotool 1.x** from source so
> typing is reliable (verified: full string round-trips, zero drops).

---

## Requirements

- Linux with Wayland or X11 (tested on KDE Plasma / Wayland)
- Python 3.9+
- A microphone
- ~150 MB for the Whisper `base` model (downloaded on first run)
- `sudo` once, for installing packages + a udev rule
- **Fast + low background memory**: the daemon itself uses ~100 MB. The Whisper model
  runs in a separate worker process that starts loading the moment you *press* the
  hotkey (so it's ready by the time you release), transcribes on your NVIDIA GPU if
  you have one ([faster-whisper](https://github.com/SYSTRAN/faster-whisper)), and
  exits immediately after transcription by default (`keep_warm_s: 0`) to return
  all model RAM/VRAM to the OS (or stays warm for `keep_warm_s` seconds if set).
  Text typically appears well under a second after you release the key.

## Install

```bash
git clone https://github.com/Iamhero337/typefree.git
cd typefree
bash install.sh
```

The installer:
1. installs system deps (portaudio, ffmpeg, wl-clipboard, build tools)
2. builds & installs **ydotool 1.x + ydotoold**
3. `pip install`s the Python deps
4. adds you to the **`input`** group and installs a udev rule for `/dev/uinput`
5. installs + enables two user services: `ydotoold` and `typefree`

### ⚠️ One-time step: log out and back in

Reading the keyboard needs your login session to be in the **`input`** group.
Group membership only updates on a fresh login, so:

```bash
# after install: log out and back in (or reboot), then:
systemctl --user start typefree.service
bash status.sh
```

After that it auto-starts on every boot.

## Usage

1. **Hold `Right Ctrl`**
2. **Speak**
3. **Release**

Your speech is transcribed, **typed at the cursor**, and **copied to the
clipboard** (so you can paste with `Ctrl+V` too).

## Configuration

Edit `~/.config/typefree/config.json`:

```json
{
  "hotkey": "rightctrl",  // letter, "space", "f1".."f12", or a non-letter key
                          // like "rightctrl"/"leftctrl"/"rightalt"/"menu"/"pause"
  "modifier": "none",     // alt | ctrl | shift | super | none
  "mode": "hold",         // hold = hold-to-talk | toggle = press on/off
  "model": "base",        // tiny | base | small.en | distil-small.en | distil-medium.en | medium | large-v3-turbo
  "language": "en",       // language code, or "auto" to detect
  "type_out": true,       // type at the cursor
  "clipboard": true,      // also copy to clipboard
  "sample_rate": 16000,
  "device": "auto",       // auto (GPU if available) | cuda | cpu
  "compute_type": "auto", // auto | float16 | int8_float16 | int8
  "keep_warm_s": 0,       // 0 = load on demand & unload immediately (lowest RAM);
                          // > 0 = keep warm N s; < 0 = keep loaded permanently
  "prewarm_on_start": false, // load the Whisper model immediately on daemon startup
  "type_delay_ms": 1,     // per-key typing delay; raise to 5-10 if an app
                          // drops characters
  "vad_threshold": 0.35,  // Silero VAD sensitivity (lower catches softer speech)
  "initial_prompt": "",   // optional vocabulary/style prompt for Whisper
  "hotwords": "",         // optional domain hotwords for faster-whisper
  "cancel_on_other_key": true, // bare modifier hotkeys (e.g. leftctrl) cancel on chords like Ctrl+C
  "chord_grace_ms": 180,  // delay before starting bare-modifier hold dictation
  "pause_media": true,    // auto-pause playing MPRIS media while recording (via playerctl)
  "filter_filler_words": true, // strip hesitation fillers ("um", "uh", etc.)
  "spoken_punctuation": false, // convert "comma", "period", etc. to symbols
  "replacements": {}      // case-insensitive word/phrase replacement map
}
```

> The default is **Right Ctrl** on purpose: it needs no Fn key and types no
> character, so it can't leak text into the focused app. A *letter* hotkey like
> `Alt+Z` can leak its letter (or flood `zzzz` via autorepeat) because the
> daemon reads the keyboard without consuming the keystroke.

Apply changes:

```bash
systemctl --user restart typefree.service
```

### English-Only Model Comparison & Alternatives

For English-only dictation, `distil-medium.en` is the recommended drop-in sweet
spot in `faster-whisper` (faster than `small.en` with lower WER and zero extra
runtime dependencies):

| Model | Footprint / RAM | Speed | English Quality | Typefree Fit |
|---|---|---|---|---|
| **`distil-medium.en`** (recommended) | ~394M params (~0.8–1.5 GB) | ~6.8× faster than Large (2 decoder layers) | Best speed/accuracy balance (~11.1% short-form WER) | Drop-in (`faster-whisper`) |
| **`distil-small.en`** | ~166M params (~350 MB INT8) | ~5.6× faster than Large | Good (~12.1% short-form WER) | Drop-in (`faster-whisper`) |
| **Telegram TinyASR** (`TelegramMessenger/TinyASR`) | 30–38 MiB INT4 (~46–100 MB RAM) | 60×–120× RT on CPU | ~7.8% FLEURS / ~13.5% CV17 (≈ Whisper Tiny/Base) | Requires Rust/C FFI wrapper |
| **Moonshine** | ~27–62M params | Very fast CPU streaming | Trails Distil-Whisper on dense audio | Separate ONNX/HF runtime |
| **NVIDIA Parakeet TDT 0.6B** | ~600M params (~1.2–2 GB VRAM) | Fastest GPU throughput (>100× RT) | Top-tier (~6% avg WER) | Separate NeMo/ONNX runtime |

**Tips**
- Want push-to-toggle instead of push-to-talk? Set `"mode": "toggle"` (press
  once to start, again to stop).
- Prefer **Left Ctrl**? Set `"hotkey": "leftctrl"` — `cancel_on_other_key` and
  `chord_grace_ms` (180 ms) automatically cancel dictation if you press another
  key (so `Ctrl+C`, `Ctrl+V`, etc. keep working normally).
- Media playback (Spotify, browser, etc.) is paused automatically during
  dictation when `playerctl` is installed (`"pause_media": true`).
- More accuracy? Use `"model": "small"` or `"medium"` (slower, larger download).
- The hotkey is chosen during install and stored in `config.json` (the service
  unit no longer hardcodes it). The env vars `TYPEFREE_HOTKEY`,
  `TYPEFREE_MODIFIER`, `TYPEFREE_MODE`, `TYPEFREE_MODEL`, `TYPEFREE_LANGUAGE`
  still override the config if you set them yourself.

## Commands

```bash
bash status.sh      # are the services up? is the input group active?
bash logs.sh        # live logs
bash uninstall.sh   # remove everything

systemctl --user restart typefree.service
systemctl --user stop typefree.service
```

## How it works

```
  ┌────────────┐  Right-Ctrl ┌───────────┐  audio   ┌──────────┐
  │  keyboard  │──────────▶ │ typefree  │ ───────▶ │ Whisper  │
  │ /dev/input │   evdev    │  daemon   │          │ (offline)│
  └────────────┘            └─────┬─────┘          └────┬─────┘
                                  │ text                 │ text
                    ┌─────────────┴───────────┐          │
                    ▼                          ▼          │
              ydotool → /dev/uinput       wl-copy ◀───────┘
              (types at cursor)          (clipboard)
```

## Troubleshooting

**Nothing happens on Right Ctrl**
- `bash status.sh` — is `typefree` running and the `input` group active?
- If the group isn't active, log out/in.

**Text is copied but not typed at the cursor**
- Check `ydotoold` is running: `systemctl --user status ydotoold.service`
- Confirm `/dev/uinput` is `crw-rw---- root input`: `ls -l /dev/uinput`

**No speech detected / poor accuracy**
- Check the mic: `arecord -l`, and your default source in `pavucontrol`.
- Try a bigger model (`small`/`medium`) in the config.

**Some characters go missing when typing into one app**
- Raise `"type_delay_ms"` (e.g. `5`) in the config and restart the service.

**Wrong keyboard layout in typed text**
- ydotool types by keycode; exotic layouts may differ. File an issue.

## Uninstall

```bash
bash uninstall.sh
```

It also prints the manual cleanup commands (udev rule, `input` group, pip pkgs).

## Docs

- [`architecture.md`](architecture.md) — how it works and why, in depth.
- [`memory.md`](memory.md) — project handoff log: what we did, why, what's next.

## License

MIT — see [LICENSE](LICENSE).
