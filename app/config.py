"""data/config.json: settings + Twitch tokens. Never leaves this PC (package.ps1 leaves data/ out)."""
from __future__ import annotations

import copy
import json
import threading

from engine import ROOT

PATH = ROOT / "data" / "config.json"
DEFAULTS = {
    # Remote dashboard link (Cloudflare quick tunnel). The link carries a key. Each new link replaces the
    # previous message in the mod channel (the webhook is fixed in server.py).
    "remote": {"enabled": True, "key": "", "message_id": ""},
    # Public voices page on Cloudflare Pages (static: no visitor limit).
    "pages": {"enabled": True, "account_id": "", "project": "tts-voices", "token": "", "title": "TTS voices",
              "rules": "", "url": "", "last_sync": 0.0, "last_error": ""},
    # What happens when local voices can't keep up (GPU busy/broken): "default_voice" = TTS.Monster reads the
    # text in its default voice; "skip" = drop that TTS. max_seconds caps one voice part (runaway glitches).
    "behavior": {"fallback": "default_voice", "max_seconds": 40.0},
    # The TTS.Monster overlay link's user id + key (from OBS loading the overlay through this app). Local only.
    "ttsm": {"user_id": "", "key": "", "provider": "streamlabs"},
    # Saved TTS history (messages + audio). days = auto-delete after this many days; 0 = keep forever.
    "history": {"days": 7.0, "audio": True},
    "clips": {
        "enabled": False, "webhook": "", "mode": "auto",  # auto = from the VOD when one is recording, else live
        "lead": 1.0,  # seconds before the TTS starts
        "tail": 1.5,  # seconds after it ends
        "sync": 0.0,  # shift every clip later (+) or earlier (-) if they come out early/late
        "vod_wait": 45, "only_local": False, "min_seconds": 0.0,
        "title": "{name}: {text}",
    },
    "twitch": {"client_id": "", "access_token": "", "refresh_token": "", "expires_at": 0, "user_id": "", "login": "",
               "broadcaster_login": "", "broadcaster_id": ""},
}
_lock = threading.RLock()


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        elif k in out:
            out[k] = v
    return out


class Config:
    def __init__(self):
        PATH.parent.mkdir(exist_ok=True)
        saved = {}
        if PATH.exists():
            try:
                saved = json.loads(PATH.read_text(encoding="utf-8"))
            except Exception:  # keep the broken file for inspection instead of silently losing settings
                PATH.replace(PATH.with_suffix(".broken.json"))
                print("data/config.json was unreadable; saved it as config.broken.json and started fresh", flush=True)
        try:  # settings shipped with the kit (package.ps1): webhook, Pages account... never tokens of the sender
            preset = json.loads((ROOT / "setup" / "preset.json").read_text(encoding="utf-8-sig"))
        except Exception:
            preset = {}
        self.data = _merge(_merge(DEFAULTS, preset), saved)
        if not PATH.exists():
            self.save()

    def __getitem__(self, section: str) -> dict:
        return self.data[section]

    def update(self, section: str, changes: dict) -> None:
        with _lock:
            cur = self.data[section]
            for k, v in changes.items():
                if k not in cur:
                    continue
                d = DEFAULTS[section].get(k)
                if isinstance(d, bool):
                    v = bool(v)
                elif isinstance(d, (int, float)) and not isinstance(d, bool):
                    v = type(d)(float(v))
                elif isinstance(d, str):
                    v = "" if v is None else str(v).strip()
                cur[k] = v
            self.save()

    def save(self) -> None:
        with _lock:
            tmp = PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=1), encoding="utf-8")
            tmp.replace(PATH)

    def public_view(self, remote: bool = False) -> dict:
        d = copy.deepcopy(self.data)
        t = d["twitch"]
        for k in ("access_token", "refresh_token"):
            t[k] = bool(t[k])
        d["pages"]["token"] = bool(d["pages"]["token"])
        d["remote"].pop("key", None)
        d["remote"].pop("message_id", None)
        d["ttsm"] = {"linked": bool(d["ttsm"]["user_id"] and d["ttsm"]["key"])}  # the key itself never leaves
        if remote:  # mods see that things are set up, never the webhook URLs or account details
            d["clips"]["webhook"] = bool(d["clips"]["webhook"])
            d["pages"]["account_id"] = ""
            t["client_id"] = bool(t["client_id"])
        return d
