#!/usr/bin/env python3
"""
Typefree - Speech-to-Text for Linux (Wayland + X11)

Reads the keyboard at the kernel level (evdev), so the global hotkey works
on Wayland *and* X11. On hotkey, it records the mic, transcribes with
Whisper, then types the text at your cursor (ydotool) and copies it to the
clipboard (wl-copy / xclip).

Hotkey modes:
  hold   - hold the hotkey to record, release to transcribe   (default)
  toggle - press once to start, press again to stop

Configured via ~/.config/typefree/config.json or environment variables.
"""
import os
import re
import sys
import json
import time
import queue
import shutil
import select
import signal
import logging
import threading
import subprocess
import unicodedata

import numpy as np
import sounddevice as sd
import evdev
from evdev import ecodes

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("typefree")

CONFIG_PATH = os.path.expanduser("~/.config/typefree/config.json")

DEFAULT_CONFIG = {
    "hotkey": "rightctrl",  # main key, combined with a modifier below
    "modifier": "none",     # alt | ctrl | super | shift | none
                            # default is a bare Right-Ctrl on purpose: it needs
                            # no Fn (unlike F-keys on media keyboards), produces
                            # no character (so a leaked keystroke can't type
                            # text — a letter hotkey floods "zzz" via autorepeat),
                            # and isn't grabbed by the desktop on its own.
    "mode": "hold",         # hold | toggle
    "model": "base",        # whisper: tiny|base|small|medium|large
    "language": "en",       # transcription language, or "auto"
    "type_out": True,       # type text at the cursor
    "clipboard": True,      # also copy to clipboard
    "notify": True,         # show on-screen toast (recording / result)
    "sound": True,          # play a short audio cue (start / done / empty)
    "tray": True,           # show a system-tray icon (status + menu)
    "sample_rate": 16000,
    "device": "auto",       # auto | cuda | cpu  (auto = GPU when available)
    "compute_type": "auto", # auto | float16 | int8_float16 | int8
    "keep_warm_s": 0,       # keep the model loaded this long after a dictation
                            # 0 = load per dictation and unload immediately;
                            # > 0 = keep warm N s; < 0 = keep loaded permanently
    "prewarm_on_start": False,  # load model immediately at daemon startup
    "type_delay_ms": 1,     # per-key delay for ydotool (its default, 20, types
                            # only ~25 chars/s — a long dictation took 15 s+)
    "vad_threshold": 0.35,  # Silero VAD speech sensitivity (0.1-0.9; lower catches softer speech)
    "initial_prompt": "",   # optional vocabulary/style prompt for Whisper
    "hotwords": "",         # optional domain hotwords for faster-whisper
    "cancel_on_other_key": True,  # bare modifier hotkeys (e.g. leftctrl) cancel on chords like Ctrl+C
    "chord_grace_ms": 180,  # delay before starting bare-modifier hold dictation
    "pause_media": True,    # auto-pause playing MPRIS media while recording
    "filter_filler_words": True,  # strip hesitation fillers ("um", "uh", etc.)
    "spoken_punctuation": False,  # convert "comma", "period", etc. to symbols
    "replacements": {},     # case-insensitive word/phrase replacement map
}

# freedesktop sound cues (played via paplay / pw-play).
# Only "start" chimes on every use; success is silent (the toast is enough).
# "empty" is a quiet warning that only fires when a dictation failed.
SOUNDS = {
    "start": "message-new-instant",
    "empty": "dialog-warning",
}
SOUND_DIR = "/usr/share/sounds/freedesktop/stereo"

# Seconds after recording starts to check that the mic is delivering audio.
MIC_CHECK_S = 1.0
# Give up on opening the mic after this long (a healthy open takes ~20 ms).
MIC_OPEN_TIMEOUT_S = 2.0

# map friendly names -> evdev key codes
KEYCODE = {
    "a": ecodes.KEY_A, "b": ecodes.KEY_B, "c": ecodes.KEY_C, "d": ecodes.KEY_D,
    "e": ecodes.KEY_E, "f": ecodes.KEY_F, "g": ecodes.KEY_G, "h": ecodes.KEY_H,
    "i": ecodes.KEY_I, "j": ecodes.KEY_J, "k": ecodes.KEY_K, "l": ecodes.KEY_L,
    "m": ecodes.KEY_M, "n": ecodes.KEY_N, "o": ecodes.KEY_O, "p": ecodes.KEY_P,
    "q": ecodes.KEY_Q, "r": ecodes.KEY_R, "s": ecodes.KEY_S, "t": ecodes.KEY_T,
    "u": ecodes.KEY_U, "v": ecodes.KEY_V, "w": ecodes.KEY_W, "x": ecodes.KEY_X,
    "y": ecodes.KEY_Y, "z": ecodes.KEY_Z,
    "space": ecodes.KEY_SPACE, "f1": ecodes.KEY_F1, "f2": ecodes.KEY_F2,
    "f3": ecodes.KEY_F3, "f4": ecodes.KEY_F4, "f5": ecodes.KEY_F5,
    "f6": ecodes.KEY_F6, "f7": ecodes.KEY_F7, "f8": ecodes.KEY_F8,
    "f9": ecodes.KEY_F9, "f10": ecodes.KEY_F10, "f11": ecodes.KEY_F11,
    "f12": ecodes.KEY_F12,
    # Non-character keys usable as a standalone hotkey (modifier = none).
    # Handy when the F-row needs Fn to reach (media-key keyboards) — these need
    # no Fn and still type nothing. "rightctrl" is the ergonomic default.
    "leftctrl": ecodes.KEY_LEFTCTRL, "rightctrl": ecodes.KEY_RIGHTCTRL,
    "leftalt": ecodes.KEY_LEFTALT, "rightalt": ecodes.KEY_RIGHTALT,
    "leftshift": ecodes.KEY_LEFTSHIFT, "rightshift": ecodes.KEY_RIGHTSHIFT,
    "menu": ecodes.KEY_COMPOSE,
    "capslock": ecodes.KEY_CAPSLOCK, "insert": ecodes.KEY_INSERT,
    "home": ecodes.KEY_HOME, "end": ecodes.KEY_END,
    "pageup": ecodes.KEY_PAGEUP, "pagedown": ecodes.KEY_PAGEDOWN,
    "pause": ecodes.KEY_PAUSE, "scrolllock": ecodes.KEY_SCROLLLOCK,
    "printscreen": ecodes.KEY_SYSRQ,
}

