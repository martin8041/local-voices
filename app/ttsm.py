"""Talking to TTS.Monster the same way its own overlay does (the "overlay URL method").

The overlay URL OBS loads (…/overlay/<userId>/<key>) carries everything the overlay's generateTTS call
needs; the app remembers it (data/config.json, never shown remotely or packaged) when OBS loads the overlay
through Local Voices, or when the URL is pasted into the dashboard converter. Used for:
  - stand-ins: a local part that can't be ready in time is read by a TTS.Monster voice instead
  - copying TTS.Monster voices: sample lines are generated there and cloned locally
Each call uses the streamer's TTS.Monster characters, same as a donation would.

Voice quirks below come from Sloppy Sleepover's TTS.Monster integration (verified by listening on a streamer's
account there): some voices only sound like the stream with a "brian: " prefix, some can't be reached through
the overlay method, some silently drop swears unless they're respelled.
"""
from __future__ import annotations

import io
import os
import re
import threading
import time
import urllib.parse

import httpx
import soundfile as sf

GENERATE = os.environ.get("LV_TTSM_GENERATE", "https://us-central1-tts-monster.cloudfunctions.net/generateTTS")
METADATA = os.environ.get("LV_TTSM_METADATA", "https://wutface.tts.monster/")
AUDIO_HOSTS = ("storage.googleapis.com", "firebasestorage.googleapis.com", "tts.monster")
MESSAGE_LIMIT = 255
PER_MINUTE = 28  # TTS.Monster allows 30 generate calls a minute; stay under it across stand-ins and copies

# Voice quirks (lower-case TTS.Monster voice names)
BRIAN_PREFIX = {"gassy", "gordon", "dagoth"}      # "brian: gassy: …" matches how they sound on stream
OVERLAY_BLOCKED = {"diana", "tate", "megan"}       # not available through the overlay method
SWEAR_FILTERED = {"krabs", "pirate", "rocket"}     # drop swears silently unless respelled


def _unfilter(s: str) -> str:
    s = re.sub(r"fuck", lambda m: "Fhuck" if m.group(0)[0] == "F" else "fhuck", s, flags=re.I)
    s = re.sub(r"shit", lambda m: "Schitt" if m.group(0)[0] == "S" else "schitt", s, flags=re.I)
    return re.sub(r"damn", lambda m: "Dam" if m.group(0)[0] == "D" else "dam", s, flags=re.I)


def _shadow_grams(s: str) -> str:  # Shadow needs a pause after "gram" words
    return re.sub(r"\b(\w*grams?)\b([.,;:!?]*)(?!\s*\(silence\))", r"\1\2 (silence)", s, flags=re.I)


TEXT_FIXES = {
    "gassy": lambda s: re.sub(r"\bgass?\b", "gas", s, flags=re.I),
    "shadow": _shadow_grams,
    **{v: _unfilter for v in SWEAR_FILTERED},
}

# Lines used to sample a TTS.Monster voice for copying: conversational first (the opening seconds set the
# delivery), then excitement, warmth, and a quick instruction. About 330 characters per voice.
SAMPLE_LINES = [
    "Okay chat, I'm going to be honest with you. That was the funniest thing I've seen all week.",
    "Wait, wait, wait. Did you really just do that? Oh my gosh, no way!",
    "Thanks so much for the support, everybody. Seriously, it means a lot to me.",
    "Alright, here's the plan. We grab the loot, we run for the exit, and nobody panics.",
]
OVERLAY_RE = re.compile(r"/overlay/([A-Za-z0-9_-]{6,128})/([A-Za-z0-9_.-]{6,256})")


def parse_overlay(url_or_path: str) -> tuple[str, str] | None:
    m = OVERLAY_RE.search(url_or_path or "")
    return (m.group(1), m.group(2)) if m else None


def voice_message(voice: str | None, text: str) -> str:
    """The request text for one voice, the way it sounds on stream. Colons inside the text become commas so
    TTS.Monster never reads "note: …" as a voice switch."""
    text = re.sub(r"[:：﹕꞉∶]", ",", text)
    if not voice:
        return text[:MESSAGE_LIMIT]
    voice = voice.lower()
    text = TEXT_FIXES.get(voice, lambda s: s)(text)
    prefix = ("brian: " if voice in BRIAN_PREFIX else "") + f"{voice}: "
    return (prefix + text)[:MESSAGE_LIMIT]


