"""Find the Chatterbox settings that best reproduce a set of TTS.Monster clips of one voice.

  runtime\\venv\\Scripts\\python tools\\match_ttsm.py sweep  --voice gassy --grid coarse
  runtime\\venv\\Scripts\\python tools\\match_ttsm.py sweep  --voice gassy --grid fine --around 0.5,0.5,0.8

Targets: data/match/<voice>/targets/<n>.wav + <n>.txt (the exact text sent to TTS.Monster).
Each config is generated for every target text with several seeds and scored against the target on
  pace      speech length (log ratio)
  timing    where each recognised word lands, relative to the clip (captures pauses / rhythm)
  pitch     median F0 and F0 spread, in semitones
  voice     speaker-embedding cosine (Chatterbox's own voice encoder)
  dynamics  loudness-envelope spread
Results append to data/match/<voice>/results.jsonl; `report` ranks them.
"""
from __future__ import annotations

import argparse
import difflib
import itertools
import json
import re
import sys
import time
from pathlib import Path

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from mixer import to_rate  # noqa: E402

SR16 = 16000
_asr = None


def asr():
    global _asr
    if _asr is None:
        from faster_whisper import WhisperModel

        _asr = WhisperModel(str(ROOT / "weights" / "whisper-base-en"), device="cpu", compute_type="int8", cpu_threads=8)
    return _asr


def norm_word(w: str) -> str:
    return re.sub(r"[^a-z0-9]", "", w.lower())


