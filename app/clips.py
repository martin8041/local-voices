"""Auto-clip every TTS on Twitch, timed off when it actually played, and post it to Discord.

Window: from `lead` s before the audio started to `tail` s after it ended (5-60 s, Twitch's limits).
- VOD mode (precise): once the moment is in the live VOD, Create Clip From VOD with
  vod_offset = end of the window measured from stream start. Needs VODs on (Past Broadcasts).
- Live mode (fallback): Create Clip with that duration, called right as the window ends.
Login is Twitch's Device Code flow (enter a code at twitch.tv/activate); no client secret.
"""
from __future__ import annotations

import datetime
import math
import re
import threading
import time

import httpx

SCOPES = "clips:edit channel:manage:clips"
HELIX = "https://api.twitch.tv/helix"


def iso_ts(s: str) -> float:
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


class Clipper:
    def __init__(self, config, live):
        self.config, self.live = config, live
        self.http = httpx.Client(timeout=15)
        self.device: dict | None = None
        self.stream: dict | None = None
        self.stream_checked = 0.0
        self.log: list[dict] = []
        self.lock = threading.Lock()
        live.on_finished.append(self.finished)

    def note(self, msg: str, level: str = "info") -> None:
        print(f"[clips] {msg}", flush=True)
        self.log = ([{"at": time.time(), "level": level, "msg": msg}] + self.log)[:50]

    # ----- auth -----
    @property
    def tw(self) -> dict:
        return self.config["twitch"]

    def connect_start(self) -> dict:
        cid = self.tw["client_id"]
        if not cid:
            raise RuntimeError("Add a Twitch Client ID first")
        r = self.http.post("https://id.twitch.tv/oauth2/device", data={"client_id": cid, "scopes": SCOPES})
        r.raise_for_status()
        d = r.json()
        self.device = {"user_code": d["user_code"], "uri": d["verification_uri"], "expires": time.time() + d["expires_in"],
                       "state": "waiting"}
        threading.Thread(target=self._poll_device, args=(d["device_code"], d.get("interval", 5)), daemon=True).start()
        return self.device

    def _poll_device(self, device_code: str, interval: int) -> None:
        while self.device and time.time() < self.device["expires"]:
            time.sleep(interval)
            r = self.http.post("https://id.twitch.tv/oauth2/token", data={
                "client_id": self.tw["client_id"], "scopes": SCOPES, "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
            if r.status_code == 200:
                self._store_token(r.json())
                me = self.helix("GET", "/users").json()["data"][0]
                self.config.update("twitch", {"user_id": me["id"], "login": me["login"]})
                if not self.tw["broadcaster_login"]:
                    self.config.update("twitch", {"broadcaster_login": me["login"], "broadcaster_id": me["id"]})
                self.device = {"state": "done"}
                self.note(f"Connected to Twitch as {me['login']}")
                return
            msg = (r.json() or {}).get("message", "")
            if msg not in ("authorization_pending", "slow_down"):
                self.device = {"state": "failed", "error": msg}
                return
        if self.device and self.device.get("state") == "waiting":
            self.device = {"state": "failed", "error": "code expired"}

    def _store_token(self, tok: dict) -> None:
        self.config.update("twitch", {"access_token": tok["access_token"], "refresh_token": tok.get("refresh_token", ""),
                                      "expires_at": float(time.time() + tok.get("expires_in", 3600) - 120)})

    def _refresh(self, stale_token: str | None = None) -> None:
        with self.lock:
            if stale_token is not None and self.tw["access_token"] != stale_token:
                return  # another thread already refreshed while we waited
            if stale_token is None and self.tw["expires_at"] and time.time() < self.tw["expires_at"]:
                return
            r = self.http.post("https://id.twitch.tv/oauth2/token", data={
                "client_id": self.tw["client_id"], "grant_type": "refresh_token", "refresh_token": self.tw["refresh_token"]})
            if r.status_code != 200:
                self.config.update("twitch", {"access_token": "", "refresh_token": ""})
                self.note("Twitch login expired; connect again in the dashboard", "error")
                raise RuntimeError("Twitch login expired")
            self._store_token(r.json())

    def disconnect(self) -> None:
        self.config.update("twitch", {"access_token": "", "refresh_token": "", "user_id": "", "login": ""})

    def connected(self) -> bool:
        return bool(self.tw["access_token"] and self.tw["client_id"])

    def helix(self, method: str, path: str, **kw) -> httpx.Response:
        if self.tw["expires_at"] and time.time() > self.tw["expires_at"] and self.tw["refresh_token"]:
            self._refresh()
        for attempt in (0, 1):
            used = self.tw["access_token"]
            r = self.http.request(method, HELIX + path, headers={
                "Client-Id": self.tw["client_id"], "Authorization": f"Bearer {self.tw['access_token']}"}, **kw)
            if r.status_code == 401 and attempt == 0 and self.tw["refresh_token"]:
                self._refresh(stale_token=used)
                continue
            return r
        return r

    def broadcaster_id(self) -> str:
        t = self.tw
        if t["broadcaster_id"] and t["broadcaster_login"]:
            return t["broadcaster_id"]
        login = t["broadcaster_login"] or t["login"]
        data = self.helix("GET", "/users", params={"login": login}).json().get("data") or []
        if not data:
            raise RuntimeError(f"Twitch channel '{login}' not found")
        self.config.update("twitch", {"broadcaster_id": data[0]["id"], "broadcaster_login": data[0]["login"]})
        return data[0]["id"]

    def set_broadcaster(self, login: str) -> None:
        self.config.update("twitch", {"broadcaster_login": login.strip().lstrip("@").lower(), "broadcaster_id": ""})
        self.stream_checked = 0

    # ----- stream / VOD lookup -----
    def stream_info(self, force: bool = False) -> dict | None:
        if not force and time.time() - self.stream_checked < 60:
            return self.stream
        self.stream_checked = time.time()
        bid = self.broadcaster_id()
        live = self.helix("GET", "/streams", params={"user_id": bid}).json().get("data") or []
        if not live:
            self.stream = None
            return None
        s = live[0]
        info = {"id": s["id"], "started_at": iso_ts(s["started_at"]), "vod_id": None}
        vids = self.helix("GET", "/videos", params={"user_id": bid, "type": "archive", "first": 1}).json().get("data") or []
        if vids and str(vids[0].get("stream_id")) == str(s["id"]):
            info["vod_id"] = vids[0]["id"]
        self.stream = info
        return info

    # ----- clipping -----
    def finished(self, item: dict) -> None:
        c = self.config["clips"]
        if not (c["enabled"] and self.connected()) or item.get("started") is None:
            return
        if c["only_local"] and not item.get("local"):
            return
        if (item.get("played") or 0) < c["min_seconds"]:
            return
        threading.Thread(target=self._clip, args=(item,), daemon=True).start()

    def window(self, item: dict) -> tuple[float, float]:
        c = self.config["clips"]
        start = item["started"] - c["lead"] + c["sync"]
        end = item["ended"] + c["tail"] + c["sync"]
        if end - start < 5:
            end = start + 5
        if end - start > 60:
            end = start + 60
        return start, end

    def _title(self, item: dict) -> str:
        text = re.sub(r"\s+", " ", item.get("message") or "TTS").strip()
        t = self.config["clips"]["title"].replace("{name}", item.get("name") or "TTS").replace("{text}", text)
        t = t.replace("{voices}", ", ".join(item.get("voices") or []))
        return (t[:97] + "...") if len(t) > 100 else t

    def _clip(self, item: dict) -> None:
        try:
            info = self.stream_info()
            if info is None:
                info = self.stream_info(force=True)
            if info is None:
                self.live.set_clip(item, state="skipped", error="not live")
                return
            start, end = self.window(item)
            mode = self.config["clips"]["mode"]
            use_vod = mode == "vod" or (mode == "auto" and info.get("vod_id"))
            self.live.set_clip(item, state="waiting", mode="vod" if use_vod else "live")
            clip_id = self._from_vod(item, info, start, end) if use_vod else self._from_live(item, info, start, end)
            if clip_id:
                self._publish(item, clip_id)
        except Exception as exc:
            self.live.set_clip(item, state="failed", error=str(exc)[:200])
            self.note(f"Clip failed for {item.get('name') or 'TTS'}: {exc}", "error")

    def _create(self, path: str, params: dict) -> httpx.Response:
        r = self.helix("POST", path, params=params)
        if r.status_code == 400 and "automod" in r.text.lower() and params.get("title"):
            params = {**params, "title": "TTS"}
            r = self.helix("POST", path, params=params)
        return r

    def _from_live(self, item, info, start, end) -> str | None:
        delay = end - time.time()
        if delay > 0:
            time.sleep(delay)
        if time.time() - end > 80:
            raise RuntimeError("too late for a live clip (the moment left Twitch's 90 s buffer)")
        duration = round(min(60.0, max(5.0, time.time() - start)), 1)
        r = self._create("/clips", {"broadcaster_id": self.broadcaster_id(), "duration": duration, "title": self._title(item)})
        if r.status_code != 202:
            raise RuntimeError(f"Twitch said {r.status_code}: {r.text[:160]}")
        return r.json()["data"][0]["id"]

    def _from_vod(self, item, info, start, end) -> str | None:
        rel_end = math.ceil(end - info["started_at"])
        duration = round(min(60.0, max(5.0, rel_end - (start - info["started_at"]))), 1)
        time.sleep(max(0.0, end + self.config["clips"]["vod_wait"] - time.time()))
        last = ""
        for attempt in range(6):
            r = self._create("/videos/clips", {
                "broadcaster_id": self.broadcaster_id(), "editor_id": self.tw["user_id"], "vod_id": info["vod_id"],
                "vod_offset": rel_end, "duration": duration, "title": self._title(item)})
            if r.status_code == 202:
                return r.json()["data"][0]["id"]
            last = f"{r.status_code}: {r.text[:160]}"
            if r.status_code in (401, 403):
                break
            time.sleep(30)
        raise RuntimeError(f"VOD clip failed ({last})")

    def _publish(self, item: dict, clip_id: str) -> None:
        self.live.set_clip(item, state="processing", id=clip_id)
        url = None
        for _ in range(24):  # Twitch takes ~15-60 s to finish a clip
            time.sleep(5)
            data = self.helix("GET", "/clips", params={"id": clip_id}).json().get("data") or []
            if data:
                url = data[0]["url"]
                break
        if not url:
            self.live.set_clip(item, state="failed", error="Twitch never finished the clip")
            self.note(f"Clip {clip_id} never finished processing", "error")
            return
        self.live.set_clip(item, state="ready", url=url)
        hook = self.config["clips"]["webhook"]
        if hook:
            self.post_discord(hook, self._discord_text(item, url))
        self.live.set_clip(item, state="posted", url=url)
        self.note(f"Clipped {item.get('name') or 'TTS'}: {url}")

    def _discord_text(self, item: dict, url: str) -> str:
        who = item.get("name") or "Someone"
        amount = f" ({item['amount']})" if item.get("amount") else ""
        voices = ", ".join(v for v in item.get("voices") or [] if v != "default") or "TTS"
        msg = (item.get("message") or "").strip()
        msg = (msg[:300] + "...") if len(msg) > 300 else msg
        quoted = "\n".join("> " + line for line in msg.splitlines()) if msg else ""
        return f"**{who}**{amount} · {voices}\n{quoted}\n{url}".strip()

    def post_discord(self, webhook: str, content: str) -> str | None:
        """Posts a message; returns its id (so it can be replaced later)."""
        try:
            r = self.http.post(webhook, params={"wait": "true"},
                               json={"content": content[:1990], "allowed_mentions": {"parse": []}})
        except Exception as exc:
            self.note(f"Discord webhook failed: {exc}", "error")
            return None
        if r.status_code >= 300:
            self.note(f"Discord webhook said {r.status_code}: {r.text[:120]}", "error")
            return None
        return r.json().get("id")

    def edit_discord(self, webhook: str, message_id: str, content: str) -> bool:
        try:
            r = self.http.patch(f"{webhook}/messages/{message_id}", timeout=5,
                                json={"content": content[:1990], "allowed_mentions": {"parse": []}})
            return r.status_code < 300
        except Exception:
            return False

    def delete_discord(self, webhook: str, message_id: str) -> None:
        try:
            self.http.delete(f"{webhook}/messages/{message_id}", timeout=5)
        except Exception:
            pass

    def test_clip(self) -> str:
        """Clip the last 10 seconds right now (checks login, channel and clip permissions)."""
        if self.stream_info(force=True) is None:
            raise RuntimeError(f"{self.tw['broadcaster_login'] or 'the channel'} isn't live, and Twitch only clips live streams")
        r = self._create("/clips", {"broadcaster_id": self.broadcaster_id(), "duration": 10, "title": "Local Voices test clip"})
        if r.status_code != 202:
            raise RuntimeError(f"Twitch said {r.status_code}: {r.text[:160]}")
        return r.json()["data"][0]["edit_url"]
