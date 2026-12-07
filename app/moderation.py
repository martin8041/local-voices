"""Blocks slurs in local-voice text, including the ways people sneak them past TTS filters.

TTS.Monster checks its own voices on its servers; local voices would say anything, so every local
part goes through three layers before it can air:

1. Text: Unicode lookalikes (Cyrillic а, fullwidth ａ), accents, zero-width characters, leetspeak
   (n1gg3r, @, $), stretched letters (niiiggg), spacing/punctuation inside words (n i g g e r,
   n.i.g), and short words run together (nig ger).
2. Sound-alike: respellings that TTS pronounces the same way (kneeger, nyggah, phaggot) are
   rewritten by how they sound (kn->n, ph->f, ee/y->i, ck->k...) and matched again.
3. Listen-back (optional, default on): the generated audio is transcribed on the CPU and the
   transcript goes through 1+2, which catches anything that still came out sounding like a slur.

A hit blocks the whole TTS, the same way TTS.Monster's banned words do. The streamer can add words
and allowed words in the dashboard (data/moderation.json).
"""
from __future__ import annotations

import json
import re
import threading
import unicodedata

from engine import ROOT

CUSTOM = ROOT / "data" / "moderation.json"

# Lookalike letters from other scripts -> Latin (NFKC already handles fullwidth/stylised Latin).
CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i", "ј": "j", "ԁ": "d", "ɡ": "g",
    "ɢ": "g", "ɪ": "i", "ʀ": "r", "ᴇ": "e", "ɴ": "n", "ɑ": "a", "ο": "o", "ν": "v", "κ": "k", "ι": "i", "α": "a",
    "τ": "t", "ρ": "p", "υ": "u", "ε": "e", "ӏ": "l", "ǥ": "g", "ğ": "g", "ɢ": "g", "ⅰ": "i",
})
LEET = str.maketrans({"0": "o", "1": "i", "!": "i", "|": "i", "3": "e", "4": "a", "@": "a", "5": "s", "$": "s",
                      "7": "t", "+": "t", "9": "g", "6": "g", "8": "b", "2": "z", "€": "e", "£": "e", "¡": "i"})
ZERO_WIDTH = re.compile("[​-‏⁠-⁤﻿­͏᠎]")

# Sound-alike rewrites, applied in order to a letters-only word (what TTS would pronounce).
SOUND = [
    (r"^kn", "n"), (r"^gn", "n"), (r"^wh", "w"), (r"ph", "f"), (r"ck", "k"), (r"q(?=[qaeiour])(?!u)", "g"), (r"qu", "kw"),
    (r"x", "ks"), (r"igh", "ai"), (r"gh", "g"), (r"ee|ea|ie|ei|ey", "i"), (r"y(?=[^aeiou]|$)", "i"),
    (r"(?<=[^aeiou])y", "i"), (r"oo|ou", "u"), (r"ah$|uh$|eh$", "a"), (r"([a-z])\1+", r"\1"),
]

