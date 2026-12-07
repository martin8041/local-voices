"""Publishes the voice list + preview clips as a static Cloudflare Pages site (<project>.pages.dev).

Static files on Pages have no visitor or bandwidth limit on the free plan; each publish is one
deployment (free plan: 500/month), so changes are batched. Uses Cloudflare's Direct Upload API (the
same calls `wrangler pages deploy` makes) with an API token that only has "Cloudflare Pages: Edit".
Only files whose content changed are uploaded again.
"""
from __future__ import annotations

import base64
import html
import io
import json
import threading
import time
from pathlib import Path

import httpx
import numpy as np
import soundfile as sf

from engine import ROOT

API = "https://api.cloudflare.com/client/v4"
WEB = ROOT / "app" / "web"
CACHE = ROOT / "data" / "pages-cache"


def to_mp3(wav_path: Path) -> bytes:
    """Previews as 96 kbps mono MP3 (plays everywhere, ~12 KB per second)."""
    import av

    audio, sr = sf.read(str(wav_path), dtype="float32", always_2d=True)
    audio = audio.mean(axis=1)
    buf = io.BytesIO()
    with av.open(buf, "w", format="mp3") as box:
        st = box.add_stream("libmp3lame", rate=sr)
        st.bit_rate = 96_000
        st.layout = "mono"
        frame_size = 1152
        for i in range(0, len(audio), frame_size):
            chunk = audio[i:i + frame_size]
            frame = av.AudioFrame.from_ndarray(chunk.reshape(1, -1).astype(np.float32), format="flt", layout="mono")
            frame.sample_rate = sr
            frame.pts = i
            for pkt in st.encode(frame):
                box.mux(pkt)
        for pkt in st.encode(None):
            box.mux(pkt)
    return buf.getvalue()


def file_hash(content: bytes, name: str) -> str:
    from blake3 import blake3

    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    return blake3((base64.b64encode(content).decode() + ext).encode()).hexdigest()[:32]