MODIFIERS = {
    "alt": {ecodes.KEY_LEFTALT, ecodes.KEY_RIGHTALT},
    "ctrl": {ecodes.KEY_LEFTCTRL, ecodes.KEY_RIGHTCTRL},
    "shift": {ecodes.KEY_LEFTSHIFT, ecodes.KEY_RIGHTSHIFT},
    "super": {ecodes.KEY_LEFTMETA, ecodes.KEY_RIGHTMETA},
    "none": set(),
}

MODIFIER_KEYS = {
    ecodes.KEY_LEFTCTRL, ecodes.KEY_RIGHTCTRL,
    ecodes.KEY_LEFTALT, ecodes.KEY_RIGHTALT,
    ecodes.KEY_LEFTSHIFT, ecodes.KEY_RIGHTSHIFT,
    ecodes.KEY_LEFTMETA, ecodes.KEY_RIGHTMETA,
}

# Pretty names for keys that shouldn't be shown as a bare uppercase token
# (used in the "ready" log line, toast, and tray tooltip).
KEY_LABELS = {
    "leftctrl": "Left Ctrl", "rightctrl": "Right Ctrl",
    "leftalt": "Left Alt", "rightalt": "Right Alt",
    "leftshift": "Left Shift", "rightshift": "Right Shift",
    "menu": "Menu", "capslock": "Caps Lock",
    "pageup": "Page Up", "pagedown": "Page Down", "scrolllock": "Scroll Lock",
    "printscreen": "Print Screen", "space": "Space",
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH) as f:
                cfg.update(json.load(f))
        except Exception as e:
            log.warning("Could not read config (%s); using defaults", e)
    # env overrides (handy for the systemd unit)
    cfg["hotkey"] = os.environ.get("TYPEFREE_HOTKEY", cfg["hotkey"]).strip().lower()
    cfg["modifier"] = os.environ.get("TYPEFREE_MODIFIER", cfg["modifier"]).strip().lower()
    cfg["mode"] = os.environ.get("TYPEFREE_MODE", cfg["mode"]).strip().lower()
    cfg["model"] = os.environ.get("TYPEFREE_MODEL", cfg["model"]).strip()
    cfg["language"] = os.environ.get("TYPEFREE_LANGUAGE", cfg["language"]).strip()
    cfg["compute_type"] = os.environ.get("TYPEFREE_COMPUTE_TYPE", cfg["compute_type"]).strip().lower()
    return cfg

# ---- transcription worker (separate process) ------------------------------
# The model lives in a child process so the daemon itself stays tiny (~100 MB):
# PyTorch/CTranslate2 never give their memory back to the OS, but a process
# exit does. The worker starts the moment you *press* the hotkey (loading while
# you speak) and exits immediately after transcription when `keep_warm_s` is 0
# (default), or stays warm for `keep_warm_s` seconds for repeat dictations.

TEMPERATURES = (0.0, 0.2, 0.4, 0.6, 0.8, 1.0)

# Map typographic Unicode punctuation emitted by Whisper to ASCII equivalents
# because ydotool's ascii2keycode_map drops non-ASCII characters silently.
_YDOTOOL_CHAR_MAP = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u2032": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u2033": '"',
    "\u2013": "-", "\u2014": "--", "\u2212": "-",
    "\u2026": "...", "\u00a0": " ", "\u202f": " ", "\u2022": "-",
})


_FILLER_RE = re.compile(
    r"(?:^|(?<=\s)|(?<=[\"'(\[]))"
    r"(?:u+h+m*|u+m+|e+r+m*|a+h+|h+m+)"
    r"(?=$|[\s,.;:!?\"')\]])",
    re.IGNORECASE,
)
_SPOKEN_PUNCT = (
    (re.compile(r"\b(?:new line|newline)\b", re.IGNORECASE), "\n"),
    (re.compile(r"\bexclamation (?:mark|point)\b", re.IGNORECASE), "!"),
    (re.compile(r"\bquestion mark\b", re.IGNORECASE), "?"),
    (re.compile(r"\bopen paren(?:thesis)?\b", re.IGNORECASE), "("),
    (re.compile(r"\bclose paren(?:thesis)?\b", re.IGNORECASE), ")"),
    (re.compile(r"\bsemicolon\b", re.IGNORECASE), ";"),
    (re.compile(r"\bcolon\b", re.IGNORECASE), ":"),
    (re.compile(r"\bcomma\b", re.IGNORECASE), ","),
    (re.compile(r"\bperiod\b", re.IGNORECASE), "."),
)


def post_process_text(text, cfg):
    """Apply optional spoken punctuation, custom replacements, and filler cleanup."""
    if not text:
        return text
    out = text
    if cfg.get("spoken_punctuation"):
        for pat, sym in _SPOKEN_PUNCT:
            out = pat.sub(sym, out)
        out = re.sub(r"\s+([.,!?;:)])", r"\1", out)
        out = re.sub(r"\(\s+", "(", out)
        out = re.sub(r" *\n *", "\n", out)
    replacements = cfg.get("replacements") or {}
    if isinstance(replacements, dict) and replacements:
        for src, dst in sorted(replacements.items(), key=lambda kv: len(kv[0]), reverse=True):
            if src:
                out = re.sub(rf"\b{re.escape(src)}\b", str(dst), out, flags=re.IGNORECASE)
    if cfg.get("filter_filler_words", True):
        # Remove fillers and clean orphaned punctuation/whitespace
        out = _FILLER_RE.sub("", out)
        out = re.sub(r"\s+([,.;:!?])", r"\1", out)
        out = re.sub(r"([,;:])\s*([.!?])", r"\2", out)
        out = re.sub(r",\s*,+", ",", out)
        out = re.sub(r"^\s*[,.;:]+\s*", "", out)
        out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip()


