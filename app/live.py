"""What's queued, playing and done, built from what the hook sees inside TTS.Monster's overlay.

- arrived:   a Streamlabs event reached the overlay (it may or may not pass TTS thresholds)
- requested: the overlay asked for TTS (it's now at the front of its queue)
- started / ended: the audio actually played in OBS (wall-clock times from the overlay page)
"""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
import uuid
from collections import deque

from mixer import TAG_RE, norm_key


def _first(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return None


def parse_raw(raw) -> dict:
    """Donor name/amount from the Streamlabs event TTS.Monster forwards as details.raw."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    if isinstance(raw, list):
        raw = raw[0] if raw else {}
    if not isinstance(raw, dict):
        raw = {}
    msg = raw.get("message")
    if isinstance(msg, list) and msg and isinstance(msg[0], dict):
        raw = {**raw, **msg[0]}
    name = _first(raw, "display_name", "name", "from", "username", "user_name", "userName")
    amount = _first(raw, "formatted_amount", "formattedAmount", "amount", "bits", "months")
    return {"name": str(name)[:40] if name else "", "amount": str(amount)[:20] if amount is not None else ""}


class Live:
    def __init__(self, mixer):
        self.mixer = mixer
        self.items: deque[dict] = deque(maxlen=300)
        self.by_link: dict[str, dict] = {}
        self.lock = threading.RLock()
        self.queue_size = 0
        self.overlays: dict[str, dict] = {}
        self.on_finished = []  # callbacks(item): played to the end or skipped (clips)
        self.on_terminal = []  # callbacks(item): any final state - done, skipped, blocked, failed (history)
        self.on_clip = []      # callbacks(item, url)
        self.version = 0
        self.changed = threading.Condition(self.lock)

    def _terminal(self, item: dict) -> None:
        if item.get("_recorded"):
            return
        item["_recorded"] = True
        for cb in self.on_terminal:
            threading.Thread(target=cb, args=(dict(item),), daemon=True).start()

    def _bump(self) -> None:
        self.version += 1
        self.changed.notify_all()

    def _voices(self, message: str) -> list[str]:
        local = self.mixer.library.donation_tags()
        out = []
        for m in TAG_RE.finditer(message):
            t = m.group(1).lower()
            if t in local:
                out.append(t)
            elif t in self.mixer.ttsm_voices:
                out.append(t)
        return list(dict.fromkeys(out)) or ["default"]

    def _new(self, **kw) -> dict:
        item = {"id": uuid.uuid4().hex[:12], "state": "waiting", "event": "", "name": "", "amount": "", "message": "",
                "voices": [], "local": [], "arrived": time.time(), "requested": None, "started": None, "ended": None,
                "duration": None, "played": None, "end_reason": "", "clip": None}
        item.update(kw)
        self.items.append(item)
        return item

    # ----- hook events -----
    def arrived(self, ev: dict) -> None:
        message = str(ev.get("message") or "")[:2000]
        with self.lock:
            local = sorted(set(self._voices(message)) & self.mixer.library.donation_tags())
            self._new(event=str(ev.get("type", ""))[:20], name=str(ev.get("name", ""))[:40],
                      amount=str(ev.get("amount", ""))[:20], message=message, voices=self._voices(message), local=local)
            self._bump()
        if local:
            self.mixer.prefetch(message)

    def requested(self, message: str, event: str | None, raw, local_job: str | None = None) -> dict:
        info = parse_raw(raw)
        key = norm_key(message)
        with self.lock:
            item = None
            for it in self.items:  # oldest waiting event with the same text
                if it["state"] == "waiting" and time.time() - it["arrived"] < 1800 and (
                        norm_key(it["message"]) == key or (key and key in norm_key(it["message"]))):
                    item = it
                    break
            if item is None:
                item = self._new(message=message)
            item.update(state="generating", requested=time.time(), voices=self._voices(message),
                        local=sorted(set(self._voices(message)) & self.mixer.library.donation_tags()))
            item["event"] = item["event"] or (event or "")
            item["name"] = item["name"] or info["name"]
            item["amount"] = item["amount"] or info["amount"]
            if local_job:
                self.by_link[f"mix/{local_job}"] = item
                item["mix"] = local_job
            self._bump()
            return item

    def got_link(self, item_id: str, link: str) -> None:
        with self.lock:
            for it in self.items:
                if it["id"] == item_id:
                    self.by_link[self._link_key(link)] = it
                    it["link"] = link
                    it["state"] = "ready" if it["state"] == "generating" else it["state"]
                    self._bump()
                    return

    def blocked(self, item_id: str, why: str) -> None:
        with self.lock:
            for it in self.items:
                if it["id"] == item_id:
                    it.update(state="blocked", end_reason=why[:200], ended=time.time())
                    self._terminal(it)
                    self._bump()

    def blocked_mix(self, job_id: str, why: str) -> None:
        with self.lock:
            it = self.by_link.get(f"mix/{job_id}")
            if it:
                it.update(state="blocked", end_reason=why[:200])
                self._terminal(it)
                self._bump()

    def note_mix(self, job_id: str, why: str) -> None:
        with self.lock:
            it = self.by_link.get(f"mix/{job_id}")
            if it:
                it["end_reason"] = why[:200]
                self._bump()

    def failed(self, item_id: str, why: str) -> None:
        with self.lock:
            for it in self.items:
                if it["id"] == item_id and it["state"] in ("generating", "ready"):
                    it.update(state="failed", end_reason=why[:200], ended=time.time())
                    self._terminal(it)
                    self._bump()

    @staticmethod
    def _link_key(link: str) -> str:
        if "/__local/mix/" in link:
            return "mix/" + link.rsplit("/", 1)[-1].split(".")[0]
        return urllib.parse.unquote(link)

    def playback(self, link: str, phase: str, at_ms: float, duration: float | None, played: float | None,
                 reason: str = "") -> None:
        key = self._link_key(link)
        finished = None
        with self.lock:
            item = self.by_link.get(key)
            if item is None:
                return
            at = at_ms / 1000.0
            if item["state"] == "blocked":
                return
            if phase == "start" and item["started"] is None:
                item.update(state="playing", started=at, duration=duration)
            elif phase == "end" and item["ended"] is None and item["started"] is not None:
                item.update(state="done" if reason == "ended" else "skipped", ended=at, end_reason=reason,
                            played=played if played is not None else at - item["started"])
                finished = item
                self._terminal(item)
            self._bump()
        if finished:
            for cb in self.on_finished:
                try:
                    cb(finished)
                except Exception as exc:
                    print("clip callback failed:", exc, flush=True)

    def set_clip(self, item: dict, **clip) -> None:
        with self.lock:
            item["clip"] = {**(item.get("clip") or {}), **clip}
            self._bump()
        if clip.get("url") and clip.get("state") == "posted":
            for cb in self.on_clip:
                cb(item, clip["url"])

    def expire(self) -> None:
        """Arrivals that never became TTS (below thresholds, filtered, alerts without TTS) drop off."""
        with self.lock:
            now = time.time()
            for it in self.items:
                if it["state"] == "waiting" and now - it["arrived"] > 1200:
                    it["state"] = "expired"
                if it["state"] in ("generating", "ready") and it["requested"] and now - it["requested"] > 180:
                    it["state"] = "failed"
                    it["end_reason"] = it["end_reason"] or "never played"
                    self._terminal(it)

    # ----- views -----
    def snapshot(self, show_messages: bool = True) -> dict:
        self.expire()
        with self.lock:
            def view(it):
                v = {k: it[k] for k in ("id", "state", "event", "name", "amount", "voices", "local", "arrived",
                                         "started", "ended", "duration", "played")}
                v["message"] = it["message"] if show_messages else ""
                v["why"] = it.get("end_reason", "")
                c = it.get("clip") or {}
                v["clip"] = c.get("url") if c.get("state") == "posted" or c.get("url") else None
                v["clip_state"] = c.get("state")
                return v
            playing = [view(i) for i in self.items if i["state"] == "playing"]
            nxt = [view(i) for i in self.items if i["state"] in ("generating", "ready")]
            waiting = [view(i) for i in self.items if i["state"] == "waiting" and i["message"]]
            recent = [view(i) for i in reversed(self.items) if i["state"] in ("done", "skipped", "failed", "blocked")][:25]
            return {"version": self.version, "now": time.time(), "queue_size": self.queue_size,
                    "playing": playing, "next": nxt, "waiting": waiting, "recent": recent}
