"""Local Voices: local Chatterbox voices inside TTS.Monster donations (Bits, resub messages,
Streamlabs tips), a public voices page with previews, a remote dashboard link for mods, and timed
Twitch auto-clips.

Everything runs on one port, 7861, bound to this PC:
  OBS overlay  http://127.0.0.1:7861/overlay/<id>/<key>
  dashboard    http://127.0.0.1:7861/__local/
The dashboard (only) is also reachable through a Cloudflare quick tunnel with a key, behind the
permanent mod link https://<project>.pages.dev/m/<key>. The voices page is static on Cloudflare
Pages, so viewers never touch this PC.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import hmac
import os
import re
import secrets
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx
import soundfile as sf
import uvicorn
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from clips import Clipper
from config import Config
from engine import DEFAULTS as SAMPLER, ROOT, SR as SR_OUT, Engine
from fx import clean_fx
from gpu import PRIO_PREVIEW, PRIO_TEST, GpuQueue
from live import Live
from mixer import Mixer, with_lead
from moderation import Moderation
from pronounce import Pronunciations
from sounds import SoundLibrary
from history import History, DIR as HISTORY_DIR
from pages import PagesPublisher
from tunnel import Tunnel
from ttsm import SAMPLE_LINES, TTSMonster, parse_overlay, voice_message
from voices import Library, download_link, parse_time

PORT = int(os.environ.get("LV_PORT", "7861"))  # tests run a second copy on another port
_VER = Path(__file__).resolve().parent / "VERSION"
VERSION = _VER.read_text().strip() if _VER.exists() else "dev"
SELFTEST = os.environ.get("LV_SELFTEST") == "1"
NO_REMOTE = os.environ.get("LV_REMOTE") == "0"
UPSTREAM = "https://tts.monster"
WEB = ROOT / "app" / "web"
TESTS = ROOT / "data" / "tests"
LOCAL_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
LOCAL_ORIGINS = {f"http://{h}" for h in LOCAL_HOSTS}
REMOTE_PATHS = re.compile(r"^/__local/?$|^/__local/(api|voice|tests|sound|history)/")  # all a remote visitor can reach
WEBHOOK_RE = re.compile(r"^https://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+$")
COOKIE = "lv_auth"
LINK_HOSTS = ("youtube.com", "youtu.be", "twitch.tv", "tiktok.com", "x.com", "twitter.com", "instagram.com",
              "soundcloud.com", "streamable.com", "kick.com", "reddit.com", "medal.tv")
STOP_REQUEST = ROOT / "data" / "stop.request"
PID_FILE = ROOT / "data" / "server.pid"

config = Config()
config.update("remote", {"key": secrets.token_urlsafe(18)})  # new key every start: old mod links stop working
engine = Engine()
gpu = GpuQueue()
library = Library()
moderation = Moderation()
mixer = Mixer(engine, library, gpu, moderation, config["behavior"])
pron = Pronunciations()
mixer.pron = pron
sfx = SoundLibrary()
mixer.sfx = sfx
ttsm = TTSMonster(config)
mixer.ttsm = ttsm
engine.max_seconds = float(config["behavior"]["max_seconds"])
live = Live(mixer)
clipper = Clipper(config, live)
history = History(config)


def _save_history(item: dict) -> None:
    job = mixer.jobs.get(item.get("mix") or "")
    wav = job["final"] if job and job.get("final") else None
    history.record(item, wav_bytes=wav, link=None if wav else item.get("link"))


live.on_terminal.append(_save_history)
live.on_clip.append(lambda item, url: history.set_clip(item["id"], url))
pages = PagesPublisher(config, library, mixer)
pages.engine_ok = engine.healthy
overlays: dict[str, dict] = {}


ISSUES_URL = "https://github.com/martin8041/local-voices/issues/new"
_SECRET_PATTERNS = [
    (re.compile(r"https?://\S+"), "<link>"),                                    # tunnel, dashboard, webhook, pages links
    (re.compile(r"(?i)\b(key|k|token|secret|password|apikey|api_key|code)\s*[=:]\s*\S+"), r"\1=<hidden>"),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "<hidden>"),                        # long ids and tokens
]


def scrub(text: str) -> str:
    for rx, rep in _SECRET_PATTERNS:
        text = rx.sub(rep, text)
    return text


def gpu_summary() -> str:
    try:
        import subprocess
        line = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"],
                              capture_output=True, text=True, timeout=5,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip().splitlines()[0]
        name, driver = [x.strip() for x in line.rsplit(",", 1)]
        return f"{name}, driver {driver}"
    except Exception:
        return getattr(engine, "device_name", "") or ""


def issue_url() -> str:
    tail = ""
    try:
        lines = (ROOT / "data" / "server.log").read_text(encoding="utf-8", errors="replace").splitlines()
        tail = scrub("\n".join(lines[-60:]))[-4000:]
    except OSError:
        pass
    q = {"template": "bug_report.yml", "version": VERSION, "gpu": gpu_summary(), "log": tail}
    return ISSUES_URL + "?" + urllib.parse.urlencode({k: v for k, v in q.items() if v})


def cookie_value() -> str:
    return hmac.new(config["remote"]["key"].encode(), b"local-voices-dashboard", hashlib.sha256).hexdigest()


# The mod channel: a Discord webhook that gets the current dashboard link. Optional; set LV_MOD_WEBHOOK.
MOD_WEBHOOK = os.environ.get("LV_MOD_WEBHOOK", "").strip()
mod_lock = threading.Lock()


def mod_link() -> str | None:
    return f"{tunnel.url}/__local/?k={config['remote']['key']}" if tunnel.url else None


def post_mod_link() -> None:
    """Post the current dashboard link to the mod channel and delete the previous (dead) one."""
    link = mod_link()
    if not link or not MOD_WEBHOOK:
        return
    with mod_lock:
        old = config["remote"]["message_id"]
        new = clipper.post_discord(MOD_WEBHOOK, f"🔧 **Local Voices dashboard** (add voices, settings, test lines). "
                                                f"Posted <t:{int(time.time())}:R>; replaces any older link.\n<{link}>")
        if new:
            if old:
                clipper.delete_discord(MOD_WEBHOOK, old)
            config.update("remote", {"message_id": new})


def mark_mod_link_offline() -> None:
    mid = config["remote"]["message_id"]
    if mid and MOD_WEBHOOK:
        clipper.edit_discord(MOD_WEBHOOK, mid, f"🔧 **Local Voices dashboard** is offline since <t:{int(time.time())}:f>. "
                                               "A new link is posted here when it starts again.")


def on_tunnel_url(url: str) -> None:
    print(f"Remote dashboard is up at {url}", flush=True)
    post_mod_link()
    if pages.ready():
        pages.set_tunnel(url)  # keeps the pages.dev/m/<key> redirect pointing here too


tunnel = Tunnel(PORT, on_tunnel_url)


def clean_ttsm_info(raw) -> dict | None:
    """Minimums and sound effect names from TTS.Monster's overlay config. Only plain numbers, flags and names
    are kept; anything else in that config (like the Twitch token it carries) is never stored or published."""
    if not isinstance(raw, dict):
        return None
    out = {"thresholds": {}, "sounds": []}
    for k in ("bits", "tips", "resub", "extension", "channelPoints"):
        t = (raw.get("thresholds") or {}).get(k)
        if isinstance(t, dict):
            row = {"enabled": bool(t.get("enabled"))}
            for f in ("minAi", "minDefault"):
                if isinstance(t.get(f), (int, float)) and not isinstance(t.get(f), bool):
                    row[f] = t[f]
            out["thresholds"][k] = row
    names = {str(x).lower()[:32] for x in (raw.get("sounds") or []) if re.fullmatch(r"[A-Za-z0-9_-]{2,32}", str(x))}
    out["sounds"] = sorted(names)[:300]
    return out


# ---------- previews + background upkeep ----------
def make_preview(tag: str) -> None:
    v = library.get(tag)
    if v is None or library.preview_path(tag).exists():
        return
    wav = with_lead(mixer._local_audio(tag, library.preview_line(tag), v, seed=7), engine.sample_rate)
    tmp = library.preview_path(tag).with_suffix(".tmp.wav")
    sf.write(str(tmp), wav, engine.sample_rate, subtype="PCM_16")
    tmp.replace(library.preview_path(tag))
    pages.mark_dirty()


def queue_preview(tag: str, prio: int = PRIO_PREVIEW) -> None:
    gpu.submit(prio, make_preview, tag, label=f"preview {tag}")
    pages.mark_dirty()


def queue_previews() -> None:
    for tag in list(library.voices):
        if not library.preview_path(tag).exists():
            queue_preview(tag)


def housekeeping() -> None:
    tick = 0
    while True:
        time.sleep(5)
        tick += 1
        try:
            if gpu.busy and gpu.busy_since and time.time() - gpu.busy_since > 150 and not engine.fatal:
                engine.fatal = f"the graphics card stopped responding ({gpu.busy} ran for over 2 minutes)"
            if engine.fatal:
                print("Restarting to recover the graphics card…", flush=True)
                shutdown()
                os._exit(75)  # START.bat starts the app again
            if STOP_REQUEST.exists():
                STOP_REQUEST.unlink(missing_ok=True)
                print("Stopping for an update…", flush=True)
                shutdown()
                os._exit(76)  # START.bat closes quietly; the updater starts the new version
            if pages.ready() and not pages.lock.locked():
                threading.Thread(target=pages.maybe_publish, daemon=True).start()
            if tick % 720 == 1:  # about hourly (and right after start)
                removed = history.purge()
                if removed:
                    print(f"History: deleted {removed} TTS older than {history.days:g} days", flush=True)
            if tick % 120 == 0 and ttsm.ready():
                refresh_ttsm_voices()
            if tick % 6 == 0:
                before = set(library.voices)
                library.scan()  # picks up files dropped into voices/_inbox
                if set(library.voices) != before:
                    queue_previews()
                    pages.mark_dirty()
                for f in sorted(TESTS.glob("*.wav"))[:-40]:
                    f.unlink(missing_ok=True)
        except Exception as exc:
            print("housekeeping:", exc, flush=True)


# ---------- copying TTS.Monster voices ----------
copy_job: dict = {"state": "idle", "done": [], "failed": [], "current": "", "total": 0}


def copy_ttsm_voices(names: list[str]) -> None:
    """Generate the sample lines in each TTS.Monster voice there, then clone them into a local voice.
    The copy starts switched off with its original as stand-in: test it, compare, then turn it on."""
    import numpy as np

    copy_job.update(state="running", done=[], failed=[], total=len(names), current="")
    for name in names:
        copy_job["current"] = name
        try:
            takes = []
            for line in SAMPLE_LINES:
                audio, sr = ttsm.generate(voice_message(name, line), timeout=60)
                takes.append(mixer_to_rate(audio, sr))
            sr = SR_OUT
            gap = np.zeros(int(0.35 * sr), dtype=np.float32)
            joined = np.concatenate([x for t in takes for x in (t, gap)])
            work = Path(tempfile.mkdtemp(prefix="lv-copy-"))
            try:
                src = work / "samples.wav"
                sf.write(str(src), joined, sr, subtype="PCM_16")
                tag = name.lower()
                if library.get(tag) or (library.ref(tag).parent.exists()):
                    tag = f"{tag[:27]}_copy"
                n = 2
                while library.ref(tag).parent.exists():
                    tag = f"{name.lower()[:25]}_copy{n}"
                    n += 1
                v = library.add(src, tag, f"{name.title()} (copy)", settings={
                    "enabled": False, "standin": name.lower(), "source_ttsm": name.lower(), "group": "From TTS.Monster",
                    "note": f"Copied from TTS.Monster's '{name}' voice on {time.strftime('%Y-%m-%d')}. "
                            "Compare below, tune, then tick On. (TTS.Monster's engine for this voice may differ.)"})
                d = library.samples_dir(v["tag"])
                d.mkdir(parents=True, exist_ok=True)
                for i, t in enumerate(takes):
                    sf.write(str(d / f"{i}.wav"), t, sr, subtype="PCM_16")
                (d / "samples.json").write_text(json.dumps([{"i": i, "text": line} for i, line in enumerate(SAMPLE_LINES)]),
                                                encoding="utf-8")
                queue_preview(v["tag"], PRIO_PREVIEW - 1)
                copy_job["done"].append({"name": name, "tag": v["tag"]})
            finally:
                shutil.rmtree(work, ignore_errors=True)
        except Exception as exc:
            copy_job["failed"].append({"name": name, "error": str(exc)[:200]})
            print(f"Couldn't copy TTS.Monster voice {name}: {exc}", flush=True)
    copy_job.update(state="finished", current="")
    pages.mark_dirty()


_voices_checked = [0.0]
_voices_ok = [0.0]  # last time the account's voice list was read successfully


def refresh_ttsm_voices(max_age: float = 600) -> None:
    """TTS.Monster's own voice list (stock + custom) straight from the account, without waiting for OBS."""
    if time.time() - _voices_checked[0] < max_age:
        return
    _voices_checked[0] = time.time()
    try:
        names = set(ttsm.fetch_voices())
        if names:
            _voices_ok[0] = time.time()
        if names and names != mixer.ttsm_voices:
            mixer.ttsm_voices = names
            pages.mark_dirty()
    except Exception as exc:
        print("Couldn't read TTS.Monster's voice list:", exc, flush=True)


