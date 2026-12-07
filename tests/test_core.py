"""Unit tests that need no GPU or network: runtime\\venv\\Scripts\\python -m pytest -q tests"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from engine import split_text  # noqa: E402
from live import Live, parse_raw  # noqa: E402
from mixer import plan_message  # noqa: E402

LOCAL = {"gassy", "guptill"}
TTSM = {"gordon", "dagoth", "brian"}


def kinds(parts):
    return [(p["kind"], p.get("tag") or p.get("message"), p.get("text")) for p in parts]


def test_plan_passthrough_and_mixed():
    assert plan_message("gordon: hello dagoth: hi", LOCAL, TTSM) is None
    assert plan_message("plain message", LOCAL, TTSM) is None
    parts = plan_message("gordon: you fool gassy: no you (fart) dagoth: silence", LOCAL, TTSM)
    assert kinds(parts) == [("ttsm", "gordon: you fool", None), ("local", "gassy", "no you (fart)"),
                            ("ttsm", "dagoth: silence", None)]


def test_plan_untagged_lead_text_stays_ttsm_and_tag_is_case_insensitive():
    parts = plan_message("hi stream GASSY: hello", LOCAL, TTSM)
    assert kinds(parts) == [("ttsm", "hi stream", None), ("local", "gassy", "hello")]


def test_plan_unknown_word_colon_inside_local_text_is_kept():
    parts = plan_message("gassy: note: this is fine", LOCAL, TTSM)
    assert kinds(parts) == [("local", "gassy", "note: this is fine")]


def test_plan_before_voice_list_any_tag_ends_local_part():
    parts = plan_message("gassy: hi dagoth: yo", LOCAL, set())
    assert kinds(parts) == [("local", "gassy", "hi"), ("ttsm", "dagoth: yo", None)]


def test_split_text():
    assert split_text("short line") == ["short line"]
    long = " ".join(["This is a sentence that goes on a while."] * 20)
    chunks = split_text(long)
    assert len(chunks) > 1 and all(len(c) <= 300 for c in chunks)
    assert " ".join(chunks) == long
    blob = "E" * 900
    assert all(len(c) <= 300 for c in split_text(blob))


def test_parse_raw_shapes():
    assert parse_raw('{"name": "alice", "formatted_amount": "$5.00"}') == {"name": "alice", "amount": "$5.00"}
    assert parse_raw({"message": [{"name": "bob", "amount": 100}]}) == {"name": "bob", "amount": "100"}
    assert parse_raw("not json") == {"name": "", "amount": ""}


class FakeLib:
    def donation_tags(self):
        return LOCAL


class FakeMixer:
    library = FakeLib()
    ttsm_voices = TTSM

    def __init__(self):
        self.prefetched = []

    def prefetch(self, m):
        self.prefetched.append(m)


def test_live_flow_and_clip_callback():
    mx = FakeMixer()
    live = Live(mx)
    done = []
    live.on_finished.append(done.append)
    live.arrived({"type": "donation", "name": "alice", "amount": "$5", "message": "gassy: hi there"})
    live.arrived({"type": "bits", "name": "bob", "amount": "100", "message": "brian: plain"})
    assert mx.prefetched == ["gassy: hi there"]  # only local ones are generated early
    a = live.requested("gassy: hi there", "donation", "{}", local_job="abc")
    assert a["name"] == "alice" and a["local"] == ["gassy"]
    b = live.requested("brian: plain", "bits", "{}")
    live.got_link(b["id"], "https://storage.googleapis.com/x/y.wav?tok=1")
    t = time.time() * 1000
    live.playback("http://127.0.0.1:7861/__local/mix/abc.wav", "start", t, 3.0, None)
    live.playback("http://127.0.0.1:7861/__local/mix/abc.wav", "end", t + 3000, None, 3.0, "ended")
    live.playback("https://storage.googleapis.com/x/y.wav?tok=1", "start", t + 4000, 2.0, None)
    live.playback("https://storage.googleapis.com/x/y.wav?tok=1", "end", t + 5000, None, 1.0, "stopped")
    assert [d["name"] for d in done] == ["alice", "bob"]
    assert done[0]["state"] == "done" and done[1]["state"] == "skipped"
    snap = live.snapshot()
    assert [r["name"] for r in snap["recent"]] == ["bob", "alice"]


class FakeConfig(dict):
    def update(self, section, changes):
        self[section].update(changes)


def test_clip_window_and_vod_params(monkeypatch):
    import clips

    cfg = FakeConfig(clips={"enabled": True, "lead": 1.0, "tail": 1.5, "sync": 0.0, "mode": "auto", "vod_wait": 0,
                            "only_local": False, "min_seconds": 0, "title": "{name}: {text}", "webhook": ""},
                     twitch={"client_id": "c", "access_token": "a", "refresh_token": "r", "expires_at": 0,
                             "user_id": "42", "login": "me", "broadcaster_login": "me", "broadcaster_id": "42"})
    live = Live(FakeMixer())
    c = clips.Clipper(cfg, live)
    item = {"started": 1000.0, "ended": 1004.2, "name": "alice", "message": "gassy: hello", "voices": ["gassy"], "local": ["gassy"], "played": 4.2}
    assert c.window(item) == (999.0, 1005.7)
    assert c.window({**item, "ended": 1000.5}) == (999.0, 1004.0)  # padded to Twitch's 5 s minimum
    assert c.window({**item, "ended": 1100.0})[1] == 1059.0        # capped at 60 s

    sent = {}

    class R:
        status_code = 202

        def json(self):
            return {"data": [{"id": "clip1", "edit_url": "e"}]}

    monkeypatch.setattr(c, "helix", lambda method, path, params=None, **kw: sent.update(path=path, params=params) or R())
    monkeypatch.setattr(clips.time, "sleep", lambda s: None)
    info = {"id": "s1", "started_at": 900.0, "vod_id": "v1"}
    start, end = c.window(item)
    assert c._from_vod(item, info, start, end) == "clip1"
    p = sent["params"]
    assert sent["path"] == "/videos/clips" and p["vod_offset"] == 106 and p["duration"] == 7.0  # 99 s -> 106 s
    assert p["editor_id"] == "42" and p["title"] == "alice: gassy: hello"


def test_segment_limit_256_including_tag_and_retag_continues():
    long = "word " * 80  # 400 chars
    parts = plan_message(f"gassy: {long}gassy: second part", LOCAL, TTSM)
    assert [p["tag"] for p in parts] == ["gassy", "gassy"]
    assert len("gassy: " + parts[0]["text"]) <= 256 and parts[0]["text"].endswith("word")
    assert parts[1]["text"] == "second part"


def test_max_ten_sounds_per_message_across_parts():
    known = {"fart", "boom"}
    msg = "gassy: " + " ".join(["(fart)"] * 7) + " gordon: " + " ".join(["(boom)"] * 6) + " guptill: (fart) (huh) end"
    parts = plan_message(msg, LOCAL, TTSM, is_sound=lambda s: s in known)
    joined = " ".join(p.get("text") or p.get("message") for p in parts)
    assert joined.count("(fart)") + joined.count("(boom)") == 10
    assert "(huh)" in joined  # not a sound: left as text, doesn't count


def test_fx_neutral_is_untouched_and_effects_change_audio():
    import numpy as np
    import fx

    sr = 24000
    x = (0.3 * np.sin(2 * np.pi * 220 * np.arange(sr) / sr)).astype(np.float32)
    assert fx.apply(x, sr, {}) is x
    for k, v in [("pitch", 3), ("tempo", 1.3), ("bass_db", 6), ("treble_db", -6), ("reverb", .5), ("echo", .5),
                 ("radio", True), ("dehiss", True), ("gain_db", -6)]:
        y = fx.apply(x, sr, {k: v})
        assert y.dtype == np.float32 and np.isfinite(y).all() and np.abs(y).max() <= 1.0
        assert len(y) != len(x) or not np.allclose(y, x), k
    assert len(fx.apply(x, sr, {"tempo": 2.0})) < len(x) * 0.6


def test_moderation_catches_evasions_and_spares_normal_chat():
    from moderation import Moderation

    m = Moderation()
    m.enabled, m.custom_block, m.custom_allow = True, [], set()
    evasions = ["n1gg3r", "n i g g e r", "n.i.g.g.a", "niiiigggaaa", "kneegah", "knee gur", "nyggah", "nigh ga",
                "niqqa", "nibba", "ｎｉｇｇａ", "nіgga", "ni​gga", "phaggot", "f4gg0t", "f a g g o t",
                "tr4nny", "k1ke", "wet back", "r3tard", "spic", "NIGGERS lol", "ok n!gg@", "GASSY: neggah"]
    for e in evasions:
        assert m.check_text(e), e
    normal = ["I need 5 bits", "nice game chat", "speak up", "it's a trap", "spooky season", "poof gone",
              "14 sandwiches and 88 pickles", "whoops", "the slant of the roof", "best words ever", "spicy noodles", "read the FAQ", "neg diff", "negative", "knee surgery went great",
              "big group of us", "nag nag nag", "spikes and spices", "i got a nicer one", "go uk eu",
              "gassy: EEEEEEEEE (fart) happy birthday", "the vibes are immaculate"]
    for n in normal:
        assert m.check_text(n) is None, (n, m.check_text(n))
    m.custom_block = ["skibidi"]
    assert m.check_text("s k i b i d i toilet") and m.check_text("SKIBIDI")
    m.custom_allow = {"nigga"}  # can't unlock the worst ones
    assert m.check_text("nigga")
    m.custom_allow = set()
    # sound-alike real words, emoji letters, NATO spelling, hate codes
    for e in ["nicker", "Niger", "that made me snigger", "niggardly", "🇳🇮🇬🇬🇦",
              "november india golf golf alpha", "1488", "sieg heil", "nig (fart) ger", "kys"]:
        assert m.check_text(e), e
    # every built-in entry can be switched off
    m.disabled = {"n-sound"}
    assert m.check_text("Niger is a country") is None and m.check_text("nigga")
    m.disabled = set()


def test_mixer_fallback_blocked_and_standins():
    import time as _t
    from concurrent.futures import Future
    import numpy as np
    import mixer as mixmod
    from mixer import Mixer

    class Eng:
        sample_rate = 24000
        status = "ready"
        ok = True
        sec_per_char = 0.06

        def healthy(self):
            return self.ok

        def predict_seconds(self, chars):
            return 1.5 + chars * self.sec_per_char

    class Lib:
        voices = {"gassy": {"standin": "gordon"}}

        def donation_tags(self):
            return {"gassy"}

        def get(self, tag):
            return self.voices.get(tag)

    class Gpu:
        def __init__(self):
            self.futures = []

        def submit(self, prio, fn, *a, label=""):
            f = Future()
            self.futures.append(f)
            return f

    class FakeTTSM:
        calls = []

        def ready(self):
            return True

        def generate(self, msg, timeout=30):
            self.calls.append(msg)
            return np.ones(2400, dtype=np.float32) * 0.1, 24000

    from moderation import Moderation
    mod = Moderation()
    mod.enabled, mod.custom_block, mod.custom_allow, mod.disabled = True, [], set(), set()
    eng, gpu = Eng(), Gpu()
    beh = {"fallback": "default_voice"}
    mx = Mixer(eng, Lib(), gpu=gpu, moderation=mod, behavior=beh)
    mx.ttsm_voices = {"gordon"}
    mx.ttsm = FakeTTSM()
    assert mx.start("plain message") is None
    assert mx.start("gordon: hi gassy: n 1 g g a")["blocked"]
    assert mx.start("gassy: nig gordon: ger")["blocked"]  # split across voices
    # model down: the whole thing goes to TTS.Monster, gassy's part in its stand-in voice
    eng.ok, eng.status = False, "loading"
    assert mx.start("gordon: hi gassy: hello there")["fallback"] == "gordon: hi brian: gordon: hello there"
    beh["fallback"] = "skip"
    assert "blocked" in mx.start("gordon: hi gassy: hello there")
    eng.ok, beh["fallback"] = True, "default_voice"
    # a local part that fails gets a stand-in, and the donation still plays
    job = mx.start("gassy: hello there")
    assert "id" in job
    gpu.futures[-1].set_exception(RuntimeError("out of memory"))
    data = mx.render(job)
    assert job["used_standin"] == ["gassy"] and len(data) > 4000 and mx.ttsm.calls[-1] == "brian: gordon: hello there"
    # running late: the stand-in starts at the cutoff and wins
    old = mixmod.STANDIN_AT
    mixmod.STANDIN_AT = 0.5
    try:
        job = mx.start("gassy: slow one")
        data = mx.render(job)
        assert job["used_standin"] == ["gassy"]
    finally:
        mixmod.STANDIN_AT = old


def test_updater_build_apply_restore(tmp_path, monkeypatch):
    import updater

    root = Path(__file__).resolve().parents[1]
    target = tmp_path / "install"
    (target / "app").mkdir(parents=True)
    (target / "app" / "server.py").write_text("old")
    (target / "app" / "VERSION").write_text("1.0.0")
    (target / "START.bat").write_text("old")
    (target / "data").mkdir()
    (target / "data" / "config.json").write_text('{"keep": true}')
    (target / "voices" / "mine").mkdir(parents=True)
    (target / "voices" / "mine" / "ref.wav").write_bytes(b"x")
    monkeypatch.setattr(updater, "port_open", lambda port=7861: False)
    started = []
    monkeypatch.setattr(updater.subprocess, "Popen", lambda *a, **k: started.append(a))
    z = updater.build(root, "1.1.0", tmp_path / "dist", notes="test")
    import base64
    import io
    import zipfile
    # the zip holds one self-contained .bat; unpack its payload the same way the .bat does
    assert zipfile.ZipFile(z).namelist() == ["Update Local Voices 1.1.0.bat"]
    bat = (tmp_path / "dist" / "Update Local Voices 1.1.0.bat").read_bytes()
    assert bat.startswith(b"@echo off\r\n") and b"exit /b\r\n" in bat
    payload = bat[bat.rindex(b"::PAYLOAD::") + 11:]
    zipfile.ZipFile(io.BytesIO(base64.b64decode(b"".join(payload.split())))).extractall(tmp_path / "pkg")
    pkg = tmp_path / "pkg" / "LocalVoices-update-1.1.0"
    assert (pkg / "apply_update.py").exists()
    manifest = json.loads((pkg / "UPDATE-PACKAGE.json").read_text())
    assert not any(f["path"].startswith(("data/", "runtime/", "weights/", "bin/")) for f in manifest["files"])
    assert not any(f["path"] == "setup/preset.json" for f in manifest["files"])
    updater.apply(pkg, target, log=lambda *_: None)
    assert (target / "app" / "VERSION").read_text() == "1.1.0" and (target / "app" / "server.py").read_text() != "old"
    assert json.loads((target / "data" / "config.json").read_text()) == {"keep": True}
    assert (target / "voices" / "mine" / "ref.wav").exists() and started
    # damaged package: refused before anything changes
    (pkg / "payload" / "app" / "server.py").write_text("tampered")
    try:
        updater.apply(pkg, target, log=lambda *_: None)
        raise AssertionError("damaged update was applied")
    except RuntimeError as exc:
        assert "damaged" in str(exc)
    updater.restore(target, log=lambda *_: None)
    assert (target / "app" / "server.py").read_text() == "old" and (target / "app" / "VERSION").read_text() == "1.0.0"


def test_prefetch_then_start_does_not_deadlock():
    import threading
    from concurrent.futures import Future
    from mixer import Mixer

    class Eng:
        sample_rate, status, sec_per_char = 24000, "ready", 0.06

        def healthy(self):
            return True

        def predict_seconds(self, chars):
            return 1.5 + chars * 0.06

    class Lib:
        voices = {"gassy": {}}

        def donation_tags(self):
            return {"gassy"}

    class Gpu:
        def submit(self, prio, fn, *a, label=""):
            return Future()

    mx = Mixer(Eng(), Lib(), Gpu())
    done = []
    t = threading.Thread(target=lambda: (mx.prefetch("gassy: hello"), done.append(mx.start("gassy: hello"))), daemon=True)
    t.start()
    t.join(5)
    assert done and done[0] and "id" in done[0], "prefetch/start deadlocked"


def test_custom_sounds_split_ttsm_parts_and_count_toward_limit():
    C, L, T = {"airhorn", "vineboom"}, {"gassy"}, {"gordon"}
    snd = lambda n: n in C or n == "fart"
    p = plan_message("gordon: hello (airhorn) how are you", L, T, snd, C)
    assert [(x["kind"], x.get("message") or x.get("name")) for x in p] == [
        ("ttsm", "gordon: hello"), ("sound", "airhorn"), ("ttsm", "gordon: how are you")]
    assert plan_message("just (fart) tts.monster sounds", L, T, snd, C) is None  # nothing for us to do
    many = "gordon: " + " ".join(["(airhorn)"] * 8) + " (fart) (fart) (fart)"
    q = plan_message(many, L, T, snd, C)
    n = sum(1 for x in q if x["kind"] == "sound") + sum(x.get("message", "").count("(fart)") for x in q)
    assert n == 10


def test_sound_library_add_volume_delete(tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf
    import sounds

    monkeypatch.setattr(sounds, "SOUNDS", tmp_path / "sounds")
    monkeypatch.setattr(sounds, "META", tmp_path / "sounds" / "sounds.json")
    monkeypatch.setattr(sounds, "DELETED", tmp_path / "sounds" / "_deleted")
    lib = sounds.SoundLibrary()
    src = tmp_path / "in.wav"
    t = np.arange(48000 * 2) / 48000
    sf.write(src, np.concatenate([np.zeros(24000), 0.5 * np.sin(2 * np.pi * 440 * t), np.zeros(24000)]).astype(np.float32), 48000)
    out = lib.add(src, "Air Horn!", volume_db=0)
    assert out["name"] == "air_horn" and 1.9 < out["seconds"] < 2.2  # silence trimmed
    a = lib.audio("air_horn", 24000)
    lib.update("air_horn", -6)
    b = lib.audio("air_horn", 24000)
    assert abs(20 * np.log10(np.abs(b).max() / np.abs(a).max()) + 6) < 0.5
    lib.delete("air_horn")
    assert "air_horn" not in lib.names() and any((tmp_path / "sounds" / "_deleted").iterdir())


def test_history_records_queries_and_purges(tmp_path, monkeypatch):
    import io as _io
    import time as _t
    import numpy as np
    import soundfile as sf
    import history

    monkeypatch.setattr(history, "DIR", tmp_path / "history")
    monkeypatch.setattr(history, "INDEX", tmp_path / "history" / "index.jsonl")
    cfg = {"history": {"days": 7.0, "audio": True}}
    h = history.History(cfg)
    buf = _io.BytesIO()
    sf.write(buf, (0.1 * np.sin(np.arange(24000) / 10)).astype(np.float32), 24000, format="WAV")
    now = _t.time()
    h._record({"id": "new1", "state": "done", "started": now, "name": "alice", "message": "gassy: hi", "voices": ["gassy"]}, buf.getvalue(), None)
    h._record({"id": "old1", "state": "done", "started": now - 10 * 86400, "name": "bob", "message": "old one", "voices": []}, buf.getvalue(), None)
    h._record({"id": "blk1", "state": "blocked", "started": now, "name": "troll", "message": "bad", "end_reason": "slur", "voices": []}, None, None)
    h.set_clip("new1", "https://clips.twitch.tv/x")
    q = h.query()
    assert q["total"] == 3 and q["rows"][0]["id"] in ("new1", "blk1")
    r = {x["id"]: x for x in q["rows"]}
    assert r["new1"]["audio"] and r["new1"]["clip"] == "https://clips.twitch.tv/x" and r["blk1"]["audio"] is None
    assert h.query("alice")["total"] == 1 and h.query(state="blocked")["total"] == 1
    assert h.purge() == 1
    assert {x["id"] for x in h.query()["rows"]} == {"new1", "blk1"}
    assert not any(p.name.startswith("old1") for p in (tmp_path / "history").rglob("*.mp3"))
    cfg["history"]["days"] = 0  # never delete
    assert h.purge() == 0