class PagesPublisher:
    def __init__(self, config, library, mixer):
        self.config, self.library, self.mixer = config, library, mixer
        self.http = httpx.Client(timeout=60)
        self.dirty_since: float | None = None
        self.urgent = False
        self._was_urgent = False
        self.tunnel_url: str | None = None
        self.engine_ok = lambda: True  # set by the server
        self.state = "up to date" if config["pages"].get("url") else "not set up"
        self.lock = threading.Lock()
        CACHE.mkdir(parents=True, exist_ok=True)

    @property
    def cfg(self) -> dict:
        return self.config["pages"]

    def ready(self) -> bool:
        c = self.cfg
        return bool(c["enabled"] and c["account_id"] and c["project"] and c["token"])

    def mark_dirty(self) -> None:
        if self.dirty_since is None:
            self.dirty_since = time.time()

    def set_tunnel(self, url: str) -> None:
        """The remote link moved: point the permanent mod link at it (publishes within seconds)."""
        self.tunnel_url = url
        self.mark_dirty()
        self.urgent = True

    def mod_link(self) -> str | None:
        key = self.config["remote"]["key"]
        return f"{self.cfg['url']}/m/{key}" if self.cfg["url"] and key else None

    def maybe_publish(self, debounce: float = 60) -> None:
        """Called every few seconds: publishes once things have been quiet for `debounce` seconds."""
        if self.dirty_since is None or not self.ready():
            return
        self._was_urgent = self.urgent
        if not self.urgent:
            if time.time() - self.dirty_since < debounce:
                return
            waiting = any(not self.library.preview_path(t).exists() for t, v in self.library.voices.items()
                          if v["enabled"] and v["public"])
            if waiting and self.engine_ok() and time.time() - self.dirty_since < 600:
                return  # give previews being made up to 10 minutes, then publish without them
        elif time.time() - self.dirty_since < 3:
            return
        try:
            self.publish()
        except Exception as exc:
            self.state = f"failed: {exc}"
            self.config.update("pages", {"last_error": str(exc)[:300]})
            urgent = self.tunnel_url is not None and self._was_urgent
            self.dirty_since = time.time() + 240  # try again in ~5 min
            self.urgent = urgent

    # ----- site content -----
    def build_files(self) -> dict[str, bytes]:
        voices = []
        files: dict[str, bytes] = {}
        for tag, v in sorted(self.library.voices.items(), key=lambda kv: kv[1]["name"].lower()):
            if not (v["enabled"] and v["public"]):
                continue
            entry = {"tag": tag, "name": v["name"], "preview": None, "group": v.get("group", "")}
            wav = self.library.preview_path(tag)
            if wav.exists():
                st = wav.stat()
                cache = CACHE / f"{tag}-{st.st_size}-{st.st_mtime_ns}.mp3"
                if not cache.exists():
                    for old in CACHE.glob(f"{tag}-*.mp3"):
                        old.unlink(missing_ok=True)
                    cache.write_bytes(to_mp3(wav))
                data = cache.read_bytes()
                name = f"p/{tag}-{file_hash(data, 'mp3')[:10]}.mp3"  # new name when it changes: no stale caches
                files[name] = data
                entry["preview"] = name
            voices.append(entry)
        custom = []
        sfx = getattr(self.mixer, "sfx", None)
        for x in (sfx.view() if sfx else []):
            wav = sfx.path(x["name"])
            st = wav.stat()
            cache = CACHE / f"sfx-{x['name']}-{st.st_size}-{st.st_mtime_ns}-{x['volume_db']}.mp3"
            if not cache.exists():
                for old in CACHE.glob(f"sfx-{x['name']}-*.mp3"):
                    old.unlink(missing_ok=True)
                import soundfile as _sf
                a = sfx.audio(x["name"], 24000)
                tmpw = CACHE / f"sfx-{x['name']}.tmp.wav"
                _sf.write(str(tmpw), a, 24000, subtype="PCM_16")
                cache.write_bytes(to_mp3(tmpw))
                tmpw.unlink(missing_ok=True)
            data = cache.read_bytes()
            fname = f"p/sfx-{x['name']}-{file_hash(data, 'mp3')[:10]}.mp3"
            files[fname] = data
            custom.append({"name": x["name"], "url": fname})
        info = self.mixer.ttsm_info or {}
        sounds = set(info.get("sounds") or []) | {p.stem for p in (ROOT / "data" / "sounds").glob("*.wav")}
        site = {"title": self.cfg["title"], "voices": voices, "rules": self.cfg.get("rules", ""),
                "ttsm": sorted(t for t in self.mixer.ttsm_voices if t not in self.library.voices),
                "sounds": sorted(sounds - {c["name"] for c in custom})[:300], "custom_sounds": custom,
                "thresholds": info.get("thresholds") or {},
                "updated": time.strftime("%Y-%m-%d")}
        page = (WEB / "voices-page.html").read_text(encoding="utf-8")
        page = page.replace("{{TITLE}}", html.escape(site["title"]))
        page = page.replace("/*{{DATA}}*/null", json.dumps(site).replace("</", "<\\/"))
        files["index.html"] = page.encode("utf-8")
        files["_headers"] = (b"/p/*\n  Cache-Control: public, max-age=31536000, immutable\n"
                             b"/\n  Cache-Control: public, max-age=60\n/m/*\n  Cache-Control: no-store\n  Referrer-Policy: no-referrer\n")
        # Permanent mod link: /m/<key> -> the current remote-dashboard tunnel. Pages never serves this file.
        key = self.config["remote"]["key"]
        target = f"{self.tunnel_url}/__local/?k={key}" if self.tunnel_url else "/offline.html"
        files["_redirects"] = f"/m/{key} {target} 302\n".encode() if key else b""
        files["offline.html"] = (b"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                                 b"<body style='font:16px system-ui;background:#0e1014;color:#eceef3;padding:40px'>"
                                 b"Local Voices isn't running right now. Start it on the stream PC and open the link again.")
        return files

    # ----- Cloudflare API -----
    def _api(self, method: str, path: str, **kw) -> dict:
        r = self.http.request(method, API + path, headers={"Authorization": f"Bearer {self.cfg['token']}"}, **kw)
        j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code >= 300 or not j.get("success", False):
            errs = "; ".join(e.get("message", "") for e in j.get("errors", [])) or r.text[:200]
            raise RuntimeError(f"Cloudflare {r.status_code}: {errs}")
        return j.get("result")

    def _ensure_project(self) -> dict:
        acct, proj = self.cfg["account_id"], self.cfg["project"]
        try:
            return self._api("GET", f"/accounts/{acct}/pages/projects/{proj}")
        except RuntimeError as exc:
            if "404" not in str(exc) and "not found" not in str(exc).lower():
                raise
        return self._api("POST", f"/accounts/{acct}/pages/projects", json={"name": proj, "production_branch": "main"})

    def publish(self) -> str:
        with self.lock:
            self.state = "publishing"
            self.dirty_since, self.urgent = None, False
            acct, proj = self.cfg["account_id"], self.cfg["project"]
            project = self._ensure_project()
            files = self.build_files()
            hashes = {name: file_hash(data, name) for name, data in files.items() if not name.startswith("_")}
            jwt = self._api("GET", f"/accounts/{acct}/pages/projects/{proj}/upload-token")["jwt"]
            auth = {"Authorization": f"Bearer {jwt}"}
            r = self.http.post(API + "/pages/assets/check-missing", headers=auth, json={"hashes": list(set(hashes.values()))})
            r.raise_for_status()
            missing = set(r.json()["result"])
            batch, size = [], 0
            by_hash = {h: n for n, h in hashes.items()}
            for h in missing:
                data = files[by_hash[h]]
                kind = "audio/mpeg" if by_hash[h].endswith(".mp3") else "text/html; charset=utf-8"
                batch.append({"key": h, "value": base64.b64encode(data).decode(), "metadata": {"contentType": kind}, "base64": True})
                size += len(data)
                if size > 20_000_000:
                    self.http.post(API + "/pages/assets/upload", headers=auth, json=batch).raise_for_status()
                    batch, size = [], 0
            if batch:
                self.http.post(API + "/pages/assets/upload", headers=auth, json=batch).raise_for_status()
            self.http.post(API + "/pages/assets/upsert-hashes", headers=auth, json={"hashes": list(set(hashes.values()))}).raise_for_status()
            manifest = {"/" + n: h for n, h in hashes.items()}
            dep = self._api("POST", f"/accounts/{acct}/pages/projects/{proj}/deployments", files={
                "manifest": (None, json.dumps(manifest)), "branch": (None, "main"),
                "_headers": ("_headers", files["_headers"], "text/plain"),
                "_redirects": ("_redirects", files["_redirects"], "text/plain")})
            url = f"https://{(project.get('subdomain') or proj + '.pages.dev')}"
            self.config.update("pages", {"url": url, "last_sync": time.time(), "last_error": ""})
            self.state = f"published ({sum(n.endswith('.mp3') for n in files)} previews)"
            print(f"Voices page published: {url} (deployment {dep.get('id', '?')[:8]}, {len(missing)} new files)", flush=True)
            return url