def mixer_to_rate(audio, sr):
    from mixer import to_rate

    return to_rate(audio, sr, SR_OUT)


def voice_view(v: dict) -> dict:
    has = library.preview_path(v["tag"]).exists()
    return {"tag": v["tag"], "name": v["name"], "enabled": v["enabled"], "public": v["public"], "has_preview": has,
            "preview": f"/__local/voice/{v['tag']}/preview.wav" if has else None, "on_ttsm": v["tag"] in mixer.ttsm_voices,
            "fx": v["fx"], "preview_text": v["preview_text"], "note": v["note"], "added": v["added"],
            "ref_start": v["ref_start"], "ref_length": v["ref_length"], "standin": v["standin"], "group": v["group"],
            "source_ttsm": v["source_ttsm"], "edited": v["edited"], "samples": library.samples(v["tag"]),
            **{k: v[k] for k in SAMPLER}}


# ---------- app ----------
def create_app() -> FastAPI:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(_app):
        install_close_handler()  # after uvicorn's own handlers, so ours runs first
        yield

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    upstream = httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
    cache: dict[str, tuple[float, bytes, str]] = {}

    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = request.headers.get("host", "")
        remote = host not in LOCAL_HOSTS or "cf-connecting-ip" in request.headers
        path = request.url.path
        if not remote:
            # this PC: no other website may drive the dashboard from a browser tab
            if request.method not in ("GET", "HEAD") and request.headers.get("origin") not in LOCAL_ORIGINS                     and not (SELFTEST and path.startswith("/__local/selftest/")):
                return PlainTextResponse("forbidden", 403)
            return await call_next(request)
        # through the tunnel: dashboard only, and only with the key
        if path == "/__local/ping":
            return PlainTextResponse("ok", headers={"Cache-Control": "no-store"})
        if not REMOTE_PATHS.match(path):
            return PlainTextResponse("not found", 404)
        key = request.query_params.get("k")
        if key is not None:
            if not hmac.compare_digest(key.encode("utf-8", "replace"), config["remote"]["key"].encode()):
                return PlainTextResponse("This mod link is old or wrong. Use the newest one from Discord.", 403)
            resp = RedirectResponse("/__local/", 303)
            resp.set_cookie(COOKIE, cookie_value(), max_age=60 * 86400, httponly=True, secure=True, samesite="lax")
            return resp
        if not hmac.compare_digest(request.cookies.get(COOKIE, "").encode("utf-8", "replace"), cookie_value().encode()):
            return PlainTextResponse("Open the Local Voices mod link from Discord first.", 403)
        if request.method not in ("GET", "HEAD") and request.headers.get("origin") != f"https://{host}":
            return PlainTextResponse("forbidden", 403)
        resp = await call_next(request)
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    def upstream_get(path: str) -> tuple[bytes, str, int]:
        hit = cache.get(path)
        if hit and time.time() - hit[0] < (60 if path == "/" else 600):
            return hit[1], hit[2], 200
        try:
            r = upstream.get(UPSTREAM + path)
        except Exception as exc:
            return f"TTS.Monster unreachable: {exc}".encode(), "text/plain", 502
        kind = r.headers.get("content-type", "application/octet-stream")
        if r.status_code == 200 and len(cache) < 300:
            cache[path] = (time.time(), r.content, kind)
        return r.content, kind, r.status_code

    # ----- hook (runs inside the OBS overlay page) -----
    @app.get("/__local/hook.js")
    def hook_js():
        return Response((WEB / "hook.js").read_text(encoding="utf-8"), media_type="text/javascript",
                        headers={"Cache-Control": "no-store"})

    @app.post("/__local/hook/request")
    async def hook_request(request: Request):
        b = await request.json()
        message = str(b.get("message", ""))[:2000]
        prov = str(b.get("provider") or "")[:40]
        if prov and prov != config["ttsm"]["provider"]:
            config.update("ttsm", {"provider": prov})
        job = await asyncio.to_thread(mixer.start, message) if b.get("ai") else None
        is_mix = bool(job and "id" in job)
        item = live.requested(message, b.get("event"), b.get("raw"), local_job=job["id"] if is_mix else None)
        if job is None:
            return {"item": item["id"], "mix": None}
        if "blocked" in job:
            live.blocked(item["id"], job["blocked"])
            print(f"Blocked a TTS: {job['blocked']}", flush=True)
            return {"item": item["id"], "blocked": job["blocked"]}
        if "fallback" in job:
            return {"item": item["id"], "mix": None, "fallback": job["fallback"]}
        return {"item": item["id"], "mix": {"id": job["id"], "link": f"/__local/mix/{job['id']}.wav",
                                            "ttsm": [{"index": p["index"], "message": p["message"]}
                                                     for p in job["parts"] if p["kind"] == "ttsm"]}}

    @app.post("/__local/hook/part")
    async def hook_part(request: Request):
        b = await request.json()
        job = mixer.jobs.get(str(b.get("mix")))
        if job is None:
            return JSONResponse({"error": "unknown mix"}, 404)
        threading.Thread(target=mixer.ttsm_part, args=(job, int(b.get("index", -1)), b.get("link"), b.get("error")),
                         daemon=True).start()
        return {"ok": True}

    @app.post("/__local/hook/link")
    async def hook_link(request: Request):
        b = await request.json()
        live.got_link(str(b.get("item")), str(b.get("link")))
        return {"ok": True}

    @app.post("/__local/hook/failed")
    async def hook_failed(request: Request):
        b = await request.json()
        live.failed(str(b.get("item")), str(b.get("why", "")))
        return {"ok": True}

    @app.post("/__local/hook/arrived")
    async def hook_arrived(request: Request):
        await asyncio.to_thread(live.arrived, await request.json())
        return {"ok": True}

    @app.post("/__local/hook/play")
    async def hook_play(request: Request):
        b = await request.json()

        def num(k):
            try:
                return float(b[k]) if b.get(k) is not None else None
            except (TypeError, ValueError):
                return None
        threading.Thread(target=live.playback, args=(str(b.get("link", "")), b.get("phase"), num("at") or time.time() * 1000,
                                                     num("duration"), num("played"), str(b.get("reason", ""))),
                         daemon=True).start()
        return {"ok": True}

    @app.post("/__local/hook/queue")
    async def hook_queue(request: Request):
        b = await request.json()
        live.queue_size = int(b.get("size", 0)) + int(b.get("active", 0))
        return {"ok": True}

    @app.post("/__local/hook/status")
    async def hook_status(request: Request):
        b = await request.json()
        voices = {str(v).lower() for v in (b.get("ttsmVoices") or [])[:500]}
        account_fresh = time.time() - _voices_ok[0] < 3600  # the account's own list wins when it's recent
        if voices and voices != mixer.ttsm_voices and not account_fresh:
            mixer.ttsm_voices = voices
            pages.mark_dirty()  # the voices page also lists TTS.Monster's own voices
        info = clean_ttsm_info(b.get("ttsmInfo"))
        if info and info != mixer.ttsm_info:
            mixer.ttsm_info = info
            pages.mark_dirty()
        overlays[str(b.get("client", ""))[:64]] = {"seen": time.time(), **{k: b.get(k) for k in ("mixed", "passed", "fallbacks", "lastError")}}
        return {"ok": True}

    @app.get("/__local/mix/{job_id}.wav")
    async def mix_audio(job_id: str):
        job = mixer.jobs.get(job_id)
        if job is None:
            return JSONResponse({"error": "unknown mix"}, 404)
        data = await asyncio.to_thread(mixer.render, job)
        if job.get("blocked"):
            live.blocked_mix(job_id, job["blocked"])
        elif job["used_standin"]:
            live.note_mix(job_id, "TTS.Monster stood in for: " + ", ".join(job["used_standin"]))
        elif job["errors"]:
            why = "; ".join(f"part {i + 1}: {e}" for i, e in job["errors"].items())[:200]
            print(f"Some parts of a TTS didn't make it: {why}", flush=True)
            live.note_mix(job_id, "played without some parts: " + why)
        return Response(data, media_type="audio/wav", headers={"Cache-Control": "no-store"})

    # ----- dashboard -----
    @app.get("/__local/")
    @app.get("/__local")
    def dashboard():
        return HTMLResponse((WEB / "dashboard.html").read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})

    @app.get("/__local/ping")
    def ping():
        return PlainTextResponse("ok")

    @app.get("/__local/report")
    def report(request: Request):
        """Opens a pre-filled GitHub bug report: version, GPU + driver and the end of server.log, with links,
        keys and webhooks blanked out. Local only (the log can show tunnel and dashboard addresses)."""
        if request.headers.get("host") not in LOCAL_HOSTS or "cf-connecting-ip" in request.headers:
            return PlainTextResponse("Open this from the PC that runs Local Voices.", status_code=403)
        return RedirectResponse(issue_url(), 302)

    @app.get("/__local/api/state")
    def state(request: Request):
        now = time.time()
        is_remote = request.headers.get("host") not in LOCAL_HOSTS or "cf-connecting-ip" in request.headers
        return {
            "remote_view": is_remote,
            "version": VERSION,
            "engine": {"status": engine.status, "device": engine.device_name, "vram": engine.vram(),
                       "sec_per_line": round(engine.predict_seconds(60), 1), "last_error": engine.last_error,
                       "fatal": engine.fatal},
            "moderation": moderation.view() if not is_remote else {"enabled": moderation.enabled},
            "ttsm_info": mixer.ttsm_info,
            "pronunciations": pron.map,
            "sounds": [{**x, "url": f"/__local/sound/{x['name']}.wav",
                        "replaces_ttsm": x["name"] in set((mixer.ttsm_info or {}).get("sounds") or [])} for x in sfx.view()],
            "copy_job": copy_job,
            "gpu": {"busy": gpu.busy, "pending": gpu.pending()},
            "voices": [voice_view(v) for v in library.voices.values()],
            "ttsm_voices": sorted(mixer.ttsm_voices),
            "overlays": [o for o in overlays.values() if now - o["seen"] < 45],
            "config": config.public_view(remote=is_remote),
            "twitch": {"connected": clipper.connected(), "login": config["twitch"]["login"], "device": clipper.device},
            "remote": {"state": tunnel.state, "url": tunnel.url, "mod_link": None if is_remote else mod_link(),
                       "restarts": tunnel.restarts},
            "pages": {"state": pages.state, "url": config["pages"]["url"], "dirty": pages.dirty_since is not None,
                      "error": config["pages"]["last_error"]},
            "clips_log": clipper.log[:20],
            "live": live.snapshot(),
        }

    @app.get("/__local/voice/{tag}/preview.wav")
    def preview(tag: str):
        p = library.preview_path(tag)
        return FileResponse(p, media_type="audio/wav", headers={"Cache-Control": "no-store"}) \
            if library.get(tag) and p.exists() else JSONResponse({}, 404)

    async def save_upload(file: UploadFile) -> Path:
        suffix = Path(file.filename or "clip.wav").suffix[:8] or ".wav"
        data = await file.read()
        if len(data) > 300_000_000:
            raise ValueError("file too large (300 MB max)")
        fd, name = tempfile.mkstemp(suffix=suffix)
        with os.fdopen(fd, "wb") as fh:  # closed before use: Windows can't delete an open file
            fh.write(data)
        return Path(name)

    def added(v: dict) -> dict:
        queue_preview(v["tag"], PRIO_PREVIEW - 1)
        return voice_view(v)

    @app.post("/__local/api/voices")
    async def add_voice(file: UploadFile = File(...), tag: str = Form(""), name: str = Form(""),
                        start: str = Form("0"), length: str = Form("")):
        tmp = None
        try:
            tmp = await save_upload(file)
            stem = Path(file.filename or "voice").stem
            v = await asyncio.to_thread(library.add, tmp, tag or name or stem, name or stem, parse_time(start), parse_time(length))
            return added(v)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, 400)
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)

    @app.post("/__local/api/voices/link")
    async def add_voice_from_link(request: Request):
        b = await request.json()
        url = str(b.get("url", "")).strip()
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if not (url.startswith(("https://", "http://")) and any(host == d or host.endswith("." + d) for d in LINK_HOSTS)):
            return JSONResponse({"error": "paste a YouTube, Twitch, TikTok, X or Instagram link"}, 400)
        work = Path(tempfile.mkdtemp(prefix="lv-link-"))
        try:
            src = await asyncio.to_thread(download_link, url, work)
            name = str(b.get("name", "")).strip() or "New voice"
            v = await asyncio.to_thread(library.add, src, str(b.get("tag", "")) or name, name,
                                        parse_time(b.get("start")), parse_time(b.get("length") or 30))
            return added(v)
        except Exception as exc:
            return JSONResponse({"error": str(exc)[:300]}, 400)
        finally:
            for f in work.glob("*"):
                f.unlink(missing_ok=True)
            work.rmdir()

    @app.post("/__local/api/voices/{tag}")
    async def edit_voice(tag: str, request: Request):
        try:
            v = await asyncio.to_thread(library.update, tag, await request.json())
        except KeyError:
            return JSONResponse({"error": "no such voice"}, 404)
        if not library.preview_path(tag).exists():
            queue_preview(tag, PRIO_PREVIEW - 1)
        pages.mark_dirty()
        return voice_view(v)

    @app.post("/__local/api/voices/{tag}/ref")
    async def replace_ref(tag: str, file: UploadFile = File(...), start: str = Form("0"), length: str = Form("")):
        if library.get(tag) is None:
            return JSONResponse({"error": "no such voice"}, 404)
        tmp = None
        try:
            tmp = await save_upload(file)
            await asyncio.to_thread(library.replace_ref, tag, tmp, parse_time(start), parse_time(length))
            queue_preview(tag, PRIO_PREVIEW - 1)
            return {"ok": True}
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, 400)
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)

    @app.post("/__local/api/voices/{tag}/preview")
    def redo_preview(tag: str):
        if library.get(tag) is None:
            return JSONResponse({"error": "no such voice"}, 404)
        library.preview_path(tag).unlink(missing_ok=True)
        queue_preview(tag, PRIO_PREVIEW - 1)
        return {"ok": True}

    @app.delete("/__local/api/voices/{tag}")
    async def delete_voice(tag: str):
        try:
            await asyncio.to_thread(library.delete, tag)
        except KeyError:
            return JSONResponse({"error": "no such voice"}, 404)
        pages.mark_dirty()
        return {"ok": True}

    @app.get("/__local/api/voices/{tag}/waveform")
    def waveform(tag: str):
        """Peaks of the full source clip for the trim editor (min/max per bucket)."""
        if library.get(tag) is None:
            return JSONResponse({"error": "no such voice"}, 404)
        import numpy as np

        audio, sr = sf.read(str(library.source_path(tag)), dtype="float32", always_2d=True)
        a = audio.mean(axis=1)
        buckets = 900
        if len(a) < buckets:
            a = np.pad(a, (0, buckets - len(a)))
        m = a[: (len(a) // buckets) * buckets].reshape(buckets, -1)
        peak = float(np.max(np.abs(m))) or 1.0
        v = library.get(tag)
        return {"duration": round(len(audio) / sr, 2), "max": (m.max(axis=1) / peak).round(3).tolist(),
                "min": (m.min(axis=1) / peak).round(3).tolist(), "start": v["ref_start"], "length": v["ref_length"]}

    @app.get("/__local/voice/{tag}/source.wav")
    def source_audio(tag: str):
        if library.get(tag) is None:
            return JSONResponse({}, 404)
        return FileResponse(library.source_path(tag), media_type="audio/wav")

    @app.post("/__local/api/voices/{tag}/trim")
    async def trim(tag: str, request: Request):
        b = await request.json()
        try:
            v = await asyncio.to_thread(library.retrim, tag, parse_time(b.get("start")), parse_time(b.get("length")))
        except KeyError:
            return JSONResponse({"error": "no such voice"}, 404)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, 400)
        return added(v)

    @app.post("/__local/api/voices/{tag}/duplicate")
    async def duplicate(tag: str, request: Request):
        b = await request.json()
        try:
            v = await asyncio.to_thread(library.duplicate, tag, str(b.get("tag", "")), str(b.get("name", "")))
        except KeyError:
            return JSONResponse({"error": "no such voice"}, 404)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, 400)
        return added(v)

    @app.post("/__local/api/moderation")
    async def set_moderation(request: Request):
        if request.headers.get("host") not in LOCAL_HOSTS:
            return JSONResponse({"error": "the filter can only be changed on the stream PC"}, 403)
        b = await request.json()

        def split(x):
            return [w.strip() for w in re.split(r"[,\n]", str(x or "")) if w.strip()]
        moderation.save(bool(b.get("enabled", True)), bool(b.get("listen_back", True)), split(b.get("block")),
                        split(b.get("allow")), b.get("disabled"))
        return moderation.view()

    @app.post("/__local/api/pronunciations")
    async def set_pronunciations(request: Request):
        b = await request.json()
        entries = b.get("entries")
        if not isinstance(entries, dict):
            return JSONResponse({"error": "bad list"}, 400)
        for word, say in entries.items():  # the list must not become a way around the word filter
            hit = moderation.check_text(str(say)) or moderation.check_text(str(word))
            if hit:
                return JSONResponse({"error": f"'{word}' -> '{say}' isn't allowed ({hit})"}, 400)
        await asyncio.to_thread(pron.save, entries)
        return {"entries": pron.map}

    @app.post("/__local/api/ttsm/link")
    async def ttsm_link(request: Request):
        if request.headers.get("host") not in LOCAL_HOSTS:
            return JSONResponse({"error": "link TTS.Monster on the stream PC"}, 403)
        link = parse_overlay(str((await request.json()).get("url", "")))
        if not link:
            return JSONResponse({"error": "that isn't a TTS.Monster overlay URL"}, 400)
        ttsm.remember(*link)
        threading.Thread(target=refresh_ttsm_voices, kwargs={"max_age": 0}, daemon=True).start()
        return {"ok": True}

    @app.get("/__local/api/ttsm/voices")
    def ttsm_voices():
        copied = {v["source_ttsm"]: v["tag"] for v in library.voices.values() if v["source_ttsm"]}
        if ttsm.ready():
            refresh_ttsm_voices(max_age=300)
        names = sorted(mixer.ttsm_voices)
        return {"linked": ttsm.ready(), "chars_per_voice": sum(len(x) + 2 for x in SAMPLE_LINES),
                "voices": [{"name": n, "copied_as": copied.get(n), "usable": TTSMonster.usable(n)} for n in names]}

    @app.post("/__local/api/ttsm/copy")
    async def ttsm_copy(request: Request):
        if request.headers.get("host") not in LOCAL_HOSTS:
            return JSONResponse({"error": "copying uses TTS.Monster characters, so it's started on the stream PC"}, 403)
        if copy_job["state"] == "running":
            return JSONResponse({"error": "a copy is already running"}, 409)
        if not ttsm.ready():
            return JSONResponse({"error": "load the overlay in OBS through Local Voices first (or paste its URL in Getting started)"}, 400)
        names = [str(n).lower() for n in (await request.json()).get("voices", [])
                 if str(n).lower() in mixer.ttsm_voices and TTSMonster.usable(str(n))][:50]
        if not names:
            return JSONResponse({"error": "pick at least one TTS.Monster voice"}, 400)
        threading.Thread(target=copy_ttsm_voices, args=(names,), daemon=True).start()
        return {"ok": True, "count": len(names)}

    @app.get("/__local/voice/{tag}/ttsm/{i}.wav")
    def ttsm_sample(tag: str, i: int):
        p = library.samples_dir(tag) / f"{int(i)}.wav"
        return FileResponse(p, media_type="audio/wav") if library.get(tag) and p.exists() else JSONResponse({}, 404)

    @app.post("/__local/api/sounds")
    async def add_sound(file: UploadFile = File(...), name: str = Form(""), start: str = Form("0"),
                        length: str = Form(""), volume: float = Form(0.0)):
        tmp = None
        try:
            tmp = await save_upload(file)
            out = await asyncio.to_thread(sfx.add, tmp, name or Path(file.filename or "sound").stem,
                                          parse_time(start), parse_time(length), volume)
            pages.mark_dirty()
            return out
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, 400)
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)

    @app.post("/__local/api/sounds/link")
    async def add_sound_from_link(request: Request):
        b = await request.json()
        url = str(b.get("url", "")).strip()
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if not (url.startswith(("https://", "http://")) and any(host == d or host.endswith("." + d) for d in LINK_HOSTS)):
            return JSONResponse({"error": "paste a YouTube, Twitch, TikTok, X or Instagram link"}, 400)
        work = Path(tempfile.mkdtemp(prefix="lv-sfx-"))
        try:
            src = await asyncio.to_thread(download_link, url, work)
            out = await asyncio.to_thread(sfx.add, src, str(b.get("name", "")), parse_time(b.get("start")),
                                          parse_time(b.get("length") or 5), float(b.get("volume") or 0))
            pages.mark_dirty()
            return out
        except Exception as exc:
            return JSONResponse({"error": str(exc)[:300]}, 400)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    @app.post("/__local/api/sounds/{name}")
    async def edit_sound(name: str, request: Request):
        try:
            sfx.update(name, float((await request.json()).get("volume_db", 0)))
        except KeyError:
            return JSONResponse({"error": "no such sound"}, 404)
        return {"ok": True}

    @app.delete("/__local/api/sounds/{name}")
    def delete_sound(name: str):
        try:
            sfx.delete(name)
        except KeyError:
            return JSONResponse({"error": "no such sound"}, 404)
        pages.mark_dirty()
        return {"ok": True}

    @app.get("/__local/sound/{name}.wav")
    def sound_file(name: str):
        if name not in sfx.names():
            return JSONResponse({}, 404)
        return FileResponse(sfx.path(name), media_type="audio/wav", headers={"Cache-Control": "no-store"})

    @app.get("/__local/api/history")
    def history_list(q: str = "", offset: int = 0, state: str = ""):
        return history.query(q, max(0, offset), 50, state)

    @app.get("/__local/history/{day}/{name}")
    def history_audio(day: str, name: str):
        p = (HISTORY_DIR / Path(day).name / Path(name).name)
        return FileResponse(p, media_type="audio/mpeg") if p.exists() and p.suffix == ".mp3" else JSONResponse({}, 404)

    @app.post("/__local/api/history/clear")
    def history_clear(request: Request):
        if request.headers.get("host") not in LOCAL_HOSTS:
            return JSONResponse({"error": "clearing history is done on the stream PC"}, 403)
        history.clear()
        return {"ok": True}

    @app.post("/__local/api/moderation/test")
    async def test_moderation(request: Request):
        text = str((await request.json()).get("text", ""))[:500]
        return {"blocked": moderation.check_text(text)}

    @app.post("/__local/api/rescan")
    async def rescan():
        await asyncio.to_thread(library.scan)
        queue_previews()
        pages.mark_dirty()
        return {"voices": len(library.voices)}

    @app.post("/__local/api/say")
    async def say(request: Request):
        """Test a line with the slider/effect values on screen (saved or not). Sound cues work too."""
        b = await request.json()
        tag, text = str(b.get("tag", "")), str(b.get("text", "")).strip()[:256]
        v = library.get(tag)
        if v is None or not text:
            return JSONResponse({"error": "pick a voice and type something"}, 400)
        voice = {**v, **{k: b[k] for k in SAMPLER if k in b}, "fx": clean_fx({**v["fx"], **(b.get("fx") or {})})}
        seed = b.get("seed")
        t = time.time()
        try:
            wav = await asyncio.wrap_future(gpu.submit(
                PRIO_TEST, mixer._local_audio, tag, text, voice, int(seed) if seed not in (None, "") else None, label=f"test {tag}"))
        except Exception as exc:
            return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, 500)
        TESTS.mkdir(parents=True, exist_ok=True)
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{tag}-{uuid.uuid4().hex[:6]}.wav"
        sf.write(str(TESTS / name), with_lead(wav, engine.sample_rate), engine.sample_rate, subtype="PCM_16")
        return {"url": f"/__local/tests/{name}", "seconds": round(len(wav) / engine.sample_rate, 2),
                "took": round(time.time() - t, 1)}

    @app.get("/__local/tests/{name}")
    def test_file(name: str):
        p = TESTS / Path(name).name
        return FileResponse(p, media_type="audio/wav") if p.exists() else JSONResponse({}, 404)

    @app.post("/__local/api/config")
    async def set_config(request: Request):
        b = await request.json()
        section, changes = b.get("section"), dict(b.get("changes") or {})
        # Settings that hold credentials or decide where links go are only editable on the stream PC itself.
        local = request.headers.get("host") in LOCAL_HOSTS and "cf-connecting-ip" not in request.headers
        allowed = {"clips": None, "pages": {"title", "rules"}, "remote": set(), "twitch": set(), "behavior": set(),
                   "history": set()}
        if local:
            allowed.update(pages=None, twitch={"client_id"}, behavior=None, history=None, remote={"enabled"})
        if section not in allowed:
            return JSONResponse({"error": "bad section"}, 400)
        if allowed[section] is not None and not set(changes) <= allowed[section]:
            return JSONResponse({"error": "that setting can only be changed on the stream PC"}, 403)
        if section == "clips" and not local:
            changes.pop("webhook", None)
        for k in ("webhook",):
            if changes.get(k) and not WEBHOOK_RE.match(str(changes[k]).strip()):
                return JSONResponse({"error": "That doesn't look like a Discord webhook URL"}, 400)
        if section == "pages" and "project" in changes:
            changes["project"] = re.sub(r"[^a-z0-9-]", "-", str(changes["project"]).lower()).strip("-")[:50]
        if section == "pages" and changes.get("token") in ("", None, True):
            changes.pop("token", None)  # blank box = keep the saved token
        try:
            config.update(section, changes)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, 400)
        if section == "behavior":
            engine.max_seconds = float(config["behavior"]["max_seconds"])
        if section == "history":
            threading.Thread(target=history.purge, daemon=True).start()
        if section in ("pages", "remote"):
            pages.mark_dirty()
            if section == "pages" and tunnel.url:
                pages.set_tunnel(tunnel.url)
        return {"ok": True}

    @app.post("/__local/api/pages/publish")
    async def publish_now(request: Request):
        if request.headers.get("host") not in LOCAL_HOSTS:
            return JSONResponse({"error": "publishing is done from the stream PC"}, 403)
        if not pages.ready():
            return JSONResponse({"error": "fill in the Cloudflare account ID, project name and token first"}, 400)
        try:
            url = await asyncio.to_thread(pages.publish)
            return {"url": url}
        except Exception as exc:
            config.update("pages", {"last_error": str(exc)[:300]})
            return JSONResponse({"error": str(exc)[:300]}, 400)

    @app.post("/__local/api/remote/reset")
    def remote_reset(request: Request):
        if request.headers.get("host") not in LOCAL_HOSTS:
            return JSONResponse({"error": "reset the link on the stream PC"}, 403)
        config.update("remote", {"key": secrets.token_urlsafe(18)})
        if tunnel.url:
            threading.Thread(target=post_mod_link, daemon=True).start()
            if pages.ready():
                pages.set_tunnel(tunnel.url)
        return {"ok": True}

    @app.post("/__local/api/twitch/{action}")
    async def twitch(action: str, request: Request):
        local = request.headers.get("host") in LOCAL_HOSTS
        try:
            if not local:
                raise RuntimeError("Twitch settings and tests are only on the stream PC")
            if action == "connect":
                return clipper.connect_start()
            if action == "disconnect":
                clipper.disconnect()
                return {"ok": True}
            if action == "channel":
                clipper.set_broadcaster(str((await request.json()).get("login", "")))
                clipper.broadcaster_id()
                return {"ok": True}
            if action == "test":
                return {"edit_url": await asyncio.to_thread(clipper.test_clip)}
            if action == "webhook-test":
                hook = config["clips"]["webhook"]
                if not hook:
                    raise RuntimeError("add the clips webhook first")
                clipper.post_discord(hook, "✅ Local Voices can post here. TTS clips will show up in this channel.")
                return {"ok": True}
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, 400)
        return JSONResponse({"error": "unknown action"}, 404)

    selftest_calls: list = []

    @app.get("/__local/selftest/calls")
    def selftest_calls_view():
        return selftest_calls if SELFTEST else JSONResponse({}, 404)

    if SELFTEST:  # test-only: fake overlay page + fake TTS.Monster audio (no real TTS.Monster calls)
        @app.get("/__local/selftest")
        def selftest_page():
            return HTMLResponse((ROOT / "tests" / "overlay-sim.html").read_text(encoding="utf-8"))

        @app.get("/__local/selftest/ttsm.wav")
        def selftest_audio():
            import numpy as np
            from mixer import wav_bytes

            t = np.arange(int(1.5 * 24000)) / 24000
            return Response(wav_bytes((0.2 * np.sin(2 * np.pi * 440 * t)).astype(np.float32), 24000), media_type="audio/wav")

        @app.post("/__local/selftest/wutface")
        async def selftest_wutface(request: Request):
            return {"status": 200, "message": {"voices": ["brian", "dagoth", "gordon", "diana"],
                                               "customVoices": [{"name": "Gassy", "token": "SECRET"}], "providerToken": "SECRET"}}

        @app.post("/__local/selftest/generateTTS")
        async def selftest_generate(request: Request):
            b = await request.json()
            selftest_calls.append(b["data"]["message"])
            msg = urllib.parse.quote(str(b["data"]["message"]))
            return {"result": {"link": f"http://127.0.0.1:{PORT}/__local/selftest/voice.wav?m={msg}"}}

        @app.get("/__local/selftest/voice.wav")
        def selftest_voice():
            p = library.preview_path("gassy")  # stands in for "TTS.Monster's audio" in tests
            return FileResponse(p, media_type="audio/wav") if p.exists() else selftest_audio()

        @app.get("/__local/selftest/site")
        def selftest_site():
            return HTMLResponse(pages.build_files()["index.html"].decode("utf-8"))

    # ----- TTS.Monster overlay + its assets -----
    @app.get("/overlay/{rest:path}")
    def overlay(rest: str):
        link = parse_overlay("/overlay/" + rest)
        if link:
            ttsm.remember(*link)
        html, _, code = upstream_get("/")
        if code != 200:
            return PlainTextResponse("TTS.Monster's overlay page could not be loaded. Put the original "
                                     "https://tts.monster/overlay/... URL back in OBS for now.", 502)
        page = html.decode("utf-8")
        if 'id="root"' not in page:
            return PlainTextResponse("TTS.Monster's page changed shape; put the original overlay URL back in OBS.", 502)
        page = re.sub(r"<head>", '<head><script src="/__local/hook.js"></script>', page, count=1, flags=re.I)
        return Response(page, media_type="text/html", headers={"Cache-Control": "no-store"})

    @app.get("/{path:path}")
    def assets(path: str, request: Request):
        if path.startswith("__local") or ".." in path:
            return JSONResponse({"error": "not found"}, 404)
        full = "/" + path + (("?" + request.url.query) if request.url.query else "")
        content, kind, code = upstream_get(full)
        return Response(content, status_code=code, media_type=kind.split(";")[0],
                        headers={"Cache-Control": "public, max-age=600" if code == 200 else "no-store"})

    return app


