"""Custom sound effects: sounds/<name>.wav + sounds/sounds.json, used in messages as "(name)".

They work anywhere in a donation: inside local-voice parts, and in plain TTS.Monster messages (the message is
split around the sound and Local Voices stitches it in). A custom sound with the same name as one of
TTS.Monster's own sound effects replaces it. Each sound is loudness-matched when added; "volume" adjusts it.
"""
from __future__ import annotations

import json
import re
import shutil
import threading
import time
from pathlib import Path

import numpy as np
import soundfile as sf

from engine import ROOT, SR

SOUNDS = ROOT / "sounds"
META = SOUNDS / "sounds.json"
DELETED = SOUNDS / "_deleted"
NAME_OK = re.compile(r"^[a-z0-9_-]{2,24}$")
MAX_SECONDS = 30.0


def clean_name(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "", str(name).lower().replace(" ", "_"))[:24]


class SoundLibrary:
    def __init__(self):
        SOUNDS.mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.meta: dict[str, dict] = {}
        self._cache: dict[tuple, np.ndarray] = {}
        self.load()

    def load(self) -> None:
        try:
            meta = json.loads(META.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
        with self.lock:
            self.meta = {n: m for n, m in meta.items() if (SOUNDS / f"{n}.wav").exists()}
            for f in SOUNDS.glob("*.wav"):  # wavs dropped in by hand count too
                if f.stem not in self.meta and NAME_OK.match(f.stem):
                    self.meta[f.stem] = {"volume_db": 0.0, "added": time.strftime("%Y-%m-%d")}
            self._cache.clear()

    def _save(self) -> None:
        tmp = META.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.meta, indent=1), encoding="utf-8")
        tmp.replace(META)

    def names(self) -> set[str]:
        return set(self.meta)

    def path(self, name: str) -> Path:
        return SOUNDS / f"{name}.wav"

    def view(self) -> list[dict]:
        out = []
        for n, m in sorted(self.meta.items()):
            try:
                secs = round(sf.info(str(self.path(n))).duration, 2)
            except Exception:
                secs = 0.0
            out.append({"name": n, "volume_db": float(m.get("volume_db", 0.0)), "seconds": secs, "added": m.get("added", "")})
        return out

    def audio(self, name: str, sr: int = SR) -> np.ndarray | None:
        name = name.lower()
        with self.lock:
            m = self.meta.get(name)
            if m is None:
                return None
            key = (name, sr, float(m.get("volume_db", 0.0)), self.path(name).stat().st_mtime_ns)
            if key not in self._cache:
                from mixer import to_rate

                a, fsr = sf.read(str(self.path(name)), dtype="float32", always_2d=True)
                a = to_rate(a.mean(axis=1), fsr, sr) * (10 ** (float(m.get("volume_db", 0.0)) / 20))
                peak = float(np.max(np.abs(a))) if a.size else 0.0
                self._cache[key] = (a * (0.98 / peak) if peak > 0.98 else a).astype(np.float32)
            return self._cache[key]

    def add(self, src: Path, name: str, start: float = 0.0, length: float = 0.0, volume_db: float = 0.0) -> dict:
        from voices import decode_audio

        name = clean_name(name)
        if not NAME_OK.match(name):
            raise ValueError("sound names are 2-24 letters, numbers, _ or -")
        audio, sr = decode_audio(src, max_seconds=max(0.0, start) + MAX_SECONDS + 1)
        audio = audio[int(max(0.0, start) * sr):]
        keep = min(MAX_SECONDS, length) if length and length > 0 else MAX_SECONDS
        audio = audio[: int(keep * sr)]
        loud = np.flatnonzero(np.abs(audio) > 0.01)  # trim silence at both ends
        if not loud.size:
            raise ValueError("that clip is silent")
        audio = audio[max(0, loud[0] - int(0.01 * sr)): loud[-1] + int(0.05 * sr)]
        if len(audio) < 0.05 * sr:
            raise ValueError("that clip is too short")
        act = audio[np.abs(audio) > 0.01]
        audio = audio * (0.12 / (np.sqrt(np.mean(act ** 2)) + 1e-9))  # roughly the loudness of the voices
        peak = float(np.max(np.abs(audio)))
        if peak > 0.98:
            audio = audio * (0.98 / peak)
        with self.lock:
            tmp = self.path(name).with_suffix(".tmp.wav")
            sf.write(str(tmp), audio, sr, subtype="PCM_16")
            tmp.replace(self.path(name))
            self.meta[name] = {"volume_db": float(volume_db), "added": time.strftime("%Y-%m-%d")}
            self._save()
            self._cache.clear()
        return {"name": name, "seconds": round(len(audio) / sr, 2), "volume_db": float(volume_db)}

    def update(self, name: str, volume_db: float) -> None:
        with self.lock:
            if name not in self.meta:
                raise KeyError(name)
            self.meta[name]["volume_db"] = float(max(-24.0, min(12.0, volume_db)))
            self._save()
            self._cache.clear()

    def delete(self, name: str) -> None:
        with self.lock:
            if name not in self.meta:
                raise KeyError(name)
            DELETED.mkdir(exist_ok=True)
            shutil.move(str(self.path(name)), str(DELETED / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.wav"))
            self.meta.pop(name)
            self._save()
            self._cache.clear()
