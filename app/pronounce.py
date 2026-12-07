"""Pronunciation fixes: words the voice model says wrong get respelled before generation ("creo" -> "kree oh").

Only the local voices use this list (TTS.Monster's voices read the message as sent). Whole words, any
capitalisation; keys can be several words. Stored in data/pronunciations.json and editable in the dashboard.
"""
from __future__ import annotations

import json
import re
import threading

from engine import ROOT

PATH = ROOT / "data" / "pronunciations.json"
# Starting list: Twitch slang and emotes that TTS engines tend to read as nonsense. All editable.
DEFAULTS = {
    "creo": "kree oh",
    "gg": "gee gee",
    "ggs": "gee gees",
    "lol": "lawl",
    "lmao": "el mao",
    "omg": "oh em gee",
    "wtf": "double you tee eff",
    "brb": "be right back",
    "irl": "in real life",
    "tts": "tee tee ess",
    "kekw": "kek double you",
    "omegalul": "omega lul",
    "lul": "lul",
    "monkas": "monka ess",
    "pogchamp": "pog champ",
    "pogu": "pog you",
    "sadge": "sadj",
    "copium": "cope ee um",
    "hopium": "hope ee um",
    "pepega": "peh peh ga",
    "ez": "ee zee",
    "ngl": "not gonna lie",
    "fr": "for real",
    "imo": "in my opinion",
    "afk": "ay eff kay",
    "pov": "pee oh vee",
    "npc": "en pee see",
    "w": "dub",
    "l": "ell",
}
MAX_ENTRIES = 1000


class Pronunciations:
    def __init__(self):
        self.lock = threading.Lock()
        self.map: dict[str, str] = {}
        self._rx = None
        self.load()

    def load(self) -> None:
        try:
            d = json.loads(PATH.read_text(encoding="utf-8"))
            entries = d.get("entries", d) if isinstance(d, dict) else {}
        except Exception:
            entries = dict(DEFAULTS)
        self._set(entries)

    def _set(self, entries: dict) -> None:
        clean = {}
        for k, v in list(entries.items())[:MAX_ENTRIES]:
            k = " ".join(str(k).lower().split())[:60]
            v = " ".join(str(v).split())[:120]
            if k and v and k != v.lower():
                clean[k] = v
        with self.lock:
            self.map = clean
            keys = sorted(clean, key=len, reverse=True)  # longest first: "pog champ" before "pog"
            self._rx = re.compile(r"(?<![\w'])(" + "|".join(re.escape(k).replace(r"\ ", r"\s+") for k in keys) + r")(?![\w'])",
                                  re.I) if keys else None

    def save(self, entries: dict) -> None:
        self._set(entries)
        PATH.parent.mkdir(exist_ok=True)
        tmp = PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({"entries": self.map}, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(PATH)

    def apply(self, text: str) -> str:
        with self.lock:
            rx, mp = self._rx, self.map
        if rx is None:
            return text
        return rx.sub(lambda m: mp.get(" ".join(m.group(1).lower().split()), m.group(1)), text)