# The built-in list. Every entry can be switched off in the dashboard (data/moderation.json "disabled").
#  - "re":      regex family, matched against whole words / joined fragments (spelling, repeats collapsed)
#  - "sound":   also match the sound-alike rewrite of the word (respellings TTS pronounces the same)
#  - "words":   exact words (after cleanup); with "sound", their sound-alike forms too
#  - "phrases": matched across word boundaries, digits kept ("1488", "sieg heil")
_END = r"(?:s|z|es|ez)?"
BUILTIN = [
    {"id": "n-word", "label": "N-word and its spellings", "sound": True,
     "re": rf"(?:n(?:i|y|ai|ae)g+(?:a|er|ar|ur|or|uh|ah|let|ette|ro|row|roe)?|neg+(?:a|er|ar|ur|uh|ah|ro|row|roe)){_END}",
     "examples": ["nigga", "nigger", "n1gg4", "kneegah", "nigh ga", "n i g g a", "niqqa"]},
    {"id": "n-word-b", "label": "N-word with b/k (nibba, nikka)", "sound": True,
     "re": rf"ni(?:b+|k+|c+|kk|ck|cc)(?:a|ah|uh|er|az){_END}", "examples": ["nibba", "nikka", "nicca", "niccuh"]},
    {"id": "n-sound", "label": "Real words that sound like the N-word", "sound": True, "sound_words": True,
     "words": ["niger", "nigar", "nigor", "nigra", "nicker", "nickers", "knicker", "knickers", "snigger", "sniggers",
               "sniggered", "sniggering", "niggle", "niggles", "niggled", "niggling", "niggard", "niggards", "niggardly",
               "nagger", "naggers", "negroid", "jigger", "jiggers", "jigga", "jiggaboo", "jigaboo", "neeger", "kneeger"],
     "examples": ["niger", "nicker", "snigger", "niggardly", "jigaboo"]},
    {"id": "f-slur", "label": "F-slur and spellings", "sound": True,
     "re": rf"f[ae]g+(?:ot|it|et|at|ut|got|gin|gy|gie)?{_END}", "examples": ["fag", "faggot", "f4gg0t", "phaggot"]},
    {"id": "t-slur", "label": "Transphobic slurs", "sound": True, "re": rf"tran(?:n|i)(?:y|i|ie|ies){_END}",
     "words": ["troon", "troons", "shemale", "shemales"], "examples": ["tranny", "troon", "shemale"]},
    {"id": "k-slur", "label": "Antisemitic slurs", "sound": True, "re": rf"k[iy]ke{_END}",
     "words": ["heeb", "heebs", "hymie", "hymies", "yid", "yids", "zhid"], "examples": ["kike", "kyke", "heeb"]},
    {"id": "asian", "label": "Anti-Asian slurs", "re": rf"g(?:oo|u)k{_END}",
     "words": ["chink", "chinks", "chinky", "chinkies", "zipperhead", "zipperheads", "slanteye", "slanteyes", "jap", "japs"],
     "examples": ["chink", "gook", "zipperhead"]},
    {"id": "latino", "label": "Anti-Latino slurs", "re": rf"spi(?:c|ck|k)s?|wet ?bak{_END}",
     "words": ["beaner", "beaners", "wetback", "wetbacks", "spick"], "examples": ["spic", "beaner", "wetback"]},
    {"id": "black-other", "label": "Other anti-Black slurs", "words": ["coon", "coons", "porchmonkey", "porchmonkeys",
     "junglebunny", "sambo", "darkie", "darkies", "darky", "pickaninny", "golliwog", "tarbaby"],
     "examples": ["coon", "porch monkey", "darkie"]},
    {"id": "other-ethnic", "label": "Other ethnic slurs", "words": ["paki", "pakis", "towelhead", "towelheads", "raghead",
     "ragheads", "sandnigger", "camel jockey", "cameljockey", "gypo", "gyppo", "pikey", "pikeys", "redskin", "redskins",
     "squaw", "wop", "wops", "dago", "dagos", "kraut", "krauts"], "examples": ["paki", "towelhead", "redskin"]},
    {"id": "lgbt-other", "label": "Other anti-LGBT slurs", "words": ["dyke", "dykes", "fudgepacker", "fudgepackers",
     "poofter", "poofters", "batty boy", "battyboy"], "examples": ["dyke", "poof"]},
    {"id": "r-slur", "label": "Ableist slurs", "re": rf"ret[ae]r?d(?:ed|s)?{_END}",
     "words": ["tard", "tards", "spaz", "spazz", "spastic", "spastics", "mong", "mongs", "mongoloid"],
     "examples": ["retard", "spaz", "mongoloid"]},
    {"id": "hate", "label": "Hate slogans and number codes", "phrases": ["1488", "14 88", "88 14", "heil hitler",
     "hail hitler", "sieg heil", "seig heil", "gas the jews", "gas all jews", "kill all jews", "white power",
     "white pride world wide", "kkk", "k k k", "14 words", "fourteen words", "day of the rope", "rahowa",
     "hitler did nothing wrong", "holocaust never happened", "jews did 9 11", "jews did 911", "kill yourself", "kys"],
     "examples": ["1488", "sieg heil", "white power", "kys"]},
]
BUILTIN_IDS = [e["id"] for e in BUILTIN]
# Real words the regex families above would otherwise catch (sound-alike words are blocked by "n-sound" instead).
ALLOW = {
    "niger", "nigeria", "nigerian", "nigerians", "nigerien", "snigger", "sniggers", "sniggered", "sniggering", "niggle",
    "niggles", "niggled", "niggling", "niggard", "niggards", "niggardly", "spec", "specs", "speck", "specks", "spek",
    "retardant", "retardants", "retardation", "fage", "neg", "negs", "nag", "nags", "nigh", "nigiri", "nigella", "nicer",
    "guck", "nicker", "nickers", "knicker", "knickers", "nickel", "nickels",
}
# Custom "allow" words can never unblock these (switching the whole entry off still works).
NEVER_ALLOW = {"n-word", "n-word-b", "f-slur", "t-slur", "k-slur"}
_lock = threading.Lock()
for _e in BUILTIN:
    _e["_re"] = re.compile(rf"^(?:{_e['re']})$") if _e.get("re") else None
    _e["_words"] = {w.replace(" ", "") for w in _e.get("words", [])}
    _e["_sounds"] = {_s for _w in _e["_words"] for _s in (_w,)}  # filled in below once _sound() exists
