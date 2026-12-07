"""TTS history: every TTS that went through the overlay (played, skipped, blocked or failed), with its audio.

data/history/index.jsonl  one line per TTS (+ small "patch" lines when a clip link arrives later)
data/history/<day>/<id>.mp3  what actually played (local mixes, and TTS.Monster's own audio)
Everything older than the retention setting (default 7 days; 0 = keep forever) is deleted automatically.
"""
from __future__ import annotations

import datetime
import io
import json
import shutil
import threading
import time
from pathlib import Path

import httpx
import numpy as np
import soundfile as sf

from engine import ROOT

DIR = ROOT / "data" / "history"
INDEX = DIR / "index.jsonl"
AUDIO_HOSTS = ("storage.googleapis.com", "firebasestorage.googleapis.com", "tts.monster")


def _mp3(audio: np.ndarray, sr: int) -> bytes:
    import av

    buf = io.BytesIO()
    with av.open(buf, "w", format="mp3") as box:
        st = box.add_stream("libmp3lame", rate=sr)
        st.bit_rate = 96_000
        st.layout = "mono"
        for i in range(0, len(audio), 1152):
            fr = av.AudioFrame.from_ndarray(audio[i:i + 1152].reshape(1, -1).astype(np.float32), format="flt", layout="mono")
            fr.sample_rate = sr
            fr.pts = i
            for pkt in st.encode(fr):
                box.mux(pkt)
        for pkt in st.encode(None):
            box.mux(pkt)
    return buf.getvalue()


class History:
    def __init__(self, config):
        self.config = config
        self.lock = threading.Lock()
        self.http = httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
        DIR.mkdir(parents=True, exist_ok=True)

    @property
    def days(self) -> float:
        return float(self.config["history"]["days"])

    def _append(self, row: dict) -> None:
        with self.lock, INDEX.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def record(self, item: dict, wav_bytes: bytes | None = None, link: str | None = None) -> None:
        """Save one finished TTS. The audio is encoded in the background so playback is never held up."""
        threading.Thread(target=self._record, args=(dict(item), wav_bytes, link), daemon=True).start()

    def _record(self, item: dict, wav_bytes: bytes | None, link: str | None) -> None:
        at = item.get("started") or item.get("requested") or item.get("arrived") or time.time()
        day = datetime.datetime.fromtimestamp(at).strftime("%Y-%m-%d")
        rel = None
        if self.config["history"]["audio"] and item.get("state") in ("done", "skipped"):
            try:
                if wav_bytes is None and link:
                    import urllib.parse

                    host = urllib.parse.urlparse(link).hostname or ""
                    if host in AUDIO_HOSTS or host.endswith(".tts.monster") or host == "127.0.0.1":
                        r = self.http.get(link)
                        r.raise_for_status()
                        wav_bytes = r.content
                if wav_bytes:
                    audio, sr = sf.read(io.BytesIO(wav_bytes), dtype="float32", always_2d=True)
                    (DIR / day).mkdir(exist_ok=True)
                    rel = f"{day}/{item['id']}.mp3"
                    (DIR / rel).write_bytes(_mp3(audio.mean(axis=1), sr))
            except Exception as exc:
                print("history: couldn't save audio:", exc, flush=True)
        clip = item.get("clip") or {}
        self._append({"id": item["id"], "at": round(at, 1), "name": item.get("name", ""), "amount": item.get("amount", ""),
                      "event": item.get("event", ""), "message": item.get("message", ""), "voices": item.get("voices", []),
                      "state": item.get("state", ""), "why": item.get("end_reason", ""),
                      "played": item.get("played"), "audio": rel, "clip": clip.get("url")})

    def set_clip(self, item_id: str, url: str) -> None:
        self._append({"patch": item_id, "clip": url})

    def rows(self) -> list[dict]:
        rows, patches = {}, {}
        try:
            with self.lock:
                lines = INDEX.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        for line in lines:
            try:
                r = json.loads(line)
            except Exception:
                continue
            if "patch" in r:
                patches.setdefault(r["patch"], {}).update({k: v for k, v in r.items() if k != "patch"})
            else:
                rows[r["id"]] = r
        for i, p in patches.items():
            if i in rows:
                rows[i].update(p)
        return sorted(rows.values(), key=lambda r: r["at"], reverse=True)

    def query(self, q: str = "", offset: int = 0, limit: int = 50, state: str = "") -> dict:
        q = q.lower().strip()
        rows = [r for r in self.rows() if (not q or q in (r["name"] + " " + r["message"] + " " + " ".join(r["voices"])).lower())
                and (not state or r["state"] == state)]
        return {"total": len(rows), "rows": rows[offset: offset + limit], "days": self.days,
                "bytes": sum(f.stat().st_size for f in DIR.rglob("*.mp3"))}

    def purge(self) -> int:
        """Delete everything older than the retention setting. Returns how many TTS were removed."""
        if self.days <= 0:
            return 0
        cutoff = time.time() - self.days * 86400
        keep, removed = [], 0
        with self.lock:
            try:
                lines = INDEX.read_text(encoding="utf-8").splitlines()
            except FileNotFoundError:
                lines = []
            old_ids = set()
            for line in lines:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if "patch" not in r and r.get("at", 0) < cutoff:
                    old_ids.add(r["id"])
            for line in lines:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if (r.get("id") or r.get("patch")) in old_ids:
                    removed += "patch" not in r
                    continue
                keep.append(line)
            tmp = INDEX.with_suffix(".tmp")
            tmp.write_text("".join(l + "\n" for l in keep), encoding="utf-8")
            tmp.replace(INDEX)
        cutoff_day = datetime.datetime.fromtimestamp(cutoff).strftime("%Y-%m-%d")
        for d in DIR.iterdir():
            if d.is_dir() and d.name < cutoff_day:
                shutil.rmtree(d, ignore_errors=True)
            elif d.is_dir() and d.name == cutoff_day:
                for f in d.glob("*.mp3"):
                    if f.stat().st_mtime < cutoff:
                        f.unlink(missing_ok=True)
        return removed

    def clear(self) -> None:
        with self.lock:
            for d in DIR.iterdir():
                if d.is_dir():
                    shutil.rmtree(d, ignore_errors=True)
            INDEX.unlink(missing_ok=True)