def speech_span(a: np.ndarray, sr: int) -> tuple[float, float]:
    win = int(0.01 * sr)
    e = np.sqrt((a[: len(a) // win * win].reshape(-1, win) ** 2).mean(1))
    on = np.flatnonzero(e > 0.01 * max(1e-6, e.max()) * 3)
    return (on[0] * 0.01, (on[-1] + 1) * 0.01) if on.size else (0.0, len(a) / sr)


def features(a: np.ndarray, sr: int, ve) -> dict:
    import librosa
    import torch

    a16 = to_rate(a.astype(np.float32), sr, SR16)
    s0, s1 = speech_span(a16, SR16)
    segs, _ = asr().transcribe(a16, language="en", beam_size=1, word_timestamps=True, condition_on_previous_text=False)
    words = [(norm_word(w.word), (w.start + w.end) / 2) for s in segs for w in (s.words or []) if norm_word(w.word)]
    seg = a16[int(s0 * SR16): int(s1 * SR16)]
    f0, voiced, _ = librosa.pyin(seg, fmin=65, fmax=600, sr=SR16, frame_length=1024, hop_length=320)
    f0 = f0[voiced & np.isfinite(f0)]
    st = 12 * np.log2(f0 / 100.0) if f0.size else np.array([0.0])
    env = librosa.feature.rms(y=seg, frame_length=1024, hop_length=320)[0]
    env_db = 20 * np.log10(env[env > 1e-4] + 1e-9)
    with torch.inference_mode():
        emb = ve.embeds_from_wavs([a16], sample_rate=SR16)[0]
    return {"dur": s1 - s0, "start": s0, "words": words, "f0_med": float(np.median(st)),
            "f0_iqr": float(np.subtract(*np.percentile(st, [75, 25]))), "dyn": float(np.std(env_db)) if env_db.size else 0.0,
            "emb": np.asarray(emb, dtype=np.float32), "text": " ".join(w for w, _ in words)}


def compare(t: dict, x: dict) -> dict:
    """Distances from target features t to take features x."""
    sm = difflib.SequenceMatcher(a=[w for w, _ in t["words"]], b=[w for w, _ in x["words"]], autojunk=False)
    pairs = [(t["words"][blk.a + k][1], x["words"][blk.b + k][1]) for blk in sm.get_matching_blocks() for k in range(blk.size)]
    if len(pairs) >= 4:
        tp = np.array([(p - t["start"]) / max(t["dur"], 1e-3) for p, _ in pairs])
        xp = np.array([(q - x["start"]) / max(x["dur"], 1e-3) for _, q in pairs])
        timing = float(np.mean(np.abs(tp - xp)))
    else:
        timing = 0.5
    cos = float(np.dot(t["emb"], x["emb"]) / (np.linalg.norm(t["emb"]) * np.linalg.norm(x["emb"]) + 1e-9))
    return {"pace": abs(float(np.log(x["dur"] / max(t["dur"], 1e-3)))), "timing": timing,
            "pitch": abs(x["f0_med"] - t["f0_med"]), "spread": abs(x["f0_iqr"] - t["f0_iqr"]),
            "voice": 1 - cos, "dyn": abs(x["dyn"] - t["dyn"]), "words_ok": sm.ratio(),
            "len_s": round(x["dur"], 2), "target_s": round(t["dur"], 2)}


GRIDS = {
    "coarse": {"exaggeration": [0.25, 0.5, 0.75, 1.0], "cfg": [0.3, 0.5, 0.7], "temperature": [0.8],
               "repetition_penalty": [2.0], "top_p": [0.8]},
}


def fine_grid(center: list[float]) -> dict:
    e, c, t = center
    return {"exaggeration": sorted({round(max(0.0, e + d), 3) for d in (-0.15, 0, 0.15)}),
            "cfg": sorted({round(min(1.0, max(0.1, c + d)), 3) for d in (-0.1, 0, 0.1)}),
            "temperature": sorted({round(max(0.3, t + d), 3) for d in (-0.15, 0, 0.15)}),
            "repetition_penalty": [2.0], "top_p": [0.8]}


def sweep(voice: str, grid: dict, seeds: list[int], ref: Path, label: str) -> None:
    import engine

    base = ROOT / "data" / "match" / voice
    targets = sorted((base / "targets").glob("*.wav"))
    eng = engine.Engine()
    eng.load()
    ve = eng.model.ve
    tfeat = {}
    for tw in targets:
        a, sr = sf.read(str(tw), dtype="float32", always_2d=True)
        tfeat[tw.stem] = features(a.mean(1), sr, ve)
        print(f"target {tw.stem}: {tfeat[tw.stem]['dur']:.2f}s f0 {tfeat[tw.stem]['f0_med']:.1f}st", flush=True)
    keys = list(grid)
    out = base / "results.jsonl"
    takes = base / "takes"
    takes.mkdir(parents=True, exist_ok=True)
    for combo in itertools.product(*(grid[k] for k in keys)):
        settings = dict(zip(keys, combo))
        rows = []
        t0 = time.time()
        for tw in targets:
            text = (tw.with_suffix(".txt")).read_text(encoding="utf-8").strip()
            for seed in seeds:
                wav = eng.generate(text, ref, settings, seed=seed)
                d = compare(tfeat[tw.stem], features(wav, eng.sample_rate, ve))
                rows.append({"target": tw.stem, "seed": seed, **d})
                if seed == seeds[0]:
                    name = f"{label}-" + "-".join(f"{k[:3]}{v}" for k, v in settings.items()) + f"-{tw.stem}.wav"
                    sf.write(str(takes / name), wav, eng.sample_rate, subtype="PCM_16")
        agg = {k: float(np.mean([r[k] for r in rows])) for k in ("pace", "timing", "pitch", "spread", "voice", "dyn", "words_ok")}
        rec = {"label": label, "ref": ref.name, "settings": settings, **agg, "rows": rows, "secs": round(time.time() - t0, 1)}
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        print(f"{label} {settings} pace {agg['pace']:.3f} timing {agg['timing']:.3f} pitch {agg['pitch']:.2f} "
              f"spread {agg['spread']:.2f} voice {agg['voice']:.3f} dyn {agg['dyn']:.2f} ({rec['secs']}s)", flush=True)


def report(voice: str, top: int = 12) -> None:
    rows = [json.loads(l) for l in (ROOT / "data" / "match" / voice / "results.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    metrics = ["pace", "timing", "pitch", "spread", "voice", "dyn"]
    # rank-average across metrics (each metric weighs the same; lower is better)
    for m in metrics:
        order = sorted(range(len(rows)), key=lambda i: rows[i][m])
        for r, i in enumerate(order):
            rows[i].setdefault("_ranks", []).append(r)
    for r in rows:
        r["score"] = float(np.mean(r["_ranks"]))
    rows.sort(key=lambda r: r["score"])
    print(f"{'rank':>4} {'ref':<22} {'exag':>5} {'cfg':>5} {'temp':>5}  pace timing pitch spread  voice   dyn  score")
    for i, r in enumerate(rows[:top]):
        s = r["settings"]
        print(f"{i + 1:>4} {r['ref'][:22]:<22} {s['exaggeration']:>5} {s['cfg']:>5} {s['temperature']:>5}  {r['pace']:.3f} "
              f"{r['timing']:.3f} {r['pitch']:.2f}  {r['spread']:.2f}  {r['voice']:.3f} {r['dyn']:.2f} {r['score']:.1f}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["sweep", "report"])
    ap.add_argument("--voice", default="gassy")
    ap.add_argument("--grid", default="coarse")
    ap.add_argument("--around", default="")
    ap.add_argument("--seeds", default="1,2,3")
    ap.add_argument("--ref", default="")
    ap.add_argument("--label", default="")
    ap.add_argument("--top", type=int, default=12)
    a = ap.parse_args()
    if a.cmd == "report":
        report(a.voice, a.top)
    else:
        grid = fine_grid([float(x) for x in a.around.split(",")]) if a.grid == "fine" else GRIDS[a.grid]
        ref = Path(a.ref) if a.ref else ROOT / "voices" / a.voice / "ref.wav"
        sweep(a.voice, grid, [int(s) for s in a.seeds.split(",")], ref, a.label or a.grid)
