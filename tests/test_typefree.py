"""Unit tests for Typefree daemon logic (no hardware or dev.grab() required)."""
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
from evdev import ecodes

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import typefree  # noqa: E402


class TestNormalizationAndConfig(unittest.TestCase):
    def test_normalize_for_ydotool_typographic_ascii(self):
        text = "It\u2019s \u201cworking\u201d\u2014really\u2026 caf\u00e9!"
        out, lossy = typefree.normalize_for_ydotool(text)
        self.assertEqual(out, "It's \"working\"--really... cafe!")
        self.assertFalse(lossy)

    def test_normalize_for_ydotool_lossy_non_latin(self):
        out, lossy = typefree.normalize_for_ydotool("\u0928\u092e\u0938\u094d\u0924\u0947 \u0926\u0941\u0928\u093f\u092f\u093e")
        self.assertEqual(out.strip(), "")
        self.assertTrue(lossy)

    def test_resolve_cuda_computes(self):
        self.assertEqual(
            typefree._resolve_cuda_computes({"model": "large-v3-turbo", "compute_type": "auto"}),
            ["int8_float16", "float16"],
        )
        self.assertEqual(
            typefree._resolve_cuda_computes({"model": "small", "compute_type": "auto"}),
            ["float16", "int8_float16"],
        )
        self.assertEqual(
            typefree._resolve_cuda_computes({"model": "small", "compute_type": "float16"}),
            ["float16"],
        )

    def test_is_cache_miss(self):
        self.assertTrue(typefree._is_cache_miss(FileNotFoundError("missing")))
        LocalEntryNotFoundError = type("LocalEntryNotFoundError", (Exception,), {})
        self.assertTrue(typefree._is_cache_miss(LocalEntryNotFoundError("not cached")))
        self.assertTrue(typefree._is_cache_miss(RuntimeError("Unable to open file 'model.bin' in model '/tmp/snap'")))
        self.assertFalse(typefree._is_cache_miss(RuntimeError("CUDA out of memory")))


class TestKeyboardFiltering(unittest.TestCase):
    def _fake_dev(self, name, bustype, keys):
        dev = MagicMock()
        dev.name = name
        dev.info = types.SimpleNamespace(bustype=bustype)
        dev.capabilities.return_value = {ecodes.EV_KEY: keys}
        return dev

    def test_excludes_ydotoold_and_virtual_devices(self):
        kbd_keys = [ecodes.KEY_Z, ecodes.KEY_LEFTALT, ecodes.KEY_RIGHTCTRL]
        real = self._fake_dev("AT Translated Set 2 keyboard", 0x11, kbd_keys)
        ydotool = self._fake_dev("ydotoold virtual device", 0x03, kbd_keys)
        virt = self._fake_dev("Some Virtual Keyboard", ecodes.BUS_VIRTUAL, kbd_keys)
        mouse = self._fake_dev("USB Mouse", 0x03, [ecodes.BTN_LEFT])

        self.assertTrue(typefree._is_keyboard_device(real))
        self.assertFalse(typefree._is_keyboard_device(ydotool))
        self.assertFalse(typefree._is_keyboard_device(virt))
        self.assertFalse(typefree._is_keyboard_device(mouse))

    def test_no_dev_grab_in_source(self):
        src_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "typefree.py",
        )
        with open(src_path) as f:
            for lineno, line in enumerate(f, 1):
                code = line.split("#", 1)[0]
                self.assertNotIn(".grab(", code, f"Forbidden dev.grab() at line {lineno}")


class TestKeyStateAndOutput(unittest.TestCase):
    def _make_daemon(self, **overrides):
        cfg = dict(typefree.DEFAULT_CONFIG)
        cfg.update({"notify": False, "sound": False, "tray": False, "clipboard": False})
        cfg.update(overrides)
        d = typefree.Typefree(cfg)
        d._start = MagicMock()
        d._stop_and_transcribe = MagicMock()
        d._clip_text = MagicMock()
        d._notify = MagicMock()
        d._play = MagicMock()
        return d

    def test_hold_and_multi_modifier(self):
        d = self._make_daemon(hotkey="z", modifier="alt", mode="hold")
        d._on_key(ecodes.KEY_Z, 1)
        d._start.assert_not_called()

        d._on_key(ecodes.KEY_LEFTALT, 1)
        d._on_key(ecodes.KEY_RIGHTALT, 1)
        d._on_key(ecodes.KEY_LEFTALT, 0)  # right alt still held
        d._on_key(ecodes.KEY_Z, 1)
        d._start.assert_called_once()

        d.recording = True
        d._on_key(ecodes.KEY_Z, 0)
        d._stop_and_transcribe.assert_called_once()

    def test_pause_mid_recording_still_allows_release(self):
        d = self._make_daemon(hotkey="rightctrl", modifier="none", mode="hold")
        d.recording = True
        d.paused = True
        d._on_key(ecodes.KEY_RIGHTCTRL, 0)
        d._stop_and_transcribe.assert_called_once()

    def test_leftctrl_chord_cancels_before_grace(self):
        d = self._make_daemon(hotkey="leftctrl", modifier="none", mode="hold", chord_grace_ms=200)
        d._on_key(ecodes.KEY_LEFTCTRL, 1)
        self.assertIsNotNone(d._pending_timer)
        d._on_key(ecodes.KEY_C, 1)  # Ctrl+C
        self.assertIsNone(d._pending_timer)
        d._start.assert_not_called()

    def test_leftctrl_cancels_active_recording_on_chord(self):
        d = self._make_daemon(hotkey="leftctrl", modifier="none", mode="hold", chord_grace_ms=0)
        d.recording = True
        d._cancel_recording = MagicMock()
        d._on_key(ecodes.KEY_V, 1)  # Ctrl+V
        d._cancel_recording.assert_called_once()

    def test_post_process_text_fillers_and_replacements(self):
        cfg = {
            "filter_filler_words": True,
            "spoken_punctuation": True,
            "replacements": {"type free": "Typefree"},
        }
        out = typefree.post_process_text("Um, hello comma uh type free period", cfg)
        self.assertEqual(out, "hello, Typefree.")

    def test_type_text_failure_rescues_to_clipboard(self):
        d = self._make_daemon(type_out=True)
        d._have_ydotool = True
        bad_proc = types.SimpleNamespace(returncode=1, stderr=b"socket missing")
        with patch("subprocess.run", return_value=bad_proc):
            ok = d._type_text("Hello world\u2019s")
        self.assertFalse(ok)
        d._clip_text.assert_called_once_with("Hello world\u2019s", force=True)

    def test_type_text_normalizes_punctuation_for_ydotool(self):
        d = self._make_daemon(type_out=True)
        d._have_ydotool = True
        good_proc = types.SimpleNamespace(returncode=0, stderr=b"")
        with patch("subprocess.run", return_value=good_proc) as run_mock:
            ok = d._type_text("It\u2019s fine\u2014ok")
        self.assertTrue(ok)
        self.assertEqual(run_mock.call_args.kwargs["input"], b"It's fine--ok")


class TestRecorder(unittest.TestCase):
    def test_stop_removes_dc_and_clips(self):
        rec = typefree.Recorder(16000)
        rec._active = True
        rec.blocks = 1
        rec._cb_cancelled = [False]
        rec._stream = MagicMock()
        rec._q.put(np.array([[0.5], [0.7]], dtype=np.float32))
        audio = rec.stop()
        self.assertIsNotNone(audio)
        self.assertAlmostEqual(float(np.mean(audio)), 0.0, places=5)
        self.assertEqual(audio.dtype, np.float32)


if __name__ == "__main__":
    unittest.main()