class TTSMonster:
    def __init__(self, config):
        self.config = config
        self.http = httpx.Client(timeout=40, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
        self._calls: list[float] = []
        self._rate = threading.Lock()

    @property
    def cfg(self) -> dict:
        return self.config["ttsm"]

    def ready(self) -> bool:
        return bool(self.cfg["user_id"] and self.cfg["key"])

    def remember(self, user_id: str, key: str) -> None:
        if (user_id, key) != (self.cfg["user_id"], self.cfg["key"]):
            self.config.update("ttsm", {"user_id": user_id, "key": key})

    @staticmethod
    def usable(voice: str) -> bool:
        return voice.lower() not in OVERLAY_BLOCKED

    def fetch_voices(self) -> list[str]:
        """Voice names on this account (stock + custom), straight from TTS.Monster. Only names are kept: the
        same response carries account tokens, which are never stored."""
        r = self.http.post(METADATA, json={"userId": self.cfg["user_id"], "apiKey": self.cfg["key"]}, timeout=15)
        j = r.json() if r.status_code == 200 else {}
        m = j.get("message") if isinstance(j, dict) else None
        if not isinstance(m, dict):
            raise RuntimeError(f"TTS.Monster voice list unavailable ({r.status_code})")
        names = [*(m.get("voices") or []), *(m.get("customVoices") or [])]
        out = {str(v if isinstance(v, str) else (v or {}).get("name", "")).strip().lower() for v in names}
        return sorted(n for n in out if re.fullmatch(r"[a-z0-9_]{2,32}", n))

    def _slot(self) -> None:
        while True:
            with self._rate:
                now = time.time()
                self._calls = [t for t in self._calls if now - t < 60]
                if len(self._calls) < PER_MINUTE:
                    self._calls.append(now)
                    return
                wait = 60 - (now - self._calls[0]) + 0.05
            time.sleep(min(wait, 5))

    def generate(self, message: str, timeout: float = 30, attempts: int = 3) -> tuple:
        """(audio float32 mono, sample rate) for `message` (already formatted, e.g. by voice_message)."""
        if not self.ready():
            raise RuntimeError("TTS.Monster isn't linked yet (load the overlay in OBS through Local Voices once)")
        deadline = time.time() + timeout
        last = None
        for attempt in range(attempts):
            if time.time() > deadline - 2:
                break
            try:
                self._slot()
                link = self._link(message, max(3.0, deadline - time.time()))
                return self._download(link, max(3.0, deadline - time.time()))
            except _Permanent as exc:
                raise RuntimeError(str(exc)) from None
            except Exception as exc:  # transient: retry (an expired audio link is simply regenerated)
                last = exc
                time.sleep(min(1.5 * (attempt + 1), max(0.0, deadline - time.time() - 2)))
        raise RuntimeError(f"TTS.Monster didn't answer in time ({last})")

    def _link(self, message: str, timeout: float) -> str:
        body = {"data": {"userId": self.cfg["user_id"], "key": self.cfg["key"], "message": message[:MESSAGE_LIMIT],
                         "ai": True, "details": {"provider": self.cfg.get("provider") or "streamlabs"}}}
        r = self.http.post(GENERATE, json=body, timeout=timeout)
        j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        res = j.get("result") or j.get("data") or {}
        link = res.get("link") or (res.get("data") or {}).get("link") if isinstance(res, dict) else None
        if r.status_code in (400, 401, 402, 403):
            err = j.get("error")
            err = err.get("message") if isinstance(err, dict) else err
            raise _Permanent(f"TTS.Monster refused ({r.status_code}): {err or 'check the overlay link / credits'}")
        if r.status_code != 200 or not link:
            raise RuntimeError(f"no audio link ({r.status_code})")
        return link

    def _download(self, link: str, timeout: float) -> tuple:
        u = urllib.parse.urlparse(link)
        host = u.hostname or ""
        local_test = os.environ.get("LV_SELFTEST") == "1" and host == "127.0.0.1"
        if not local_test and (u.scheme != "https" or not (host in AUDIO_HOSTS or host.endswith(".tts.monster"))):
            raise _Permanent(f"unexpected audio host {host}")
        a = self.http.get(link, timeout=timeout)
        a.raise_for_status()
        audio, sr = sf.read(io.BytesIO(a.content), dtype="float32", always_2d=True)
        return audio.mean(axis=1), sr


class _Permanent(Exception):
    """Errors retrying won't fix (bad key, out of credits, refused voice)."""
