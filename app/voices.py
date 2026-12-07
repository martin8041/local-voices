"""Voice library: voices/<tag>/ref.wav + voice.json (+ preview.wav, cached conditioning).

Drop audio files into voices/_inbox/ and they're imported on the next scan, named after the file
("Big Bird.mp3" -> tag "bigbird"). Deleted voices move to voices/_deleted/.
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

from engine import DEFAULTS, ROOT, SR, clean_settings
from fx import clean_fx

VOICES = ROOT / "voices"
INBOX = VOICES / "_inbox"
DELETED = VOICES / "_deleted"
AUDIO_EXT = {".wav", ".mp3", ".flac", ".ogg", ".m4a", ".mp4", ".aac", ".opus", ".webm", ".mkv", ".mov"}
TAG_OK = re.compile(r"^(?!(?:con|prn|aux|nul|com\d|lpt\d|link)$)[a-z0-9_]{2,32}$")  # no Windows device names
PREVIEW_TEXT = "Hey chat! Start your message with {tag} colon and I'll read it out like this."
MAX_REF_SECONDS = 60  # Chatterbox only looks at the first 6-10 s for style and the whole clip for the speaker embedding


def make_tag(name: str) -> str:
    return re.sub(r"[^a-z0-9_]", "", name.lower().replace(" ", ""))[:32]


def decode_audio(path: Path, max_seconds: float = 16 * 60) -> tuple[np.ndarray, int]:
    """Any audio/video file -> float32 mono, stopping after max_seconds (a 6-hour VOD never fills RAM)."""
    try:
        with sf.SoundFile(str(path)) as f:
            data = f.read(frames=int(max_seconds * f.samplerate), dtype="float32", always_2d=True)
            return data.mean(axis=1), f.samplerate
    except Exception:
        pass
    import av

    with av.open(str(path)) as box:
        stream = next(s for s in box.streams if s.type == "audio")
        resampler = av.AudioResampler(format="flt", layout="mono", rate=SR)
        frames = []
        total, limit = 0, int(max_seconds * SR)
        for frame in box.decode(stream):
            for out in resampler.resample(frame):
                a = out.to_ndarray().reshape(-1)
                frames.append(a)
                total += len(a)
            if total >= limit:
                break
        for out in resampler.resample(None):
            frames.append(out.to_ndarray().reshape(-1))
    if not frames:
        raise ValueError("no audio in that file")
    return np.concatenate(frames).astype(np.float32), SR


MAX_SOURCE_SECONDS = 15 * 60  # kept per voice so the clip can be re-trimmed later in the editor


def save_source(src: Path, dest: Path) -> float:
    """The whole uploaded/downloaded audio (mono 24 kHz, up to 15 min) as voices/<tag>/source.wav."""
    audio, sr = decode_audio(src)
    if sr != SR:
        from scipy.signal import resample_poly
        from math import gcd

        g = gcd(sr, SR)
        audio, sr = resample_poly(audio, SR // g, sr // g).astype(np.float32), SR
    audio = audio[: int(MAX_SOURCE_SECONDS * sr)]
    if len(audio) < sr:
        raise ValueError("that file has less than a second of audio")
    dest.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(dest), audio, sr, subtype="PCM_16")
    return len(audio) / sr


def prepare_reference(src: Path, dest: Path, trim_start: float = 0.0, length: float = 0.0) -> float:
    audio, sr = decode_audio(src)
    keep = min(MAX_REF_SECONDS, length) if length and length > 0 else MAX_REF_SECONDS
    audio = audio[int(max(0.0, trim_start) * sr):][: int(keep * sr)]
    # drop leading silence: Chatterbox takes its delivery from the opening seconds
    loud = np.flatnonzero(np.abs(audio) > 0.01)
    if loud.size:
        audio = audio[max(0, loud[0] - int(0.05 * sr)):]
    seconds = len(audio) / sr
    if seconds < 3:
        raise ValueError(f"clip is only {seconds:.1f} s after trimming; use at least 5-10 s of clean speech")
    peak = float(np.max(np.abs(audio)))
    if peak > 0:
        audio = audio * (0.9 / peak)
    dest.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(dest), audio, sr, subtype="PCM_16")
    return seconds


def download_link(url: str, out_dir: Path) -> Path:
    """Audio from a YouTube / Twitch clip / VOD link (anything yt-dlp supports), audio-only."""
    import sys
    import yt_dlp

    opts = {"format": "bestaudio[ext=m4a]/bestaudio/best", "outtmpl": str(out_dir / "src.%(ext)s"),
            "quiet": True, "no_warnings": True, "noplaylist": True, "max_filesize": 600_000_000}
    gate = Path(r"Y:\claude\ytgate")  # on the dev PC YouTube traffic goes through ytgate; elsewhere plain yt-dlp
    slot = None
    if gate.exists() and ("youtube" in url or "youtu.be" in url):
        sys.path.insert(0, str(gate))
        import ytgate

        opts.update(ytgate.ydl_opts())
        slot = ytgate.slot()
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if (info.get("duration") or 0) > 6 * 3600:
            raise ValueError("that video is over 6 hours; use a clip or a shorter upload")
        if slot:
            with slot:
                ydl.download([url])
        else:
            ydl.download([url])
    files = sorted(out_dir.glob("src.*"))
    if not files:
        raise ValueError("download failed")
    return files[0]


def parse_time(t) -> float:
    """'1:23:45', '83:10', '95' or 95 -> seconds."""
    if isinstance(t, (int, float)):
        return float(t)
    t = str(t or "").strip()
    if not t:
        return 0.0
    total = 0.0
    for part in t.split(":"):
        total = total * 60 + float(part)
    return total


class Library:
    def __init__(self):
        VOICES.mkdir(exist_ok=True)
        INBOX.mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.voices: dict[str, dict] = {}
        self._importing = False
        self.scan()

    def scan(self) -> None:
        self._import_inbox()
        with self.lock:
            found = {}
            for d in sorted(VOICES.iterdir()):
                if not d.is_dir() or d.name.startswith(("_", ".")) or not (d / "ref.wav").exists():
                    continue
                try:
                    meta = json.loads((d / "voice.json").read_text(encoding="utf-8"))
                except Exception:
                    meta = {}
                found[d.name] = self._normalize(d.name, meta)
            self.voices = found

    def _normalize(self, tag: str, meta: dict) -> dict:
        v = {"tag": tag, "name": meta.get("name") or tag.title(), "enabled": bool(meta.get("enabled", True)),
             "preview_text": meta.get("preview_text") or "", "note": meta.get("note", ""),
             "added": meta.get("added") or time.strftime("%Y-%m-%d"), "public": bool(meta.get("public", True))}
        v.update(clean_settings(meta))
        v["fx"] = clean_fx(meta.get("fx"))
        v["ref_start"] = float(meta.get("ref_start") or 0.0)
        v["ref_length"] = float(meta.get("ref_length") or 0.0)
        v["standin"] = str(meta.get("standin") or "")[:40]        # TTS.Monster voice that reads for it if needed
        v["group"] = str(meta.get("group") or "")[:40]            # free-form folder, e.g. "Sloppy Sleepover"
        v["source_ttsm"] = str(meta.get("source_ttsm") or "")[:40]  # copied from this TTS.Monster voice
        v["edited"] = meta.get("edited") or v["added"]
        return v

    def _import_inbox(self) -> None:
        """Files dropped into voices/_inbox become voices. Decoding happens outside the library lock."""
        if self._importing:
            return
        self._importing = True
        try:
            for f in sorted(INBOX.iterdir()):
                if f.suffix.lower() not in AUDIO_EXT:
                    continue
                tag = make_tag(f.stem)
                if TAG_OK.match(tag) and (VOICES / tag).exists():
                    tag = f"{tag[:28]}_{int(time.time()) % 1000}"
                try:
                    if not TAG_OK.match(tag):
                        raise ValueError("the file name doesn't make a usable tag (use letters/numbers)")
                    self.add(f, tag, f.stem)
                    done = INBOX / "_imported"
                    done.mkdir(exist_ok=True)
                    shutil.move(str(f), str(done / f.name))
                    print(f"Imported voice '{tag}' from {f.name}", flush=True)
                except Exception as exc:
                    failed = INBOX / "_failed"
                    failed.mkdir(exist_ok=True)
                    try:
                        shutil.move(str(f), str(failed / f.name))
                    except Exception:
                        pass
                    print(f"Couldn't import {f.name}: {exc} (moved to voices\\_inbox\\_failed)", flush=True)
        finally:
            self._importing = False

    def _write(self, tag: str, meta: dict) -> None:
        path = VOICES / tag / "voice.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        keep = {k: meta[k] for k in ("name", "enabled", "preview_text", "note", "added", "public", "fx", "ref_start", "ref_length",
                                          "standin", "group", "source_ttsm", "edited", *DEFAULTS) if k in meta}
        path.write_text(json.dumps(keep, indent=1, ensure_ascii=False), encoding="utf-8")

    # ----- queries -----
    def get(self, tag: str) -> dict | None:
        return self.voices.get(tag)

    def ref(self, tag: str) -> Path:
        return VOICES / tag / "ref.wav"

    def preview_path(self, tag: str) -> Path:
        return VOICES / tag / "preview.wav"

    def donation_tags(self) -> set[str]:
        return {t for t, v in self.voices.items() if v["enabled"]}

    def preview_line(self, tag: str) -> str:
        v = self.voices[tag]
        return (v["preview_text"] or PREVIEW_TEXT).replace("{tag}", tag).replace("{name}", v["name"])

    # ----- edits -----
    def add(self, src: Path, tag: str, name: str, trim_start: float = 0.0, length: float = 0.0,
            settings: dict | None = None) -> dict:
        tag = make_tag(tag or name)
        if not TAG_OK.match(tag):
            raise ValueError("tag must be 2-32 letters, numbers or _")
        if (VOICES / tag).exists():
            raise ValueError(f"'{tag}' already exists")
        staging = VOICES / f"_adding-{tag}-{int(time.time() * 1000)}"
        try:
            save_source(src, staging / "source.wav")
            prepare_reference(staging / "source.wav", staging / "ref.wav", trim_start, length)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        with self.lock:
            if (VOICES / tag).exists():
                shutil.rmtree(staging, ignore_errors=True)
                raise ValueError(f"'{tag}' already exists")
            staging.rename(VOICES / tag)
            meta = {"name": name or tag.title(), "enabled": True, "added": time.strftime("%Y-%m-%d"),
                    "ref_start": trim_start, "ref_length": length, **(settings or {})}
            self._write(tag, meta)
            self.scan()
            return self.voices[tag]

    def samples_dir(self, tag: str) -> Path:
        return VOICES / tag / "ttsm"

    def samples(self, tag: str) -> list[dict]:
        """TTS.Monster sample lines a copied voice was made from (for side-by-side comparison)."""
        try:
            return json.loads((self.samples_dir(tag) / "samples.json").read_text(encoding="utf-8"))
        except Exception:
            return []

    def source_path(self, tag: str) -> Path:
        """The full original audio; older voices only have the trimmed ref.wav."""
        p = VOICES / tag / "source.wav"
        return p if p.exists() else self.ref(tag)

    def retrim(self, tag: str, start: float, length: float) -> dict:
        """Pick a different part of the source clip as the voice reference."""
        with self.lock:
            v = self.voices.get(tag)
            if v is None:
                raise KeyError(tag)
            src = self.source_path(tag)
            if src == self.ref(tag):  # no separate source yet: keep the current reference as the source
                shutil.copy2(src, VOICES / tag / "source.wav")
                src = VOICES / tag / "source.wav"
            prepare_reference(src, self.ref(tag), start, length)
            self._write(tag, {**v, "ref_start": start, "ref_length": length})
            self.preview_path(tag).unlink(missing_ok=True)
            self.scan()
            return self.voices[tag]

    def duplicate(self, tag: str, new_tag: str, name: str) -> dict:
        """Same clip, separate settings (e.g. gassy + gassy_echo)."""
        new_tag = make_tag(new_tag or name)
        if not TAG_OK.match(new_tag):
            raise ValueError("tag must be 2-32 letters, numbers or _")
        with self.lock:
            v = self.voices.get(tag)
            if v is None:
                raise KeyError(tag)
            if (VOICES / new_tag).exists():
                raise ValueError(f"'{new_tag}' already exists")
            (VOICES / new_tag).mkdir(parents=True)
            for f in ("ref.wav", "source.wav"):
                if (VOICES / tag / f).exists():
                    shutil.copy2(VOICES / tag / f, VOICES / new_tag / f)
            self._write(new_tag, {**v, "name": name or f"{v['name']} 2", "added": time.strftime("%Y-%m-%d"),
                                  "note": f"copied from {tag}"})
            self.scan()
            return self.voices[new_tag]

    def update(self, tag: str, changes: dict) -> dict:
        with self.lock:
            v = self.voices.get(tag)
            if v is None:
                raise KeyError(tag)
            meta = {**v, **{k: changes[k] for k in changes if k in (*DEFAULTS, "name", "enabled", "preview_text", "note", "public",
                                                                       "fx", "standin", "group")},
                    "edited": time.strftime("%Y-%m-%d %H:%M")}
            if "fx" in changes:
                meta["fx"] = clean_fx({**v["fx"], **(changes["fx"] or {})})
            preview_changed = meta.get("preview_text") != v.get("preview_text") or meta["fx"] != v["fx"] or any(
                float(meta[k]) != float(v[k]) for k in DEFAULTS if k in changes)
            self._write(tag, meta)
            if preview_changed:
                self.preview_path(tag).unlink(missing_ok=True)
            self.scan()
            return self.voices[tag]

    def replace_ref(self, tag: str, src: Path, trim_start: float = 0.0, length: float = 0.0) -> None:
        with self.lock:
            save_source(src, VOICES / tag / "source.wav")
            prepare_reference(VOICES / tag / "source.wav", self.ref(tag), trim_start, length)
            self._write(tag, {**self.voices[tag], "ref_start": trim_start, "ref_length": length})
            self.preview_path(tag).unlink(missing_ok=True)
            self.scan()
            self.preview_path(tag).unlink(missing_ok=True)

    def delete(self, tag: str) -> None:
        with self.lock:
            if tag not in self.voices:
                raise KeyError(tag)
            DELETED.mkdir(exist_ok=True)
            shutil.move(str(VOICES / tag), str(DELETED / f"{tag}-{time.strftime('%Y%m%d-%H%M%S')}"))
            self.scan()