class _Tee:
    """Console output also goes to data/server.log (handy when something went wrong while nobody watched)."""
    def __init__(self, stream, path: Path):
        self.stream, self.file = stream, open(path, "a", encoding="utf-8", buffering=1)

    def write(self, text):
        try:
            self.stream.write(text)
        except Exception:
            pass
        self.file.write(text)

    def isatty(self):
        return self.stream.isatty()

    def __getattr__(self, name):  # encoding, fileno, ... come from the real console
        return getattr(self.stream, name)

    def flush(self):
        for f in (self.stream, self.file):
            try:
                f.flush()
            except Exception:
                pass


_shut = threading.Event()


def shutdown() -> None:
    """Runs once, whether the app is stopped with Ctrl+C or its window is simply closed."""
    if _shut.is_set():
        return
    _shut.set()
    print("Stopping…", flush=True)
    PID_FILE.unlink(missing_ok=True)
    tunnel.stop()
    mark_mod_link_offline()
    if pages.ready() and pages.tunnel_url:  # point the pages.dev mod link at the "not running" page
        pages.tunnel_url = None
        try:
            pages.publish()
        except Exception:
            pass


def _on_console_event(event: int) -> bool:
    # Windows gives a closing console ~5 s; enough to update the Discord message and stop the tunnel.
    if event in (0, 1, 2, 5, 6):  # Ctrl+C, Ctrl+Break, window closed, log off, shut down
        shutdown()
    return False


