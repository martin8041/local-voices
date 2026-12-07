"""Splits a donation into TTS.Monster parts and local-voice parts, and stitches the result.

"gordon: hi gassy: hello (fart) there" with local voice gassy ->
  [TTS.Monster "gordon: hi"] + [local gassy "hello"] + [sound fart] + [local gassy "there"]
TTS.Monster parts go to TTS.Monster unchanged (same request, narrowed message). Local parts are
generated on this PC, ideally before the overlay even asks (prefetch from the Streamlabs event).
"""
from __future__ import annotations

import io
import os
import re
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import Future
from pathlib import Path

import httpx
import numpy as np
import soundfile as sf

from engine import ROOT
import fx
from gpu import GpuQueue, PRIO_DONATION

TAG_RE = re.compile(r"(?:(?<=\s)|^)([A-Za-z0-9_]{2,32})\s*:")
SOUND_RE = re.compile(r"\(([a-z0-9_-]{2,24})\)", re.I)
GAP_SECONDS = 0.18
# The model starts speaking ~30 ms in. Players that take a moment to start (Bluetooth headphones waking up,
# an OBS browser source starting a sound) swallow that first syllable ("Okay" -> "kay"), so every clip gets
# a short silent lead-in.
LEAD_SECONDS = 0.25


def with_lead(audio: np.ndarray, sr: int) -> np.ndarray:
    return np.concatenate([np.zeros(int(LEAD_SECONDS * sr), dtype=np.float32), audio.astype(np.float32)])
MIX_WAIT_SECONDS = 52  # the overlay gives up if playback hasn't started 60 s after the request
AUDIO_HOSTS = ("storage.googleapis.com", "firebasestorage.googleapis.com", "tts.monster")
SOUNDS_DIR = ROOT / "data" / "sounds"


SEGMENT_LIMIT = 256  # TTS.Monster: each voice part, tag included ("gassy: ..."), is cut at 256 characters
MAX_SOUNDS = 10      # TTS.Monster plays at most 10 sound effects per message


def _clip_text(tag: str, text: str) -> str:
    room = SEGMENT_LIMIT - len(tag) - 2
    if len(text) <= room:
        return text
    cut = text.rfind(" ", 0, room + 1)
    return text[: cut if cut > room * 0.6 else room].rstrip()


def plan_message(message: str, local_tags: set[str], ttsm_voices: set[str], is_sound=None,
                 custom_sounds: set[str] | None = None) -> list[dict] | None:
    """Ordered parts, or None when nothing in the message needs Local Voices (no local voice, no custom sound).

    Custom sounds ("(airhorn)") inside TTS.Monster text split it: "gordon: hi (airhorn) bye" becomes
    [gordon: hi] [sound airhorn] [gordon: bye], so the voice carries on after the sound.

    "word:" starts a new part when word is a local tag or a TTS.Monster voice. Before the overlay
    has reported TTS.Monster's voice list, any "word:" after a local part ends it, so a local voice
    never swallows "dagoth: ...". Local tags win over a TTS.Monster voice with the same name.
    Each local part is cut to 256 characters including its tag (viewers continue with another
    "gassy:"), and sound effects past the 10th in the whole message are dropped.
    """
    pieces: list[tuple[str | None, str]] = []
    current, pos = None, 0
    for m in TAG_RE.finditer(message):
        tag = m.group(1).lower()
        if not (tag in local_tags or tag in ttsm_voices or (not ttsm_voices and current in local_tags)):
            continue
        pieces.append((current, message[pos:m.start()]))
        current, pos = tag, m.end()
    pieces.append((current, message[pos:]))

    sounds_left = MAX_SOUNDS

    def budget_sounds(text: str) -> str:
        nonlocal sounds_left

        def keep(m):
            nonlocal sounds_left
            if is_sound is None or not is_sound(m.group(1)):
                return m.group(0)
            if sounds_left > 0:
                sounds_left -= 1
                return m.group(0)
            return ""
        return re.sub(r"\s{2,}", " ", SOUND_RE.sub(keep, text)).strip()

    parts: list[dict] = []
    for tag, text in pieces:
        text = text.strip()
        if not text:
            continue
        if tag in local_tags:
            text = budget_sounds(_clip_text(tag, text))
            if text:
                parts.append({"kind": "local", "tag": tag, "text": text})
            continue
        piece = budget_sounds(text)
        if not piece:
            continue
        customs = custom_sounds or set()
        pos2 = 0
        segments = []
        for m in SOUND_RE.finditer(piece):
            if m.group(1).lower() in customs:
                segments.append(("text", piece[pos2:m.start()]))
                segments.append(("sound", m.group(1).lower()))
                pos2 = m.end()
        segments.append(("text", piece[pos2:]))
        for kind, value in segments:
            if kind == "sound":
                parts.append({"kind": "sound", "name": value})
                continue
            value = value.strip()
            if not re.search(r"[A-Za-z0-9(]", value):
                continue
            chunk = f"{tag}: {value}" if tag else value
            if parts and parts[-1]["kind"] == "ttsm":
                parts[-1]["message"] += " " + chunk
            else:
                parts.append({"kind": "ttsm", "message": chunk})
    if not any(p["kind"] in ("local", "sound") for p in parts):
        return None
    for i, p in enumerate(parts):
        p["index"] = i
    return parts