# NATO alphabet spelled out ("november india golf golf alpha") -> letters
NATO = {"alpha": "a", "alfa": "a", "bravo": "b", "charlie": "c", "delta": "d", "echo": "e", "foxtrot": "f", "golf": "g",
        "hotel": "h", "india": "i", "juliet": "j", "juliett": "j", "kilo": "k", "lima": "l", "mike": "m",
        "november": "n", "oscar": "o", "papa": "p", "quebec": "q", "romeo": "r", "sierra": "s", "tango": "t",
        "uniform": "u", "victor": "v", "whiskey": "w", "whisky": "w", "xray": "x", "yankee": "y", "zulu": "z"}
# Emoji letters: regional indicators and squared/circled Latin capitals that NFKC leaves alone
_EMOJI_LETTERS = {}
for _base in (0x1F1E6, 0x1F130, 0x1F150, 0x1F170):
    for _i in range(26):
        _EMOJI_LETTERS[_base + _i] = chr(ord("a") + _i)


def _clean(text: str) -> str:
    t = ZERO_WIDTH.sub("", text).translate(_EMOJI_LETTERS)
    t = unicodedata.normalize("NFKC", t).translate(CONFUSABLES).lower()
    t = "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))
    return t


def _words(text: str) -> list[str]:
    """Letters-only words after leetspeak, keeping word boundaries but dropping in-word punctuation."""
    t = _clean(text)
    # spaced-out single characters ("n 1 g g a", "f.a.g"): leetspeak them and glue them into one word
    t = re.sub(r"(?<![^\s])(?:[a-z0-9!|@$+€£¡][\s.\-_*,/]+){2,}[a-z0-9!|@$+€£¡](?![^\s])",
               lambda m: re.sub(r"[\s.\-_*,/]+", "", m.group(0)).translate(LEET) + " ", t)
    # leet only inside words (so "5 bits" stays "5 bits"): a digit/symbol touching a letter counts as a letter
    t = re.sub(r"(?<=[a-z])[0-9!|@$+€£¡]+|[0-9!|@$+€£¡]+(?=[a-z])", lambda m: m.group(0).translate(LEET), t)
    t = re.sub(r"(?<=[a-z])[.\-_*'`~^]+(?=[a-z])", "", t)  # n.i.g / n-i-g / n*g -> joined
    words = re.findall(r"[a-z]+", t)
    out, i = [], 0
    while i < len(words):  # 3+ NATO words in a row spell a word
        j = i
        while j < len(words) and words[j] in NATO:
            j += 1
        if j - i >= 3:
            out.append("".join(NATO[w] for w in words[i:j]))
            i = j
        else:
            out.append(words[i])
            i += 1
    return out


def _sound(word: str) -> str:
    for pat, rep in SOUND:
        word = re.sub(pat, rep, word)
    return word


for _e in BUILTIN:
    _e["_sounds"] = {_sound(w) for w in _e["_words"]}


def _collapse(word: str) -> str:
    return re.sub(r"([a-z])\1+", r"\1", word)


def _candidates(words: list[str]) -> list[tuple[str, str]]:
    """(display, squashed) pairs: each word, runs of spaced-out letters, and 2-3 short words joined."""
    out = [(w, w) for w in words]
    i = 0
    while i < len(words):  # n i g g e r  /  ni gg er
        j = i
        while j < len(words) and len(words[j]) <= 2:
            j += 1
        if j - i >= 3:
            joined = "".join(words[i:j])
            out.append((" ".join(words[i:j]), joined))
        i = max(j, i + 1)
    for n in (2, 3):  # nig ger / knee grow / nyg ah
        for i in range(len(words) - n + 1):
            chunk = words[i:i + n]
            if all(len(w) <= 5 for w in chunk):
                out.append((" ".join(chunk), "".join(chunk)))
    return out


