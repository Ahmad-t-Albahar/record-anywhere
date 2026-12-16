"""Sound cues and spoken elapsed time.

Cues are short WAV files shipped in recorder/sounds/ (made once during
development; the app never calls an online service). They play on a single
worker thread so they never overlap and never block the GUI.
"""
from __future__ import annotations

import queue
import threading
from pathlib import Path

import numpy as np
import soundfile as sf

SOUNDS = Path(__file__).resolve().parent / "sounds"
CUE_NAMES = ["start", "pause", "resume", "stop", "split", "time"]
SAFETY_MARGIN = 0.15  # seconds added to cue length before capture resumes


def cue_would_be_recorded(source: str, loopback_id: str, cue_id: str, default_id: str) -> bool:
    """True when a cue played now would land in a loopback recording.

    '' means "system default" for both device settings. Microphone pickup
    from loudspeakers can't be detected, so it isn't covered here.
    """
    if source not in ("loopback", "both"):
        return False
    return (loopback_id or default_id) == (cue_id or default_id)


class CuePlayer:
    def __init__(self):
        self.sounds: dict[str, tuple[np.ndarray, int]] = {}
        for name in CUE_NAMES:
            path = SOUNDS / f"{name}.wav"
            if path.exists():
                data, sr = sf.read(path, dtype="float32")
                self.sounds[name] = (data, sr)
        self.device_id = ""
        self.enabled = True
        self._jobs: "queue.Queue" = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="cues", daemon=True)
        self._thread.start()

    def length(self, name: str) -> float:
        if name not in self.sounds:
            return 0.0
        data, sr = self.sounds[name]
        return len(data) / sr

    def play(self, name: str) -> None:
        if self.enabled and name in self.sounds:
            self._jobs.put(("cue", name))

    def speak(self, text: str) -> None:
        self._jobs.put(("speak", text))

    def close(self) -> None:
        self._jobs.put(None)

    # ---- worker thread -----------------------------------------------------------
    def _speaker(self):
        import soundcard as sc
        if self.device_id:
            try:
                return sc.get_speaker(self.device_id)
            except Exception:
                pass
        return sc.default_speaker()

    def _run(self) -> None:
        voice = None
        while True:
            job = self._jobs.get()
            if job is None:
                return
            kind, arg = job
            try:
                if kind == "cue":
                    data, sr = self.sounds[arg]
                    # A little trailing silence keeps WASAPI from clipping the tail.
                    padded = np.concatenate([data, np.zeros(int(sr * 0.05), np.float32)])
                    self._speaker().play(padded, samplerate=sr, channels=1)
                else:
                    voice = voice or self._make_voice()
                    if voice is not None:
                        self._select_voice_output(voice)
                        voice.Speak(arg, 2)  # 2 = purge earlier speech; synchronous on this thread
            except Exception:
                pass  # cues are a convenience; never crash the app over them

    def _make_voice(self):
        try:
            import comtypes
            import comtypes.client
            comtypes.CoInitialize()
            return comtypes.client.CreateObject("SAPI.SpVoice")
        except Exception:
            return None

    def _select_voice_output(self, voice) -> None:
        try:
            name = self._speaker().name
            outputs = voice.GetAudioOutputs()
            for i in range(outputs.Count):
                token = outputs.Item(i)
                if token.GetDescription() == name:
                    voice.AudioOutput = token
                    return
        except Exception:
            pass
