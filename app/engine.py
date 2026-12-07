"""Original English Chatterbox (June 2025 release) on the GPU, one generation at a time.

The June code keeps the sampler TTS.Monster's English v3 matched best (top-p 0.8, repetition
penalty 2.0, no min-p); newer chatterbox-tts releases changed it, which is why the source is
vendored in app/chatterbox instead of installed from PyPI.
"""
from __future__ import annotations

import hashlib
import os
import random
import re
import sys
import threading
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
WEIGHTS = ROOT / "weights"
os.environ.update(HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", TRANSFORMERS_OFFLINE="1",
                  TOKENIZERS_PARALLELISM="false", TQDM_DISABLE="1")
sys.path.insert(0, str(ROOT / "app"))

SR = 24000
# Default for every voice = the Gassy preset that matched TTS.Monster best (Codex settings sweep, 2026-11-17).
DEFAULTS = {"exaggeration": 0.75, "cfg": 0.4, "temperature": 0.7, "repetition_penalty": 2.0, "top_p": 0.8}
LIMITS = {"exaggeration": (0.0, 2.0), "cfg": (0.05, 1.0), "temperature": (0.05, 2.0),
          "repetition_penalty": (1.0, 3.0), "top_p": (0.05, 1.0)}
CHUNK_CHARS = 300  # longer text is split at sentence ends; shorter text goes in whole (like TTS.Monster)


def clean_settings(raw: dict) -> dict:
    out = {}
    for k, d in DEFAULTS.items():
        try:
            v = float(raw.get(k, d))
        except (TypeError, ValueError):
            v = d
        lo, hi = LIMITS[k]
        out[k] = d if not np.isfinite(v) else min(hi, max(lo, v))
    return out


def split_text(text: str) -> list[str]:
    text = " ".join(text.split())
    if len(text) <= CHUNK_CHARS:
        return [text] if text else []
    parts, cur = [], ""
    for sent in re.split(r"(?<=[.!?])\s+", text):
        while len(sent) > CHUNK_CHARS:  # one huge "sentence": cut at the last space
            cut = sent.rfind(" ", 0, CHUNK_CHARS)
            cut = cut if cut > 40 else CHUNK_CHARS
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(sent[:cut])
            sent = sent[cut:].lstrip()
        if cur and len(cur) + 1 + len(sent) > CHUNK_CHARS:
            parts.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}".strip()
    if cur:
        parts.append(cur)
    return parts