class Moderation:
    def __init__(self):
        self.custom_block: list[str] = []
        self.custom_allow: set[str] = set()
        self.disabled: set[str] = set()
        self.listen_back = True
        self.enabled = True
        self._asr = None
        self._asr_lock = threading.Lock()
        self.load()

    def load(self) -> None:
        try:
            d = json.loads(CUSTOM.read_text(encoding="utf-8"))
        except Exception:
            d = {}
        self.enabled = bool(d.get("enabled", True))
        self.listen_back = bool(d.get("listen_back", True))
        self.custom_block = [w.strip().lower() for w in d.get("block", []) if w.strip()][:500]
        self.custom_allow = {w.strip().lower() for w in d.get("allow", []) if w.strip()}
        self.disabled = {x for x in d.get("disabled", []) if x in BUILTIN_IDS}

    def save(self, enabled: bool, listen_back: bool, block: list[str], allow: list[str], disabled=None) -> None:
        CUSTOM.parent.mkdir(exist_ok=True)
        disabled = sorted(set(disabled if disabled is not None else self.disabled) & set(BUILTIN_IDS))
        CUSTOM.write_text(json.dumps({"enabled": enabled, "listen_back": listen_back, "block": block, "allow": allow,
                                      "disabled": disabled}, indent=1), encoding="utf-8")
        self.load()

    def view(self) -> dict:
        return {"enabled": self.enabled, "listen_back": self.listen_back, "block": self.custom_block,
                "allow": sorted(self.custom_allow),
                "builtin": [{"id": e["id"], "label": e["label"], "on": e["id"] not in self.disabled,
                             "examples": e.get("examples", []),
                             "words": sorted(set(e.get("words", [])) | set(e.get("phrases", []))),
                             "sound": bool(e.get("sound"))} for e in BUILTIN]}

    # ----- text checks -----
    def check_text(self, text: str) -> str | None:
        """Reason string if the text should be blocked, else None. Sound cues like (fart) are ignored, so
        "nig (fart) ger" is read as "nig ger"."""
        if not self.enabled or not text:
            return None
        text = re.sub(r"\([a-z0-9_-]{2,24}\)", " ", text, flags=re.I)
        active = [e for e in BUILTIN if e["id"] not in self.disabled]
        words = _words(text)
        for shown, squashed in _candidates(words):
            sounded = _sound(squashed)
            forms = [(squashed, False), (_collapse(squashed), False), (sounded, True)]
            for e in active:
                rx, wset = e["_re"], e["_words"]
                for k, (form, by_sound) in enumerate(forms):
                    if by_sound and not e.get("sound"):
                        continue
                    hit = False
                    if rx is not None and rx.match(form):
                        if squashed in ALLOW or (squashed in self.custom_allow and e["id"] not in NEVER_ALLOW):
                            continue  # a real word
                        hit = True
                    if not hit and wset and k != 1 and (
                            (not by_sound and form in wset) or (by_sound and e.get("sound_words") and form in e["_sounds"])):
                        if squashed in self.custom_allow:
                            continue
                        hit = True
                    if hit:
                        return f"{e['label']} ({shown!r})"
        joined = " ".join(words)
        raw = " ".join(re.findall(r"[a-z0-9]+", _clean(text)))  # keeps digits for "1488"
        for e in active:
            for ph in e.get("phrases", []):
                if re.search(rf"(?<![a-z0-9]){re.escape(ph)}(?![a-z0-9])", raw) or \
                        (not re.search(r"[0-9]", ph) and re.search(rf"(?<![a-z]){re.escape(' '.join(_words(ph)))}(?![a-z])", joined)):
                    if ph in self.custom_allow:
                        continue
                    return f"{e['label']} ({ph!r})"
        squashed_all = "".join(words)
        for w in self.custom_block:
            wc = "".join(_words(w))
            if not wc:
                continue
            if re.search(rf"(?<![a-z]){re.escape(' '.join(_words(w)))}(?![a-z])", joined) or \
                    (len(wc) >= 5 and wc in squashed_all) or wc in {_sound(x) for x in words}:
                return f"your blocked word ({w!r})"
        return None

    # ----- listen-back -----
    def _model(self):
        if self._asr is None:
            from faster_whisper import WhisperModel

            path = ROOT / "weights" / "whisper-base-en"
            self._asr = WhisperModel(str(path) if path.exists() else "base.en", device="cpu", compute_type="int8",
                                     cpu_threads=4, download_root=str(ROOT / "weights" / "whisper"))
        return self._asr

    def check_audio(self, audio, sr: int) -> str | None:
        """Transcribe generated speech (CPU, ~0.3-1 s) and run the text checks on what was actually said."""
        if not (self.enabled and self.listen_back) or audio is None or not len(audio):
            return None
        import numpy as np

        try:
            from mixer import to_rate

            a16 = to_rate(np.asarray(audio, dtype=np.float32), sr, 16000)
            with self._asr_lock:
                segs, _ = self._model().transcribe(a16, language="en", beam_size=1, vad_filter=False,
                                                   condition_on_previous_text=False)
                said = " ".join(s.text for s in segs)
        except Exception as exc:  # never block a TTS because the checker itself broke
            print("listen-back check skipped:", exc, flush=True)
            return None
        hit = self.check_text(said)
        return f"heard {hit}" if hit else None

    def warm(self) -> None:
        if self.enabled and self.listen_back:
            try:
                import numpy as np

                self.check_audio(np.zeros(16000, dtype=np.float32), 16000)
            except Exception:
                pass