def norm_key(text: str) -> str:
    return " ".join(text.lower().split())


def to_rate(audio: np.ndarray, sr: int, target: int) -> np.ndarray:
    if sr == target or not audio.size:
        return audio.astype(np.float32)
    from scipy.signal import resample_poly
    from math import gcd

    g = gcd(sr, target)
    return resample_poly(audio, target // g, sr // g).astype(np.float32)


def level(audio: np.ndarray, target_rms: float = 0.1) -> np.ndarray:
    """Even out loudness between TTS.Monster and local parts (about -20 dBFS RMS, peak-limited)."""
    rms = float(np.sqrt(np.mean(audio ** 2))) if audio.size else 0.0
    if rms < 1e-5:
        return audio
    out = audio * min(4.0, max(0.25, target_rms / rms))
    peak = float(np.max(np.abs(out)))
    return out * (0.98 / peak) if peak > 0.98 else out


def wav_bytes(audio: np.ndarray, sr: int) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, audio, sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


class Blocked(Exception):
    """A local part tripped the slur filter (text or listen-back); the whole TTS is dropped."""


# Never give up on a donation. Timeline after the overlay asks for it (its watchdog allows ~60 s):
#   0 s   local parts are generating (usually already since the donation arrived: prefetch)
#   any   a local part fails (out of memory, crash): its stand-in starts right away
#   36 s  any local part still not ready: its stand-in starts (TTS.Monster takes ~2-8 s)
#   52 s  hard stop: whatever is ready plays, local or stand-in, whichever finished first
# If the GPU is so far behind that a part can't make 36 s, stand-ins start immediately as insurance (the
# local take still wins if it finishes first).
STANDIN_AT = 36
INSURE_OVER = 40  # predicted seconds of GPU work that triggers insurance stand-ins


class Mixer:
    def __init__(self, engine, library, gpu: GpuQueue, moderation=None, behavior: dict | None = None):
        self.engine, self.library, self.gpu = engine, library, gpu
        self.moderation = moderation
        self.pron = None  # Pronunciations, set by the server
        self.ttsm = None  # TTSMonster client, set by the server (stand-ins)
        self.sfx = None   # SoundLibrary (custom sound effects), set by the server
        self.behavior = behavior if behavior is not None else {"fallback": "default_voice"}
        self.pending_chars = 0  # local text queued on the GPU (for wait predictions)
        self.http = httpx.Client(timeout=15, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
        self.jobs: dict[str, dict] = {}
        self.prefetched: dict[str, tuple[float, Future]] = {}  # (tag, text) key -> future audio
        self.ttsm_voices: set[str] = set()
        self.ttsm_info: dict | None = None  # minimums + sound effect names from TTS.Monster's overlay config
        self.lock = threading.RLock()  # re-entrant: prefetch() holds it while _submit() counts queued text
        SOUNDS_DIR.mkdir(parents=True, exist_ok=True)

    # ----- local audio (speech + "(fart)" style sound cues) -----
    def custom_names(self) -> set[str]:
        return self.sfx.names() if self.sfx is not None else set()

    def is_sound(self, name: str) -> bool:
        """Never blocks: a cached file, or a name on TTS.Monster's own list. Unknown names are looked up in the
        background (so they count from the next message on)."""
        name = name.lower()
        if name in self.custom_names() or (SOUNDS_DIR / f"{name}.wav").exists():
            return True
        if name in set((self.ttsm_info or {}).get("sounds") or []):
            threading.Thread(target=self.sound, args=(name,), daemon=True).start()
            return True
        miss = SOUNDS_DIR / f"{name}.missing"
        if not (miss.exists() and time.time() - miss.stat().st_mtime < 86400):
            threading.Thread(target=self.sound, args=(name,), daemon=True).start()
        return False
    def sound(self, name: str) -> np.ndarray | None:
        """A custom sound, else TTS.Monster's public soundbite (cached); None if neither exists."""
        name = name.lower()
        if self.sfx is not None:
            custom = self.sfx.audio(name, self.engine.sample_rate)
            if custom is not None:
                return custom
        path = SOUNDS_DIR / f"{name}.wav"
        miss = SOUNDS_DIR / f"{name}.missing"
        if miss.exists() and time.time() - miss.stat().st_mtime < 86400:
            return None
        if not path.exists():
            try:
                r = self.http.get(f"https://tts.monster/static/sounds/soundbites/{urllib.parse.quote(name)}.wav")
                if r.status_code != 200 or not r.content.startswith(b"RIFF"):
                    miss.touch()
                    return None
                tmp = path.with_suffix(".part")
                tmp.write_bytes(r.content)
                tmp.replace(path)
            except Exception:
                return None
        audio, sr = sf.read(str(path), dtype="float32", always_2d=True)
        return to_rate(audio.mean(axis=1), sr, self.engine.sample_rate)

    def _local_audio(self, tag: str, text: str, voice: dict | None = None, seed: int | None = None) -> np.ndarray:
        """Speech (with the voice's effects) and sound cues for one local part, already levelled."""
        voice = voice or self.library.get(tag)
        if voice is None:
            raise RuntimeError(f"voice '{tag}' no longer exists")
        sr = self.engine.sample_rate
        out, pos = [], 0
        segments = []
        for m in SOUND_RE.finditer(text):
            segments.append(("speech", text[pos:m.start()]))
            segments.append(("sound", m.group(1)))
            pos = m.end()
        segments.append(("speech", text[pos:]))
        for kind, value in segments:
            if kind == "sound":
                clip = self.sound(value)
                if clip is not None:
                    out.append(clip)
                    continue
                value = f"({value})"  # not a known sound: say it
            value = value.strip(" ,")
            if self.pron is not None:
                value = self.pron.apply(value)
            if re.search(r"[A-Za-z0-9]", value):
                speech = self.engine.generate(value, self.library.ref(tag), voice, seed=seed)
                if self.moderation is not None:
                    hit = self.moderation.check_audio(speech, sr)
                    if hit:
                        raise Blocked(hit)
                out.append(fx.apply(level(speech), sr, voice.get("fx")))
        if not out:
            return np.zeros(int(0.2 * sr), dtype=np.float32)
        gap = np.zeros(int(0.08 * sr), dtype=np.float32)
        joined = []
        for a in out:
            if joined:
                joined.append(gap)
            joined.append(a)
        return np.concatenate(joined)

    def local_future(self, tag: str, text: str, prio: int = PRIO_DONATION) -> Future:
        key = f"{tag}|{norm_key(text)}"
        with self.lock:
            hit = self.prefetched.get(key)
            if hit and not (hit[1].done() and hit[1].exception()):
                self.prefetched.pop(key)  # each prefetch is used once (same text twice = two takes)
                return hit[1]
        return self._submit(prio, tag, text)

    def _submit(self, prio: int, tag: str, text: str) -> Future:
        n = len(text)
        with self.lock:
            self.pending_chars += n

        def run():
            try:
                return self._local_audio(tag, text)
            finally:
                with self.lock:
                    self.pending_chars = max(0, self.pending_chars - n)
        return self.gpu.submit(prio, run, label=f"donation {tag}")

    def text_block(self, parts: list[dict]) -> str | None:
        if self.moderation is None:
            return None
        for p in parts:
            if p["kind"] == "local":
                hit = self.moderation.check_text(p["text"])
                if hit:
                    return hit
        # the whole message read straight through, tags removed: catches a word split across voices,
        # e.g. "gassy: nig guptill: ger" or "gassy: knee gordon: grow"
        spoken = " ".join(p["text"] if p["kind"] == "local" else TAG_RE.sub(" ", p["message"]) for p in parts
                          if p["kind"] != "sound")
        hit = self.moderation.check_text(spoken)
        if hit is None and self.pron is not None:  # and what the voice will actually say after respelling
            hit = self.moderation.check_text(self.pron.apply(spoken))
        return hit

    def standin_message(self, part: dict) -> str:
        """What TTS.Monster reads for a local part: in the voice's chosen stand-in voice (formatted the way that
        voice sounds on stream), else TTS.Monster's default voice."""
        from ttsm import voice_message, TTSMonster

        v = self.library.get(part["tag"]) or {}
        standin = (v.get("standin") or "").lower()
        ok = standin and standin in self.ttsm_voices and TTSMonster.usable(standin)
        return voice_message(standin if ok else None, part["text"])

    def fallback_message(self, parts: list[dict]) -> str:
        """The whole donation for TTS.Monster: local parts in their stand-in voices (or its default voice)."""
        customs = self.custom_names()
        drop = lambda t: SOUND_RE.sub(lambda m: "" if m.group(1).lower() in customs else m.group(0), t)
        return " ".join(drop(self.standin_message(p)) if p["kind"] == "local" else p["message"]
                        for p in parts if p["kind"] != "sound").strip()

    def prefetch(self, message: str) -> int:
        """Start local parts as soon as a donation arrives, so they're ready when it's its turn."""
        self.resolve_sounds(message)
        parts = plan_message(message, self.library.donation_tags(), self.ttsm_voices, self.is_sound, self.custom_names()) or []
        if not self.engine.healthy() or self.text_block(parts):
            return 0
        n = 0
        with self.lock:
            now = time.time()
            for k in [k for k, (t, _) in self.prefetched.items() if now - t > 900]:
                self.prefetched.pop(k)
            for p in parts:
                if p["kind"] == "local":
                    key = f"{p['tag']}|{norm_key(p['text'])}"
                    if key not in self.prefetched:
                        self.prefetched[key] = (now, self._submit(PRIO_DONATION + 1, p["tag"], p["text"]))
                        n += 1
        return n

    # ----- mix jobs (one per donation the overlay plays) -----
    def resolve_sounds(self, message: str, timeout: float = 2.0) -> None:
        """Before planning a message with a local voice, look up any "(word)" not seen before on TTS.Monster's
        site (in parallel, at most ~2 s), so a sound's very first use plays as a sound instead of being read out."""
        lower = message.lower()
        if not any(re.search(rf"(?:^|\s){re.escape(t)}\s*:", lower) for t in self.library.donation_tags()):
            return
        unknown = []
        for m in SOUND_RE.finditer(message):
            n = m.group(1).lower()
            miss = SOUNDS_DIR / f"{n}.missing"
            if n in self.custom_names() or (SOUNDS_DIR / f"{n}.wav").exists() or \
                    (miss.exists() and time.time() - miss.stat().st_mtime < 86400):
                continue
            unknown.append(n)
        threads = [threading.Thread(target=self.sound, args=(n,), daemon=True) for n in dict.fromkeys(unknown)][:10]
        for t in threads:
            t.start()
        end = time.time() + timeout
        for t in threads:
            t.join(max(0.0, end - time.time()))

    def start(self, message: str) -> dict | None:
        """None: nothing local, pass through. {"blocked": why}: drop it. {"fallback": text}: send this text to
        TTS.Monster instead (GPU down or too far behind). Otherwise a mix job."""
        self.resolve_sounds(message)
        parts = plan_message(message, self.library.donation_tags(), self.ttsm_voices, self.is_sound, self.custom_names())
        if parts is None:
            return None
        hit = self.text_block(parts)
        if hit:
            return {"blocked": hit}
        if not self.engine.healthy() and any(p["kind"] == "local" for p in parts):
            return self._fallback(parts, f"voice model {self.engine.status}")
        with self.lock:
            started = set(self.prefetched)  # queued/running prefetches are already inside pending_chars
            queued = self.pending_chars
        new = sum(len(p["text"]) for p in parts if p["kind"] == "local" and f"{p['tag']}|{norm_key(p['text'])}" not in started)
        local_parts = sum(1 for p in parts if p["kind"] == "local")
        wait = self.engine.predict_seconds(new + queued) + 1.0 * local_parts if (new or queued) else 0
        job = {"id": uuid.uuid4().hex, "created": time.time(), "message": message, "parts": parts,
               "futures": {}, "errors": {}, "final": None, "lock": threading.Lock(), "seconds": None,
               "standins": {}, "used_standin": [], "predicted": wait}
        for p in parts:
            if p["kind"] == "local":
                f = self.local_future(p["tag"], p["text"])
            else:
                f = Future()
                if p["kind"] == "sound":
                    clip = self.sound(p["name"])
                    if clip is not None:
                        f.set_result(clip)
                    else:
                        f.set_exception(RuntimeError(f"sound {p['name']} missing"))
            job["futures"][p["index"]] = f
        with self.lock:
            self.jobs[job["id"]] = job
            for jid in [j for j, v in self.jobs.items() if time.time() - v["created"] > 1800]:
                self.jobs.pop(jid)
        threading.Thread(target=self._supervise, args=(job,), daemon=True).start()
        return job

    # ----- stand-ins: make sure every donation plays -----
    def standins_allowed(self) -> bool:
        return self.behavior.get("fallback") != "skip" and self.ttsm is not None and self.ttsm.ready()

    def _start_standin(self, job: dict, i: int, why: str) -> None:
        if i in job["standins"] or not self.standins_allowed():
            return
        part = job["parts"][i]
        msg = self.standin_message(part)
        f: Future = Future()
        job["standins"][i] = f
        print(f"Stand-in for {part['tag']}: ({why}) TTS.Monster reads {msg[:60]!r}", flush=True)

        def run():
            try:
                audio, sr = self.ttsm.generate(msg, timeout=max(5.0, job["created"] + MIX_WAIT_SECONDS - time.time() - 2))
                f.set_result(to_rate(audio, sr, self.engine.sample_rate))
            except Exception as exc:
                f.set_exception(exc)
        threading.Thread(target=run, daemon=True).start()

    def _supervise(self, job: dict) -> None:
        if not self.standins_allowed():
            return
        local = [i for i, p in enumerate(job["parts"]) if p["kind"] == "local"]
        if job["predicted"] > INSURE_OVER:  # GPU far behind: insure now, local still wins if it's first
            for i in local:
                if not job["futures"][i].done():
                    self._start_standin(job, i, f"GPU ~{job['predicted']:.0f} s behind")
        cutoff = job["created"] + STANDIN_AT
        while time.time() < job["created"] + MIX_WAIT_SECONDS and job["final"] is None:
            for i in local:
                f = job["futures"][i]
                if i in job["standins"]:
                    continue
                if f.done():
                    exc = f.exception() if not f.cancelled() else RuntimeError("cancelled")
                    if exc is not None and not isinstance(exc, Blocked):
                        self._start_standin(job, i, f"local voice failed: {exc}")
                elif time.time() >= cutoff:
                    self._start_standin(job, i, "local voice running late")
            if all(job["futures"][i].done() or i in job["standins"] for i in local):
                if all(job["futures"][i].done() for i in local) or time.time() >= cutoff:
                    return
            time.sleep(0.25)

    def _fallback(self, parts: list[dict], why: str) -> dict:
        print(f"Local voices unavailable ({why}); using fallback '{self.behavior.get('fallback')}'", flush=True)
        if self.behavior.get("fallback") == "skip":
            return {"blocked": f"skipped: {why}"}
        return {"fallback": self.fallback_message(parts), "why": why}

    def ttsm_part(self, job: dict, index: int, link: str | None, error: str | None) -> None:
        f = job["futures"].get(index)
        if f is None or f.done() or job["parts"][index]["kind"] != "ttsm":
            return
        try:
            if error or not link:
                raise RuntimeError(error or "no link")
            u = urllib.parse.urlparse(link)
            host = u.hostname or ""
            selftest = os.environ.get("LV_SELFTEST") == "1" and "/__local/selftest/" in link and link.startswith("http://127.0.0.1:")
            if not selftest and (u.scheme != "https" or not (host in AUDIO_HOSTS or host.endswith(".tts.monster"))):
                raise ValueError(f"unexpected audio host {host}")
            r = self.http.get(link)
            r.raise_for_status()
            if len(r.content) > 10_000_000:
                raise ValueError("audio too large")
            audio, sr = sf.read(io.BytesIO(r.content), dtype="float32", always_2d=True)
            f.set_result(to_rate(audio.mean(axis=1), sr, self.engine.sample_rate))
        except Exception as exc:
            f.set_exception(exc)

    def render(self, job: dict) -> bytes:
        with job["lock"]:
            if job["final"] is not None:
                return job["final"]
            sr = self.engine.sample_rate
            gap = np.zeros(int(GAP_SECONDS * sr), dtype=np.float32)
            deadline = job["created"] + MIX_WAIT_SECONDS
            pieces = []
            for i in sorted(job["futures"]):
                f = job["futures"][i]
                audio = None
                is_local = job["parts"][i]["kind"] == "local"
                while True:  # local take or stand-in, whichever is ready first (local preferred)
                    local_err = None
                    if f.done():
                        local_err = RuntimeError("cancelled") if f.cancelled() else f.exception()
                        if local_err is None:
                            audio = f.result()
                            break
                        if isinstance(local_err, Blocked):
                            job["blocked"] = str(local_err)
                            break
                    sf_ = job["standins"].get(i)
                    if sf_ is not None and sf_.done() and sf_.exception() is None:
                        audio = level(sf_.result())
                        job["used_standin"].append(job["parts"][i].get("tag"))
                        break
                    if time.time() >= deadline:
                        break
                    # can anything still arrive? a running local take, a running stand-in, or one about to start
                    standin_coming = (sf_ is not None and not sf_.done()) or \
                        (sf_ is None and is_local and self.standins_allowed())
                    if local_err is not None and not standin_coming:
                        break
                    time.sleep(0.05)
                if job.get("blocked"):
                    break
                if audio is None:
                    if not f.done():
                        f.cancel()  # still queued: don't spend the GPU on audio nobody will hear
                    err = f.exception() if f.done() and not f.cancelled() else None
                    job["errors"][i] = f"{type(err).__name__}: {err}" if err else "timed out"
                    continue
                if pieces:
                    pieces.append(gap)
                pieces.append(level(audio) if job["parts"][i]["kind"] == "ttsm" else audio)
            if job.get("blocked"):
                pieces = []  # the listen-back check heard a slur: nothing from this donation plays
                print(f"Blocked a TTS after listening back: {job['blocked']}", flush=True)
            mix = with_lead(np.concatenate(pieces), sr) if pieces else np.zeros(int(0.3 * sr), dtype=np.float32)
            job["seconds"] = round(len(mix) / sr, 2)
            job["final"] = wav_bytes(mix, sr)
            return job["final"]