class Engine:
    def __init__(self):
        self.model = None
        self.ready = threading.Event()
        self.error: str | None = None
        self.lock = threading.Lock()
        self.sample_rate = SR
        self.device_name = ""
        self.vram_total = 0.0
        self._conds: dict[str, object] = {}
        self.fatal: str | None = None       # the GPU is in a state only a restart fixes (driver reset etc.)
        self.sec_per_char = 0.06            # learned from real generations; used to predict waits
        self.max_seconds = 40.0             # longest one voice part may run (the model's own cap is 40 s)
        self.last_error = ""

    # ----- loading -----
    def load(self) -> None:
        """Loads the model; if the GPU is too full (a game hogging VRAM), keeps retrying in the background."""
        for attempt in range(1, 11):
            self._load_once()
            if not self.error or "missing" in self.error or "CUDA is not available" in self.error:
                return
            print(f"Retrying the model load in {30 * attempt} s (attempt {attempt}/10)…", flush=True)
            time.sleep(30 * attempt)
            self.error = None

    def _load_once(self) -> None:
        try:
            import torch
            from chatterbox.tts import ChatterboxTTS

            if not torch.cuda.is_available():
                raise RuntimeError("CUDA is not available (NVIDIA driver problem?)")
            torch.set_num_threads(min(8, os.cpu_count() or 4))
            self.device_name = torch.cuda.get_device_name(0)
            free, total = torch.cuda.mem_get_info()
            self.vram_total = total / 2**30
            if free < 3.5 * 2**30:
                print(f"Warning: only {free / 2**30:.1f} GB of graphics memory is free (the voices need about 4.5 GB). "
                      "Close games/apps using the GPU if loading fails.", flush=True)
            missing = [f for f in ("t3_cfg.safetensors", "s3gen.safetensors", "ve.safetensors", "tokenizer.json")
                       if not (WEIGHTS / f).exists()]
            if missing:
                raise RuntimeError(f"model files missing ({', '.join(missing)}); run setup again (delete runtime\installed.ok)")
            t = time.time()
            # The vocoder draws a fixed noise pattern when it's built; seeding here makes "seed N" give the
            # exact same audio after a restart, not just the same delivery.
            torch.manual_seed(1234)
            self.model = ChatterboxTTS.from_local(WEIGHTS, device="cuda")
            self.sample_rate = self.model.sr
            print(f"Chatterbox loaded on {self.device_name} in {time.time() - t:.0f} s", flush=True)
        except Exception as exc:  # shown in the dashboard
            self.error = f"{type(exc).__name__}: {exc}"
            print("Model failed to load:", self.error, flush=True)
        finally:
            self.ready.set()

    def load_in_background(self) -> None:
        threading.Thread(target=self.load, name="model-load", daemon=True).start()

    def wait(self, timeout: float | None = None) -> bool:
        return self.ready.wait(timeout) and self.error is None

    @property
    def status(self) -> str:
        if not self.ready.is_set():
            return "loading"
        if self.fatal:
            return "GPU error, restarting"
        return self.error or "ready"

    def healthy(self) -> bool:
        return self.ready.is_set() and not self.error and not self.fatal

    def vram(self) -> tuple[float, float] | None:
        """(free GB, total GB) for the whole card, or None."""
        try:
            import torch

            free, total = torch.cuda.mem_get_info()
            return round(free / 2**30, 1), round(total / 2**30, 1)
        except Exception:
            return None

    def predict_seconds(self, chars: int) -> float:
        return 1.5 + chars * self.sec_per_char

    # ----- voices -----
    def _conditionals(self, ref: Path):
        """Speaker conditioning for a reference clip, cached on disk next to it (it takes ~1 s)."""
        import torch
        from chatterbox.tts import Conditionals

        st = ref.stat()
        key = hashlib.sha1(f"{ref.resolve()}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:16]
        if key in self._conds:
            return self._conds[key]
        cache = ref.parent / f".conds-{key}.pt"
        conds = None
        if cache.exists():
            try:
                conds = Conditionals.load(cache).to("cuda")
            except Exception:  # half-written cache (app killed mid-save): rebuild it
                cache.unlink(missing_ok=True)
        if conds is None:
            for old in ref.parent.glob(".conds-*.pt"):
                old.unlink(missing_ok=True)
            self.model.prepare_conditionals(str(ref), exaggeration=0.5)
            conds = self.model.conds
            try:
                tmp = cache.with_suffix(".tmp")
                conds.save(tmp)
                tmp.replace(cache)  # atomic: a crash never leaves a truncated cache behind
            except Exception:
                pass
        self._conds[key] = conds
        if len(self._conds) > 64:
            self._conds.pop(next(iter(self._conds)))
        return conds

    # ----- generation -----
    def generate(self, text: str, ref: Path, settings: dict | None = None, seed: int | None = None) -> np.ndarray:
        """Speech for `text` in the voice of `ref` as float32 mono at self.sample_rate."""
        if not self.wait(timeout=300):
            raise RuntimeError(self.error or "model still loading")
        s = clean_settings(settings or {})
        chunks = split_text(text)
        if not chunks:
            return np.zeros(0, dtype=np.float32)
        if self.fatal:
            raise RuntimeError(self.fatal)
        gap = np.zeros(int(0.12 * self.sample_rate), dtype=np.float32)
        out = []
        t = time.time()
        with self.lock:
            for attempt in (1, 2):
                try:
                    conds = self._conditionals(ref)
                    out = []
                    for i, chunk in enumerate(chunks):
                        if out:
                            out.append(gap)
                        out.append(self._one(chunk, conds, s, None if seed is None else seed + i))
                    break
                except Exception as exc:
                    self._handle_gpu_error(exc, attempt)
        took = time.time() - t
        self.last_error = ""  # a later success clears an earlier out-of-memory warning
        chars = max(1, len(text))
        self.sec_per_char = 0.8 * self.sec_per_char + 0.2 * min(0.5, took / chars)
        return np.concatenate(out).astype(np.float32)

    def _handle_gpu_error(self, exc: Exception, attempt: int) -> None:
        """Out of graphics memory: free the cache and try once more. A broken GPU context (driver reset after a
        game crash, 'illegal memory access') can't be fixed in-process: flag it so the app restarts itself."""
        import torch

        msg = f"{type(exc).__name__}: {exc}"
        self.last_error = msg[:300]
        oom = isinstance(exc, torch.cuda.OutOfMemoryError) or "out of memory" in str(exc).lower()
        if oom:
            self._conds.clear()
            torch.cuda.empty_cache()
            print(f"Graphics memory ran out (attempt {attempt}); freed cache"
                  + (", retrying" if attempt == 1 else "; the GPU is too busy right now"), flush=True)
            if attempt == 1:
                return
            raise RuntimeError("graphics card out of memory (a game or OBS is using it); this part was skipped") from exc
        text = str(exc).lower()
        if any(k in text for k in ("cuda error", "illegal memory", "device-side assert", "cublas", "cudnn",
                                   "launch failure", "unspecified launch", "device not ready", "ecc error")):
            self.fatal = msg[:300]
            print("The graphics card stopped responding to the voice model:", msg, "- restarting the app.", flush=True)
        raise exc

    def _one(self, text: str, conds, s: dict, seed: int | None) -> np.ndarray:
        import torch
        import torch.nn.functional as F
        from chatterbox.models.s3tokenizer import drop_invalid_tokens
        from chatterbox.models.t3.modules.cond_enc import T3Cond
        from chatterbox.tts import punc_norm

        m = self.model
        if seed is None:
            seed = random.SystemRandom().randrange(2**31)
        random.seed(seed)
        np.random.seed(seed % 2**32)
        torch.manual_seed(seed)
        t3_cond = T3Cond(speaker_emb=conds.t3.speaker_emb, cond_prompt_speech_tokens=conds.t3.cond_prompt_speech_tokens,
                         emotion_adv=s["exaggeration"] * torch.ones(1, 1, 1)).to(device="cuda")
        tokens = m.tokenizer.text_to_tokens(punc_norm(text)).to("cuda")
        tokens = torch.cat([tokens, tokens], dim=0)  # conditional + unconditional rows for CFG
        tokens = F.pad(tokens, (1, 0), value=m.t3.hp.start_text_token)
        tokens = F.pad(tokens, (0, 1), value=m.t3.hp.stop_text_token)
        with torch.inference_mode():
            speech = m.t3.inference(t3_cond=t3_cond, text_tokens=tokens,
                                    max_new_tokens=max(50, min(1000, int(25 * self.max_seconds))),
                                    temperature=s["temperature"], cfg_weight=s["cfg"], top_p=s["top_p"],
                                    repetition_penalty=s["repetition_penalty"])[0]
            speech = drop_invalid_tokens(speech)
            speech = speech[speech < 6561].to("cuda")
            wav, _ = m.s3gen.inference(speech_tokens=speech, ref_dict=conds.gen)
            wav = wav.squeeze(0).detach().cpu().numpy()
            wav = m.watermarker.apply_watermark(wav, sample_rate=m.sr)
        wav = np.asarray(wav, dtype=np.float32).reshape(-1)
        if not wav.size or not np.isfinite(wav).all():
            raise RuntimeError("the model returned invalid audio")
        return wav


def shrink_weights() -> None:
    """Store the two big weight files at half precision (3.2 GB -> 1.6 GB on disk). They're turned back into
    full precision when loaded, and the output is the same: identical speech tokens in 8/8 test takes, audio
    correlation >= 0.999. Safe to run again: files already at half precision are skipped."""
    import torch
    from safetensors.torch import load_file, save_file

    for name in ("t3_cfg.safetensors", "s3gen.safetensors"):
        path = WEIGHTS / name
        if not path.exists():
            continue
        state = load_file(str(path))
        if not any(t.dtype == torch.float32 for t in state.values()):
            continue
        half = {k: (t.half() if t.dtype == torch.float32 else t).contiguous() for k, t in state.items()}
        tmp = path.with_suffix(".tmp")
        save_file(half, str(tmp))
        del state, half
        tmp.replace(path)
        print(f"{name}: stored at half precision ({path.stat().st_size / 2**30:.2f} GB)", flush=True)


def selfcheck() -> None:
    """Used by setup: load the model and speak one line with the first bundled voice."""
    import soundfile as sf

    voices = sorted(p for p in (ROOT / "voices").glob("*/ref.wav") if not p.parent.name.startswith("_"))
    eng = Engine()
    eng.load()
    if eng.error:
        raise SystemExit(eng.error)
    if voices:
        t = time.time()
        wav = eng.generate("Setup check. Local voices are working.", voices[0])
        out = ROOT / "data" / "setup-check.wav"
        out.parent.mkdir(exist_ok=True)
        sf.write(out, wav, eng.sample_rate)
        print(f"Spoke {len(wav) / eng.sample_rate:.1f} s of audio in {time.time() - t:.1f} s with '{voices[0].parent.name}'.")
    print("OK")
