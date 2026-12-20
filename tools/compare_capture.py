# SPDX-License-Identifier: GPL-3.0-or-later
"""Align a real-game capture against a render and report how close they are.

Usage: compare_capture.py <capture> <render> [--win-s 20] [--json]

Both inputs may be any ffmpeg-readable audio. The capture is searched
inside the render by cross-correlating 10 ms log-RMS envelopes, then the
lag is refined at sample resolution on the waveform.
Reported (over the aligned overlap, first --win-s seconds of it):
  env_corr    correlation of the 10 ms RMS envelopes
  wave_corr   sample-level correlation of the mono waveforms (1.0 = identical)
  resid_db    RMS of (capture - gain*render) relative to RMS of capture
  gain_db     best-fit level of capture relative to render
  lr          per-channel correlations
"""
from __future__ import annotations

import argparse
import json
import subprocess

import numpy as np

RATE = 44100


def load(path: str) -> np.ndarray:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-f", "f32le", "-ac", "2", "-ar", str(RATE), "-"],
        check=True, capture_output=True).stdout
    return np.frombuffer(raw, dtype=np.float32).reshape(-1, 2).astype(np.float64)


def env(x: np.ndarray, hop: int = 441) -> np.ndarray:
    m = x.mean(axis=1)
    n = len(m) // hop
    r = np.sqrt((m[: n * hop].reshape(n, hop) ** 2).mean(axis=1) + 1e-12)
    return np.log(r + 1e-4)


def xcorr_best(a: np.ndarray, b: np.ndarray) -> tuple[int, float]:
    """Lag L (in b's frames) where a[i] ~ b[i+L]; returns (lag, corr)."""
    a = a - a.mean()
    n = len(a) + len(b)
    nfft = 1 << (n - 1).bit_length()
    fa = np.fft.rfft(a, nfft)
    fb = np.fft.rfft(b - b.mean(), nfft)
    cc = np.fft.irfft(fb * np.conj(fa), nfft)
    best, bestc = 0, -2.0
    for lag in range(-len(a) + 1, len(b)):
        pass
    lags = np.arange(-len(a) + 1, len(b))
    vals = np.array([cc[l % nfft] for l in lags])
    # normalise by overlap energy
    ea = np.cumsum((a ** 2)[::-1])[::-1]
    out = []
    for l, v in zip(lags, vals):
        lo, hi = max(0, -l), min(len(a), len(b) - l)
        if hi - lo < len(a) * 0.5:
            out.append(-2.0)
            continue
        seg = b[lo + l: hi + l]
        den = np.sqrt((a[lo:hi] ** 2).sum() * ((seg - seg.mean()) ** 2).sum()) + 1e-12
        out.append(float(((a[lo:hi]) * (seg - seg.mean())).sum() / den))
    out = np.array(out)
    i = int(out.argmax())
    return int(lags[i]), float(out[i])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("capture")
    ap.add_argument("render")
    ap.add_argument("--win-s", type=float, default=20.0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    cap = load(args.capture)
    ren = load(args.render)
    ec, er = env(cap), env(ren)
    lag10, ecorr = xcorr_best(ec, er)
    # refine at sample level around lag10*441
    center = lag10 * 441
    mc, mr = cap.mean(axis=1), ren.mean(axis=1)
    win = int(args.win_s * RATE)
    c0 = max(0, -center) + RATE  # skip first second of capture (fades/intros)
    c1 = min(len(mc), len(mr) - center, c0 + win)
    seg = mc[c0:c1]
    best = (0.0, -2.0)
    for d in range(-900, 901):
        r0 = c0 + center + d
        if r0 < 0 or r0 + len(seg) > len(mr):
            continue
        rs = mr[r0:r0 + len(seg)]
        c = float(np.dot(seg, rs) / (np.linalg.norm(seg) * np.linalg.norm(rs) + 1e-12))
        if c > best[1]:
            best = (d, c)
    d, wave_corr = best
    lag = center + int(d)
    r0 = c0 + lag
    rs_all = ren[r0:r0 + len(seg)]
    cs_all = cap[c0:c1]
    rs = rs_all.mean(axis=1)
    gain = float(np.dot(seg, rs) / (np.dot(rs, rs) + 1e-12))
    resid = seg - gain * rs
    out = {
        "offset_s": lag / RATE,
        "env_corr": ecorr,
        "wave_corr": wave_corr,
        "gain_db": float(20 * np.log10(abs(gain) + 1e-12)),
        "rms_ratio_db": float(20 * np.log10((np.sqrt((seg ** 2).mean()) + 1e-12) / (np.sqrt((rs ** 2).mean()) + 1e-12))),
        "resid_db": float(20 * np.log10((np.sqrt((resid ** 2).mean()) + 1e-12) / (np.sqrt((seg ** 2).mean()) + 1e-12))),
        "lr": [float(np.corrcoef(cs_all[:, k], rs_all[:, k])[0, 1]) for k in (0, 1)],
    }
    if args.json:
        print(json.dumps(out))
    else:
        for k, v in out.items():
            print(f"{k:14s} {v}")


if __name__ == "__main__":
    main()