def install_close_handler() -> None:
    """Must run after uvicorn has installed its signal handlers: Windows calls the newest handler first,
    and uvicorn's returns "handled", after which a closing window kills the process."""
    if os.name != "nt":
        return
    import ctypes

    global _handler_ref  # keep a reference or Windows calls freed memory
    _handler_ref = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)(_on_console_event)
    ctypes.windll.kernel32.SetConsoleCtrlHandler(_handler_ref, True)


def main() -> None:
    log = ROOT / "data" / "server.log"
    if log.exists() and log.stat().st_size > 2_000_000:
        log.replace(log.with_suffix(".old.log"))
    sys.stdout = _Tee(sys.stdout, log)
    sys.stderr = _Tee(sys.stderr, log)
    print(f"\n===== Local Voices starting {time.strftime('%Y-%m-%d %H:%M:%S')} =====", flush=True)
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", PORT)) == 0:
            print(f"Port {PORT} is already in use. Is Local Voices (or the old Breeze donations app) already running?")
            sys.exit(3)
    if os.name == "nt":
        import ctypes

        # Below-normal CPU priority: the game and OBS win any fight for the processor.
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)
    STOP_REQUEST.unlink(missing_ok=True)
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")  # lets an update stop exactly this copy
    engine.load_in_background()
    threading.Thread(target=lambda: (engine.wait(), queue_previews(), moderation.warm()), daemon=True).start()
    threading.Thread(target=housekeeping, daemon=True).start()
    if ttsm.ready():
        threading.Thread(target=refresh_ttsm_voices, kwargs={"max_age": 0}, daemon=True).start()
    if config["remote"]["enabled"] and not NO_REMOTE:
        tunnel.start()
    print(f"Dashboard:   http://127.0.0.1:{PORT}/__local/", flush=True)
    print(f"OBS overlay: your TTS.Monster overlay URL with https://tts.monster swapped for http://127.0.0.1:{PORT}", flush=True)
    try:
        uvicorn.Server(uvicorn.Config(create_app(), host="127.0.0.1", port=PORT, log_level="warning")).run()
    finally:
        shutdown()


if __name__ == "__main__":
    main()
