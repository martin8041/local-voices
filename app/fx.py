"""Per-voice post-processing, applied to each generated local line (not to sound effects).

All settings default to "off", so a voice sounds exactly like the raw model until you change one.
"""
from __future__ import annotations

import numpy as np
from scipy.ndimage import gaussian_filter, gaussian_filter1d
from scipy.signal import fftconvolve, istft, lfilter, sosfilt, butter, stft

FX_DEFAULTS = {
    "gain_db": 0.0,      # -12..12
    "pitch": 0.0,        # semitones, -12..12 (keeps speed)
    "tempo": 1.0,        # 0.5..2 (keeps pitch)
    "bass_db": 0.0,      # low shelf at 200 Hz, -12..12
    "treble_db": 0.0,    # high shelf at 4 kHz, -12..12
    "reverb": 0.0,       # 0..1 wet
    "echo": 0.0,         # 0..1
    "radio": False,      # phone/radio band-pass + light grit
    "dehiss": False,     # light high-band cleanup (the hiss fix from the Gassy tests)
}
FX_LIMITS = {"gain_db": (-12, 12), "pitch": (-12, 12), "tempo": (0.5, 2.0), "bass_db": (-12, 12),
             "treble_db": (-12, 12), "reverb": (0, 1), "echo": (0, 1)}


def clean_fx(raw: dict | None) -> dict:
    raw = raw or {}
    out = {}
    for k, d in FX_DEFAULTS.items():
        v = raw.get(k, d)
        if isinstance(d, bool):
            out[k] = bool(v)
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            v = d
        lo, hi = FX_LIMITS[k]
        out[k] = d if not np.isfinite(v) else float(min(hi, max(lo, v)))
    return out


def is_neutral(fx: dict) -> bool:
    return clean_fx(fx) == FX_DEFAULTS


def _shelf(audio, sr, freq, gain_db, high):
    """RBJ cookbook shelving biquad."""
    a_ = 10 ** (gain_db / 40)
    w0 = 2 * np.pi * freq / sr
    alpha = np.sin(w0) / 2 * np.sqrt(2)
    cw, sa = np.cos(w0), 2 * np.sqrt(a_) * alpha
    if high:
        b = [a_ * ((a_ + 1) + (a_ - 1) * cw + sa), -2 * a_ * ((a_ - 1) + (a_ + 1) * cw), a_ * ((a_ + 1) + (a_ - 1) * cw - sa)]
        a = [(a_ + 1) - (a_ - 1) * cw + sa, 2 * ((a_ - 1) - (a_ + 1) * cw), (a_ + 1) - (a_ - 1) * cw - sa]
    else:
        b = [a_ * ((a_ + 1) - (a_ - 1) * cw + sa), 2 * a_ * ((a_ - 1) - (a_ + 1) * cw), a_ * ((a_ + 1) - (a_ - 1) * cw - sa)]
        a = [(a_ + 1) + (a_ - 1) * cw + sa, -2 * ((a_ - 1) + (a_ + 1) * cw), (a_ + 1) + (a_ - 1) * cw - sa]
    return lfilter(np.array(b) / a[0], np.array(a) / a[0], audio)


def dehiss(signal, sr, reduction_db=10.0, shelf_db=4.0):
    """Reduce stationary high-band noise without retiming (from the Gassy hiss tests)."""
    window = round(sr * 0.04)
    if len(signal) < window:
        return signal
    hop = window // 4
    freq, _, spectrum = stft(signal, sr, nperseg=window, noverlap=window - hop)
    power = np.abs(spectrum) ** 2
    voice = power[(freq >= 100) & (freq < 4000)].sum(axis=0)
    valid = voice > 1e-10
    if not valid.any():
        return signal
    quiet = valid & (voice <= np.quantile(voice[valid], 0.18))
    floor = gaussian_filter1d(np.median(power[:, quiet], axis=1), 1.4)
    estimate = np.maximum(1.0 - 2.1 * floor[:, None] / np.maximum(power, 1e-16), 10 ** (-reduction_db / 10))
    reduction = gaussian_filter(np.sqrt(estimate), sigma=(1.0, 1.4))
    weight = np.clip((freq - 3700) / 3400, 0, 1)
    shelf = 10 ** (-shelf_db / 20 * np.clip((freq - 4900) / 4200, 0, 1))
    gains = (1 - weight[:, None] + weight[:, None] * reduction) * shelf[:, None]
    _, clean = istft(spectrum * gains, sr, nperseg=window, noverlap=window - hop)
    return clean[: len(signal)]


def _reverb(audio, sr, wet):
    rng = np.random.default_rng(1234)  # fixed room, so a voice always sounds the same
    n = int(1.6 * sr)
    t = np.arange(n) / sr
    ir = rng.standard_normal(n) * np.exp(-t / 0.35)
    ir = sosfilt(butter(2, 5000, "low", fs=sr, output="sos"), ir)
    ir[: int(0.012 * sr)] = 0
    ir /= np.sqrt(np.sum(ir ** 2)) + 1e-9
    tail = fftconvolve(audio, ir)  # len(audio) + n - 1
    dry = np.concatenate([audio, np.zeros(n - 1)])
    return trim_tail((1 - 0.5 * wet) * dry + wet * 0.6 * tail)


def _echo(audio, sr, amount):
    delay = int(0.28 * sr)
    out = np.concatenate([audio, np.zeros(delay * 4)])
    fb = 0.25 + 0.35 * amount
    for i in range(1, 5):
        out[delay * i: delay * i + len(audio)] += audio * (amount * fb ** (i - 1))
    return trim_tail(out)


def _radio(audio, sr):
    sos = butter(4, [320, 3300], "bandpass", fs=sr, output="sos")
    x = sosfilt(sos, audio)
    x = np.tanh(3.0 * x / (np.max(np.abs(x)) + 1e-9)) / np.tanh(3.0)
    return x * (np.max(np.abs(audio)) + 1e-9)


def trim_tail(audio, threshold=1e-3):
    loud = np.flatnonzero(np.abs(audio) > threshold)
    return audio[: loud[-1] + 1] if loud.size else audio


def apply(audio: np.ndarray, sr: int, fx: dict | None) -> np.ndarray:
    fx = clean_fx(fx)
    if fx == FX_DEFAULTS or not audio.size:
        return audio
    x = audio.astype(np.float64)
    if fx["dehiss"]:
        x = dehiss(x, sr)
    if fx["pitch"] or fx["tempo"] != 1.0:
        import librosa

        if fx["tempo"] != 1.0:
            x = librosa.effects.time_stretch(x, rate=fx["tempo"])
        if fx["pitch"]:
            x = librosa.effects.pitch_shift(x, sr=sr, n_steps=fx["pitch"])
    if fx["bass_db"]:
        x = _shelf(x, sr, 200, fx["bass_db"], high=False)
    if fx["treble_db"]:
        x = _shelf(x, sr, 4000, fx["treble_db"], high=True)
    if fx["radio"]:
        x = _radio(x, sr)
    if fx["echo"]:
        x = _echo(x, sr, fx["echo"])
    if fx["reverb"]:
        x = _reverb(x, sr, fx["reverb"])
    if fx["gain_db"]:
        x = x * 10 ** (fx["gain_db"] / 20)
    peak = np.max(np.abs(x))
    if peak > 0.99:
        x = x * (0.99 / peak)
    return x.astype(np.float32)