def normalize_for_ydotool(text):
    """Return (ascii_text, lossy) safe for ydotool's ASCII keymap."""
    mapped = text.translate(_YDOTOOL_CHAR_MAP)
    ascii_text = (
        unicodedata.normalize("NFKD", mapped)
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    orig_nonspace = sum(1 for c in mapped if not c.isspace())
    kept_nonspace = sum(1 for c in ascii_text if not c.isspace())
    lossy = orig_nonspace > 0 and kept_nonspace < orig_nonspace * 0.5
    return ascii_text, lossy


def _resolve_cuda_computes(cfg):
    """Return ordered CUDA compute types to try for the configured model."""
    want = (cfg.get("compute_type") or "auto").lower()
    if want != "auto":
        return [want]
    model_name = cfg.get("model", "").lower()
    if "large" in model_name or "medium" in model_name:
        # int8_float16 halves VRAM (~1.3 GB for large-v3-turbo) with same accuracy/speed
        return ["int8_float16", "float16"]
    return ["float16", "int8_float16"]


def _is_cache_miss(err):
    """True when local_files_only failed because the model isn't cached or is incomplete."""
    name = type(err).__name__
    msg = str(err).lower()
    return (
        isinstance(err, FileNotFoundError)
        or "LocalEntryNotFound" in name
        or "local_files_only" in msg
        or "cannot find the requested files" in msg
        or "unable to open file" in msg
        or "model.bin" in msg
    )


def _load_engine(cfg):
    """Load the fastest available Whisper engine. Returns (transcribe_fn, desc).

    Prefers faster-whisper (CTranslate2): ~4x faster than openai-whisper and
    on the GPU when there is one. Falls back to CPU if CUDA fails, and to
    openai-whisper if faster-whisper isn't installed.
    """
    lang = None if cfg["language"] == "auto" else cfg["language"]
    want = cfg.get("device", "auto")
    prompt = (cfg.get("initial_prompt") or "").strip() or None
    hotwords = (cfg.get("hotwords") or "").strip() or None
    vad_threshold = float(cfg.get("vad_threshold", 0.35))
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        WhisperModel = None

    if WhisperModel is not None:
        import ctranslate2
        devices = []
        if want in ("auto", "cuda") and ctranslate2.get_cuda_device_count() > 0:
            for compute in _resolve_cuda_computes(cfg):
                devices.append(("cuda", compute))
        if want in ("auto", "cpu") or not devices:
            cpu_ct = (cfg.get("compute_type") or "auto").lower()
            if cpu_ct in ("auto", "float16", "int8_float16"):
                cpu_ct = "int8"
            devices.append(("cpu", cpu_ct))
        threads = max(1, min(8, (os.cpu_count() or 2) // 2))
        last_err = None
        for device, compute in devices:
            try:
                kw = dict(device=device, compute_type=compute, cpu_threads=threads)
                try:  # skip the Hugging Face network round-trip when cached
                    model = WhisperModel(cfg["model"], local_files_only=True, **kw)
                except Exception as cache_err:
                    if not _is_cache_miss(cache_err):
                        raise
                    log.info("downloading faster-whisper model '%s' (one-time) ...",
                             cfg["model"])
                    model = WhisperModel(cfg["model"], **kw)
                beam = 5 if device == "cuda" else 1  # beam search is ~free on GPU

                def transcribe(audio, model=model, beam=beam):
                    kw_t = dict(
                        language=lang,
                        beam_size=beam,
                        # Silero VAD drops silence: faster, and it stops the
                        # "you" / "Thank you." hallucinations on empty clips.
                        vad_filter=True,
                        vad_parameters=dict(
                            threshold=vad_threshold,
                            min_silence_duration_ms=500,
                            speech_pad_ms=350,
                        ),
                        no_speech_threshold=0.6,
                        log_prob_threshold=-1.0,
                        compression_ratio_threshold=2.4,
                        # False prevents runaway repetition loops on >30s audio
                        condition_on_previous_text=False,
                        temperature=TEMPERATURES,
                    )
                    if prompt:
                        kw_t["initial_prompt"] = prompt
                    if hotwords:
                        kw_t["hotwords"] = hotwords
                    segments, _ = model.transcribe(audio, **kw_t)
                    return "".join(s.text for s in segments).strip()

                # Real warm-up pass with vad_filter=False so CUDA kernels/cuBLAS
                # actually initialize now while the user is still speaking.
                warm_segs, _ = model.transcribe(
                    np.zeros(16000, dtype=np.float32),
                    language=lang, beam_size=beam, vad_filter=False,
                )
                list(warm_segs)
                return transcribe, f"faster-whisper {cfg['model']} on {device} ({compute})"
            except Exception as e:
                last_err = e
                log.warning("faster-whisper on %s (%s) failed: %s", device, compute, e)
        log.warning("falling back to openai-whisper (%s)", last_err)

    import whisper
    import torch
    device = "cuda" if want != "cpu" and torch.cuda.is_available() else "cpu"
    model = whisper.load_model(cfg["model"], device=device)

    def transcribe(audio):
        result = model.transcribe(
            audio,
            language=lang,
            fp16=(device == "cuda"),
            no_speech_threshold=0.6,
            logprob_threshold=-1.0,
            compression_ratio_threshold=2.4,
            condition_on_previous_text=False,
            temperature=TEMPERATURES,
            initial_prompt=prompt,
        )
        return result["text"].strip()

    return transcribe, f"openai-whisper {cfg['model']} on {device}"


def transcription_worker(cfg, conn):
    """Child-process main loop. Messages from the daemon:
         ("ping",)                      keep-alive (sent when recording starts)
         ("transcribe", job_id, audio)  float32 mono @ sample_rate
       Replies: ("ready", desc) once, then ("result"|"error", job_id, payload).
    """
    t0 = time.monotonic()
    logging.getLogger("faster_whisper").setLevel(logging.WARNING)  # per-clip spam
    try:
        transcribe, desc = _load_engine(cfg)
    except Exception as e:
        log.error("could not load Whisper model: %s", e)
        conn.send(("fatal", None, str(e)))
        return
    log.info("model ready in %.1fs: %s", time.monotonic() - t0, desc)
    conn.send(("ready", None, desc))

    keep_warm = float(cfg.get("keep_warm_s", 0))
    # Before the first job the user may still be talking, so wait generously.
    # keep_warm < 0 means keep loaded permanently (poll(None) never times out).
    timeout = None if keep_warm < 0 else max(keep_warm, 300.0)
    while True:
        try:
            if not conn.poll(timeout):
                log.info("worker idle for %.0fs; exiting to free memory", timeout)
                return
            msg = conn.recv()
        except (EOFError, OSError):
            return  # daemon went away
        if msg[0] != "transcribe":
            continue  # ping: just resets the idle timer
        _, job_id, audio = msg
        try:
            t = time.monotonic()
            text = transcribe(audio)
            log.info("transcribed %.1fs of audio in %.2fs",
                     len(audio) / cfg["sample_rate"], time.monotonic() - t)
            conn.send(("result", job_id, text))
        except Exception as e:
            log.error("transcription failed in worker: %s", e)
            try:
                conn.send(("error", job_id, str(e)))
            except OSError:
                return
        if keep_warm == 0:
            return
        timeout = None if keep_warm < 0 else keep_warm


class Transcriber:
    """Daemon-side handle on the (lazily started) transcription worker."""

    def __init__(self, cfg):
        import multiprocessing as mp
        # "spawn", not fork: the daemon has Qt/PortAudio threads running, and
        # forking a threaded process can deadlock the child.
        self._ctx = mp.get_context("spawn")
        self.cfg = cfg
        self._lock = threading.Lock()
        self._proc = None
        self._conn = None
        self._ready = False
        self._job = 0

    def _alive(self):
        return self._proc is not None and self._proc.is_alive()

    def _spawn(self):
        parent, child = self._ctx.Pipe()
        proc = self._ctx.Process(
            target=transcription_worker, args=(self.cfg, child),
            name="typefree-worker", daemon=True,
        )
        proc.start()
        child.close()
        self._proc, self._conn, self._ready = proc, parent, False

    def _kill(self):
        if self._proc is not None:
            if self._proc.is_alive():
                self._proc.kill()
            self._proc.join(timeout=2)
        if self._conn is not None:
            self._conn.close()
        self._proc = self._conn = None
        self._ready = False

    def prewarm(self):
        """Start loading the model now (non-blocking), or keep a warm one alive."""
        with self._lock:
            try:
                if self._alive():
                    self._conn.send(("ping",))
                    return
                self._kill()  # reap an idle-exited worker
                self._spawn()
            except Exception as e:
                log.warning("could not start transcription worker: %s", e)
                self._kill()

    @property
    def ready(self):
        """True if the model is loaded (never blocks). Call only while no job
        is in flight — it consumes the worker's pending "ready" message."""
        with self._lock:
            if not self._alive():
                return False
            try:
                while not self._ready and self._conn.poll(0):
                    kind = self._conn.recv()[0]
                    if kind == "ready":
                        self._ready = True
                    elif kind == "fatal":
                        self._kill()  # transcribe() respawns and reports it
                        return False
            except (EOFError, OSError):
                self._kill()
                return False
            return self._ready

    def transcribe(self, audio):
        """Blocking. Returns the text; raises RuntimeError on failure."""
        for attempt in (1, 2):
            with self._lock:
                if not self._alive():
                    self._kill()
                    self._spawn()
                self._job += 1
                job, conn = self._job, self._conn
            try:
                conn.send(("transcribe", job, audio))
                return self._wait(conn, job, len(audio) / self.cfg["sample_rate"])
            except (EOFError, OSError, BrokenPipeError) as e:
                # the worker idled out just as we sent the job; retry once
                log.info("worker went away (%s); restarting", e or type(e).__name__)
                with self._lock:
                    self._kill()
                if attempt == 2:
                    raise RuntimeError("transcription worker crashed") from e

    def _wait(self, conn, job, duration_s):
        # Loading can include a one-time model download, so be patient until
        # the worker says "ready"; after that, a stuck job is a real hang.
        deadline = time.monotonic() + (60 + 2 * duration_s if self._ready else 900)
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not conn.poll(left):
                with self._lock:
                    self._kill()
                raise RuntimeError("transcription timed out")
            kind, job_id, payload = conn.recv()
            if kind == "ready":
                self._ready = True
                deadline = time.monotonic() + 60 + 2 * duration_s
            elif kind == "fatal":
                with self._lock:
                    self._kill()
                raise RuntimeError(payload)
            elif job_id == job:
                if kind == "error":
                    raise RuntimeError(payload)
                return payload

def _is_keyboard_device(dev):
    """True for physical keyboards; excludes virtual output devices like ydotoold."""
    name = (dev.name or "").lower()
    if "ydotoold" in name or "typefree" in name:
        return False
    if getattr(dev.info, "bustype", None) == ecodes.BUS_VIRTUAL:
        return False
    caps = dev.capabilities().get(ecodes.EV_KEY, [])
    return ecodes.KEY_Z in caps and ecodes.KEY_LEFTALT in caps


def find_keyboards(paths=None):
    """Return evdev devices that look like keyboards (excluding virtual devices)."""
    kbds = []
    for path in (evdev.list_devices() if paths is None else paths):
        try:
            dev = evdev.InputDevice(path)
        except Exception:
            continue
        try:
            if _is_keyboard_device(dev):
                kbds.append(dev)
            else:
                dev.close()
        except Exception:
            try:
                dev.close()
            except Exception:
                pass
    return kbds


class Recorder:
    def __init__(self, sample_rate):
        self.sample_rate = sample_rate
        self._q = queue.Queue()
        self._stream = None
        self._frames = []
        self._active = False
        self._cb_cancelled = [True]
        self.blocks = 0  # audio callbacks so far; stays 0 when the mic is dead

    def start(self):
        if self._active:
            return
        self._frames = []
        self.blocks = 0
        q = queue.Queue()
        cancelled = [False]
        self._q = q
        self._cb_cancelled = cancelled
        self._active = True

        def cb(indata, frames, time_info, status):
            if cancelled[0]:
                return
            if status:
                log.debug("audio status: %s", status)
            self.blocks += 1
            q.put(indata.copy())

        # A failed sound card can make PortAudio's open block for a long time.
        # Open in a helper thread so the hotkey thread never freezes; if the
        # open finishes after we gave up, the helper closes the stream itself.
        box = {}
        lock = threading.Lock()

        def open_stream():
            try:
                s = sd.InputStream(samplerate=self.sample_rate, channels=1,
                                   dtype="float32", callback=cb)
                s.start()
            except Exception as e:
                box["err"] = e
                return
            with lock:
                if not box.get("abandoned"):
                    box["stream"] = s
                    return
            cancelled[0] = True
            s.abort()
            s.close()

        opener = threading.Thread(target=open_stream, daemon=True)
        opener.start()
        opener.join(MIC_OPEN_TIMEOUT_S)
        with lock:
            stream = box.get("stream")
            if stream is None:
                box["abandoned"] = True
                cancelled[0] = True
        if stream is None:
            self._active = False
            raise box.get("err") or RuntimeError(
                "microphone did not open within %.0f s (sound card not "
                "responding)" % MIC_OPEN_TIMEOUT_S)
        self._stream = stream

    def stop(self):
        """Stop and return the recorded audio as a float32 array in [-1, 1]."""
        if not self._active:
            return None
        self._active = False
        self._cb_cancelled[0] = True
        try:
            # stop() waits for in-flight buffers; if the capture device never
            # delivered any (e.g. the sound card failed to resume), it blocks
            # for ~20 s. abort() returns at once and there is nothing to lose.
            if self.blocks:
                self._stream.stop()
            else:
                self._stream.abort()
            self._stream.close()
        except Exception:
            pass
        self._stream = None
        # Drain all remaining frames — get_nowait avoids blocking and
        # is safe here because the stream is already stopped.
        while True:
            try:
                self._frames.append(self._q.get_nowait())
            except queue.Empty:
                break
        if not self._frames:
            return None
        audio = np.concatenate(self._frames, axis=0).flatten().astype(np.float32, copy=False)
        if audio.size:
            audio = audio - float(np.mean(audio))
        # handed straight to Whisper: no WAV file, no ffmpeg decode
        return np.clip(audio, -1.0, 1.0).astype(np.float32, copy=False)


class Typefree:
    def __init__(self, cfg):
        self.cfg = cfg
        self.key = KEYCODE.get(cfg["hotkey"], ecodes.KEY_Z)
        self.mods = MODIFIERS.get(cfg["modifier"], MODIFIERS["alt"])
        self.mode = cfg["mode"]
        self._held_mods = set()
        self._state_lock = threading.Lock()
        self._pending_timer = None
        self._paused_players = []
        self.recording = False
        self.busy = False
        self.paused = False
        self._rec_t0 = 0.0
        self.tray = None
        self.recorder = Recorder(cfg["sample_rate"])
        self.transcriber = Transcriber(cfg)
        self._have_ydotool = shutil.which("ydotool") is not None
        self._have_wlcopy = shutil.which("wl-copy") is not None
        self._have_xclip = shutil.which("xclip") is not None
        self._notify_bin = shutil.which("notify-send")
        self._play_bin = shutil.which("paplay") or shutil.which("pw-play")
        self._playerctl_bin = shutil.which("playerctl")

    # ---- user feedback (toast + sound) ---------------------------------
    def _notify(self, title, body="", urgency="normal"):
        """Show/replace a desktop toast. Best-effort, never blocks."""
        if not (self.cfg["notify"] and self._notify_bin):
            return
        try:
            subprocess.Popen(
                [
                    self._notify_bin,
                    "-a", "Typefree",
                    "-i", "audio-input-microphone",
                    "-u", urgency,
                    "-t", "2500",
                    # collapse onto one slot instead of stacking
                    "-h", "string:x-canonical-private-synchronous:typefree",
                    title, body,
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            log.debug("notify failed: %s", e)

    def _play(self, which):
        """Play a short sound cue asynchronously. Best-effort."""
        if not (self.cfg["sound"] and self._play_bin):
            return
        name = SOUNDS.get(which)
        if not name:
            return
        path = os.path.join(SOUND_DIR, name + ".oga")
        if not os.path.exists(path):
            return
        try:
            subprocess.Popen(
                [self._play_bin, path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            log.debug("sound failed: %s", e)

    def _set_state(self, state):
        """Update the tray icon (thread-safe). No-op if tray is off."""
        if self.tray is not None:
            self.tray.set_state(state)

    # ---- output ---------------------------------------------------------
    def _type_text(self, text):
        if not self.cfg["type_out"]:
            return True
        if not self._have_ydotool:
            return False
        ascii_text, lossy = normalize_for_ydotool(text)
        if lossy or not ascii_text.strip():
            log.info("non-ASCII text cannot be typed via ydotool; copying to clipboard")
            self._clip_text(text, force=True)
            self._notify("📋 Copied to clipboard",
                         "Non-ASCII text copied (paste with Ctrl+V)")
            return False
        env = dict(os.environ)
        env.setdefault(
            "YDOTOOL_SOCKET",
            os.path.join(env.get("XDG_RUNTIME_DIR", "/tmp"), ".ydotool_socket"),
        )
        # -d/-H: ydotool's 20 ms defaults cost 40 ms per character. Text goes
        # in via stdin (-f -), which also turns off backslash-escape parsing.
        delay = str(max(0, int(self.cfg.get("type_delay_ms", 1))))
        timeout_s = 30 + len(ascii_text) * (2 * int(delay) + 5) / 1000
        try:
            res = subprocess.run(
                ["ydotool", "type", "-d", delay, "-H", delay, "-f", "-"],
                input=ascii_text.encode("ascii"), env=env, timeout=timeout_s,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            if res.returncode != 0:
                err = res.stderr.decode(errors="replace").strip()
                log.warning("ydotool type exited %d: %s", res.returncode, err)
                self._clip_text(text, force=True)
                self._notify("⚠️ Typing failed — copied to clipboard",
                             err or "Check ydotoold.service", urgency="critical")
                return False
            return True
        except Exception as e:
            log.warning("ydotool type failed: %s", e)
            self._clip_text(text, force=True)
            self._notify("⚠️ Typing failed — copied to clipboard",
                         str(e), urgency="critical")
            return False

    def _clip_text(self, text, force=False):
        if not (self.cfg["clipboard"] or force):
            return
        try:
            if self._have_wlcopy:
                subprocess.run(["wl-copy"], input=text.encode(), timeout=10, check=True)
            elif self._have_xclip:
                subprocess.run(
                    ["xclip", "-selection", "clipboard"],
                    input=text.encode(), timeout=10, check=True,
                )
        except Exception as e:
            log.warning("clipboard copy failed: %s", e)

    # ---- recording lifecycle -------------------------------------------
    def _prompt_hint(self, combo):
        verb = "Press" if self.mode == "toggle" else "Hold"
        return f"{verb} {combo} to dictate"

    def _pause_media(self):
        """Pause currently playing MPRIS media players (best-effort, non-blocking)."""
        if not (self.cfg.get("pause_media", True) and self._playerctl_bin):
            return
        try:
            res = subprocess.run(
                [self._playerctl_bin, "-l"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, timeout=0.4,
            )
            players = [p.strip() for p in res.stdout.splitlines() if p.strip()]
            paused = []
            for p in players:
                st = subprocess.run(
                    [self._playerctl_bin, f"--player={p}", "status"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, timeout=0.3,
                )
                if st.stdout.strip() == "Playing":
                    subprocess.Popen(
                        [self._playerctl_bin, f"--player={p}", "pause"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    paused.append(p)
            self._paused_players = paused
        except Exception as e:
            log.debug("media pause failed: %s", e)

    def _resume_media(self):
        """Resume only the MPRIS players we paused."""
        players = self._paused_players
        self._paused_players = []
        if not (players and self._playerctl_bin):
            return
        for p in players:
            try:
                subprocess.Popen(
                    [self._playerctl_bin, f"--player={p}", "play"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except Exception as e:
                log.debug("media resume failed: %s", e)

    def _cancel_pending(self):
        with self._state_lock:
            t = self._pending_timer
            self._pending_timer = None
        if t is not None:
            t.cancel()
            return True
        return False

    def _commit_pending_start(self):
        with self._state_lock:
            if self._pending_timer is None:
                return
            self._pending_timer = None
        self._start()

    def _kill_if_not_kept_warm(self):
        if float(self.cfg.get("keep_warm_s", 0)) == 0:
            self.transcriber._kill()

    def _cancel_recording(self):
        """Abort an active recording silently (e.g. when a modifier becomes a chord)."""
        self._cancel_pending()
        if not self.recording:
            return
        self.recording = False
        log.info("⏹️  recording cancelled (hotkey chord)")
        try:
            self.recorder.stop()
        except Exception:
            pass
        self._kill_if_not_kept_warm()
        self._resume_media()
        self._set_state("paused" if self.paused else "idle")
        self._notify("🎤 Typefree ready", self._prompt_hint(
            KEY_LABELS.get(self.cfg["hotkey"], self.cfg["hotkey"].upper())
        ))

    def _start(self):
        if self.recording:
            return
        if self.busy:
            self._notify("⏳ Still transcribing…", "Wait a moment before dictating again")
            self._play("empty")
            return
        self.recording = True
        self._rec_t0 = time.monotonic()
        log.info("🎙️  recording...")
        self._pause_media()
        try:
            self.recorder.start()
        except Exception as e:
            log.error("could not start mic: %s", e)
            self.recording = False
            self._resume_media()
            self._notify("🎤 Mic error", str(e), urgency="critical")
            self._play("empty")
            return
        # load the model while the user is still speaking
        self.transcriber.prewarm()
        self._set_state("recording")
        stop_hint = "press again to type" if self.mode == "toggle" else "release to type"
        self._notify("🎙️ Listening…", f"Speak now — {stop_hint}")
        self._play("start")
        # A working mic delivers a block every few ms. If nothing has arrived
        # after a second, warn now instead of letting the user talk to nothing.
        timer = threading.Timer(MIC_CHECK_S, self._check_mic, (self._rec_t0,))
        timer.daemon = True
        timer.start()

    def _check_mic(self, rec_t0):
        # rec_t0 ties the check to its own recording, not a later re-press
        if self.recording and self._rec_t0 == rec_t0 and self.recorder.blocks == 0:
            log.error("microphone is delivering no audio (sound card or "
                      "PipeWire problem — check `journalctl -k | grep -i sof`)")
            self._notify("🎤 Microphone not giving audio",
                         "Check your sound settings, or reboot if the sound "
                         "card failed", urgency="critical")
            self._play("empty")

    def _stop_and_transcribe(self):
        if not self.recording:
            return
        self.recording = False
        self.busy = True
        held_s = time.monotonic() - self._rec_t0
        log.info("⏹️  transcribing...")
        self._resume_media()
        self._set_state("busy")
        self._notify("⏳ Transcribing…", "")

        def work():
            try:
                audio = self.recorder.stop()
                if audio is None and held_s >= MIC_CHECK_S:
                    # held long enough for audio to flow, yet none came:
                    # the mic is dead, not the user too quick
                    log.info("(no audio from microphone)")
                    self._kill_if_not_kept_warm()
                    self._notify("🎤 Microphone not giving audio",
                                 "Check your sound settings, or reboot if "
                                 "the sound card failed", urgency="critical")
                    self._play("empty")
                    return
                if audio is None or len(audio) < self.cfg["sample_rate"] // 4:
                    log.info("(too short / nothing recorded)")
                    self._kill_if_not_kept_warm()
                    self._notify("🤚 Too short", "Hold the key while you speak")
                    self._play("empty")
                    return
                log.info("recorded %.1f s of audio",
                         len(audio) / self.cfg["sample_rate"])
                if not self.transcriber.ready:
                    self._notify("⏳ Loading model…", "")
                # Pad 200ms of trailing silence so final consonants/punctuation
                # aren't clipped when the user releases the hotkey immediately.
                pad = np.zeros(self.cfg["sample_rate"] // 5, dtype=np.float32)
                padded = np.concatenate([audio, pad])
                t = time.monotonic()
                text = post_process_text(self.transcriber.transcribe(padded), self.cfg)
                log.info("transcription took %.2fs", time.monotonic() - t)
                if not text:
                    rms = float(np.sqrt(np.mean(audio * audio)))
                    peak = float(np.max(np.abs(audio)))
                    log.info("(no speech detected; rms=%.4f peak=%.4f)", rms, peak)
                    self._notify("🔇 No speech detected", "")
                    self._play("empty")
                    return
                log.info("📝 %s", text)
                self._clip_text(text)
                t = time.monotonic()
                typed_ok = self._type_text(text)
                log.info("typed %d chars in %.2fs", len(text), time.monotonic() - t)
                if typed_ok or self.cfg["clipboard"]:
                    preview = text if len(text) <= 80 else text[:77] + "…"
                    label = "📝 Typed" if (self.cfg["type_out"] and typed_ok) else "📋 Copied"
                    self._notify(label, preview)
            except Exception as e:
                log.error("transcription error: %s", e)
                self._notify("⚠️ Transcription failed", str(e), urgency="critical")
                self._play("empty")
            finally:
                self.busy = False
                self._set_state("paused" if self.paused else "idle")

        threading.Thread(target=work, daemon=True).start()

    # ---- key handling ---------------------------------------------------
    def _uses_bare_modifier(self):
        return not self.mods and self.key in MODIFIER_KEYS

    def _on_key(self, code, value):
        # value: 1=down, 0=up, 2=autorepeat
        if self.paused and not self.recording and self._pending_timer is None:
            return
        if code in self.mods:
            if value == 0:
                self._held_mods.discard(code)
            else:
                self._held_mods.add(code)
            return
        if code != self.key:
            # Bare modifier hotkey (e.g. Left Ctrl): any other key pressed down
            # turns it into a normal shortcut (Ctrl+C, Ctrl+V, etc.), so cancel.
            if (
                value == 1
                and self.mode == "hold"
                and self._uses_bare_modifier()
                and self.cfg.get("cancel_on_other_key", True)
            ):
                if self._cancel_pending():
                    return
                if self.recording:
                    self._cancel_recording()
            return

        mod_ok = bool(self._held_mods) or not self.mods  # "none" modifier
        if self.mode == "hold":
            if value == 1 and mod_ok:
                grace_ms = int(self.cfg.get("chord_grace_ms", 180))
                if (
                    self._uses_bare_modifier()
                    and self.cfg.get("cancel_on_other_key", True)
                    and grace_ms > 0
                ):
                    with self._state_lock:
                        if self._pending_timer is None and not self.recording:
                            t = threading.Timer(grace_ms / 1000.0, self._commit_pending_start)
                            t.daemon = True
                            self._pending_timer = t
                            t.start()
                else:
                    self._start()
            elif value == 0:
                if self._cancel_pending():
                    return
                if self.recording:
                    self._stop_and_transcribe()
        else:  # toggle
            if value == 1 and mod_ok:
                if self.recording:
                    self._stop_and_transcribe()
                else:
                    self._start()

    def shutdown(self):
        """Clean up active audio stream and transcription worker on exit."""
        self._cancel_pending()
        try:
            self.recorder.stop()
        except Exception:
            pass
        self._resume_media()
        try:
            self.transcriber._kill()
        except Exception:
            pass

    def run(self):
        kbds = find_keyboards()
        if not kbds:
            log.error(
                "No keyboard input devices readable. Is the user in the "
                "'input' group? (logout/login after install)"
            )
            sys.exit(1)
        modname = self.cfg["modifier"]
        keyname = KEY_LABELS.get(self.cfg["hotkey"], self.cfg["hotkey"].upper())
        combo = keyname if modname == "none" \
            else f"{modname.capitalize()}+{keyname}"
        log.info("=" * 52)
        log.info("🎤 Typefree ready — %s (%s mode)", combo, self.mode)
        log.info("Listening on %d keyboard(s): %s",
                 len(kbds), ", ".join(d.name for d in kbds))
        if not self._have_ydotool:
            log.warning("ydotool not found: text won't be typed at cursor")
        if self.cfg["notify"] and not self._notify_bin:
            log.warning("notify-send not found: no on-screen toasts "
                        "(install 'libnotify-bin')")
        log.info("=" * 52)
        self._notify("🎤 Typefree ready", self._prompt_hint(combo))

        def _handle_sig(signum, frame):
            self.shutdown()
            os._exit(0)

        signal.signal(signal.SIGTERM, _handle_sig)
        signal.signal(signal.SIGINT, _handle_sig)

        keep_warm = float(self.cfg.get("keep_warm_s", 0))
        if self.cfg.get("prewarm_on_start", keep_warm < 0):
            log.info("prewarming model on startup (keep_warm_s=%s)...", self.cfg.get("keep_warm_s"))
            self.transcriber.prewarm()

        # Optional system-tray icon. Qt must own the main thread, so when the
        # tray is up the evdev loop runs in a background thread; otherwise the
        # evdev loop just runs here (original behaviour).
        if self.cfg.get("tray", True):
            self.tray = self._make_tray(combo)
        if self.tray is not None:
            threading.Thread(
                target=self._evdev_loop, args=(kbds,), daemon=True
            ).start()
            self.tray.run()  # blocks in Qt event loop until Quit
        else:
            self._evdev_loop(kbds)

    def _evdev_loop(self, kbds):
        # Strictly passive listening (NEVER use dev.grab()).
        fds = {dev.fd: dev for dev in kbds}
        known_paths = set(evdev.list_devices())
        while True:
            r, _, _ = select.select(fds, [], [], 3.0) if fds else ([], [], [])
            disconnected = False
            for fd in r:
                dev = fds.get(fd)
                if dev is None:
                    continue
                try:
                    for event in dev.read():
                        if event.type == ecodes.EV_KEY:
                            self._on_key(event.code, event.value)
                except OSError:
                    # device disappeared (unplugged); drop it cleanly
                    fds.pop(fd, None)
                    try:
                        dev.close()
                    except Exception:
                        pass
                    disconnected = True
            if disconnected and self.recording:
                # Keyboard unplugged mid-hold: finish recording rather than hanging
                self._stop_and_transcribe()
            # Hotplug check: re-scan only if /dev/input/event* changed
            current_paths = set(evdev.list_devices())
            if current_paths != known_paths or not fds:
                known_paths = current_paths
                active_paths = {d.path for d in fds.values()}
                new_paths = sorted(current_paths - active_paths)
                for new_dev in find_keyboards(new_paths):
                    log.info("Listening on new keyboard: %s", new_dev.name)
                    fds[new_dev.fd] = new_dev
            if not fds:
                log.error("All keyboards disconnected; waiting for reconnect...")
                time.sleep(2.0)

    # ---- system tray ----------------------------------------------------
    @staticmethod
    def _wait_for_display(timeout=8.0):
        """Return True once a display is reachable, else False after `timeout`.

        Qt aborts the *whole process* with qFatal()/SIGABRT if it can't connect
        to a display — that's a C++ abort, not a Python exception, so the
        try/except around Tray() cannot catch it. We must therefore confirm a
        display exists *before* importing Qt. At boot the systemd service can
        start a hair before the compositor exports WAYLAND_DISPLAY/DISPLAY, so
        we poll briefly to absorb that race rather than giving up immediately.
        """
        deadline = time.monotonic() + timeout
        while True:
            if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.5)

    def _make_tray(self, combo):
        """Build a QSystemTrayIcon. Returns a Tray object, or None if Qt/the
        tray is unavailable (daemon then runs headless with toasts+sound)."""
        if not self._wait_for_display():
            log.warning("no display (WAYLAND_DISPLAY/DISPLAY unset); "
                        "running headless with toasts+sound")
            return None
        try:
            from PyQt5.QtWidgets import (
                QApplication, QSystemTrayIcon, QMenu, QAction,
            )
            from PyQt5.QtGui import (
                QPixmap, QPainter, QColor, QBrush, QPen, QIcon,
            )
            from PyQt5.QtCore import Qt, QObject, QTimer, pyqtSignal
        except Exception as e:
            log.warning("tray disabled (PyQt5 unavailable): %s", e)
            return None

        daemon = self
        COLORS = {
            "idle": "#3b82f6",       # blue  — ready
            "recording": "#ef4444",  # red   — listening
            "busy": "#f59e0b",       # amber — transcribing
            "paused": "#6b7280",     # grey  — paused
        }
        TIPS = {
            "idle": f"Typefree — ready ({combo})",
            "recording": "Typefree — 🎙️ listening…",
            "busy": "Typefree — ⏳ transcribing…",
            "paused": "Typefree — ⏸️ paused",
        }

        def make_icon(state):
            color = COLORS.get(state, COLORS["idle"])
            pm = QPixmap(64, 64)
            pm.fill(Qt.transparent)
            p = QPainter(pm)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(QColor(color)))
            p.drawEllipse(4, 4, 56, 56)
            # white mic glyph
            p.setBrush(QBrush(QColor("white")))
            p.drawRoundedRect(26, 16, 12, 21, 6, 6)   # capsule
            pen = QPen(QColor("white"))
            pen.setWidth(3)
            pen.setCapStyle(Qt.RoundCap)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawArc(23, 24, 18, 18, 180 * 16, 180 * 16)  # cradle
            p.drawLine(32, 42, 32, 48)                      # stem
            p.drawLine(25, 48, 39, 48)                      # base
            p.end()
            return QIcon(pm)

        class Tray(QObject):
            sig = pyqtSignal(str)  # marshals state changes onto the GUI thread

            def __init__(self):
                super().__init__()
                self.app = QApplication.instance() or QApplication(sys.argv)
                self.app.setQuitOnLastWindowClosed(False)
                self.icon = QSystemTrayIcon()
                self.icon.setIcon(make_icon("idle"))
                self.icon.setToolTip(TIPS["idle"])

                menu = QMenu()
                header = QAction(f"Typefree — {combo} · {daemon.mode}", menu)
                header.setEnabled(False)
                menu.addAction(header)
                menu.addSeparator()
                self.pause_act = QAction("Pause dictation", menu, checkable=True)
                self.pause_act.toggled.connect(self._on_pause)
                menu.addAction(self.pause_act)
                menu.addSeparator()
                quit_act = QAction("Quit Typefree", menu)
                quit_act.triggered.connect(self._on_quit)
                menu.addAction(quit_act)
                self.icon.setContextMenu(menu)
                self.icon.show()
                self.sig.connect(self._apply)

            def _apply(self, state):
                self.icon.setIcon(make_icon(state))
                self.icon.setToolTip(TIPS.get(state, TIPS["idle"]))

            def set_state(self, state):
                """Thread-safe: callable from the evdev/worker threads."""
                self.sig.emit(state)

            def _on_pause(self, checked):
                daemon.paused = checked
                self.set_state("paused" if checked else "idle")
                if checked:
                    daemon._notify("⏸️ Paused", "Dictation hotkey is off")
                else:
                    daemon._notify("▶️ Resumed", daemon._prompt_hint(combo))

            def _on_quit(self):
                daemon._notify("🛑 Typefree stopped", "")
                self.icon.hide()
                daemon.shutdown()
                os._exit(0)

            def run(self):
                # Wake Qt periodically so Python SIGTERM/SIGINT handlers fire promptly.
                tick = QTimer()
                tick.timeout.connect(lambda: None)
                tick.start(300)
                self.app.exec_()

        try:
            return Tray()
        except Exception as e:
            log.warning("tray init failed (%s); running headless", e)
            return None


if __name__ == "__main__":
    cfg = load_config()
    Typefree(cfg).run()
