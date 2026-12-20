"""Extract XA audio from PS1 movie files (MDEC video + XA audio interleaved).

Usage: extract_movies.py <disc.bin> <outdir> [Fxxxx ...]
With no file list: all streamed files except the voice streams
(IS F0000, EP F0865) are treated as movies.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from disc import Image  # noqa: E402
from xa_decode import decode_sector_data  # noqa: E402


def movie_audio(bodies: bytes) -> tuple[np.ndarray, int]:
    secs = []
    rate = 37800
    for i in range(len(bodies) // 2336):
        sub = bodies[i * 2336 : i * 2336 + 8]
        if not (sub[2] & 0x04):  # audio bit
            continue
        coding = sub[3]
        stereo = bool(coding & 0x01)
        rate = 18900 if coding & 0x04 else 37800
        blk = decode_sector_data(bodies[i * 2336 + 8 : i * 2336 + 8 + 2304], stereo)
        if blk.shape[1] == 1:
            blk = np.concatenate([blk, blk], axis=1)
        secs.append(blk)
    if not secs:
        return np.zeros((0, 2), np.int16), rate
    return np.concatenate(secs, axis=0), rate


def analyze(pcm: np.ndarray, rate: int) -> dict:
    mono = pcm.mean(axis=1) if pcm.ndim == 2 else pcm
    secs = []
    for s in range(int(len(mono) / rate)):
        seg = mono[s * rate : (s + 1) * rate]
        secs.append(float(np.sqrt(np.mean(seg**2))))
    silent = sum(1 for r in secs if r < 100)
    return dict(duration=len(mono) / rate, silent_secs=silent, total_secs=len(secs),
                mean_rms=float(np.mean(secs)) if secs else 0.0)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("disc")
    ap.add_argument("outdir")
    ap.add_argument("files", nargs="*")
    args = ap.parse_args()
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    im = Image(args.disc)
    by_index = {f.index: f for f in im.files()}
    if args.files:
        idxs = [int(x[1:]) for x in args.files]
    else:
        idxs = [f.index for f in im.files() if f.raw and f.index not in (0, 865)]
    for idx in idxs:
        f = by_index[idx]
        bodies = im.bodies(f.lba, f.sectors)[: f.size]
        chans = {bodies[i * 2336 + 1] for i in range(len(bodies) // 2336) if bodies[i * 2336 + 2] & 0x04}
        if len(chans) > 2:
            print(f"F{idx:04d}: SKIP voice stream ({len(chans)} audio channels)", flush=True)
            continue
        pcm, rate = movie_audio(bodies)
        info = analyze(pcm, rate)
        wav = outdir / f"F{idx:04d}_movie_audio.wav"
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(pcm.shape[1])
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm.tobytes())
        flac = outdir / f"F{idx:04d}_movie_audio.flac"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(wav), "-ar", "44100", str(flac)], check=True)
        wav.unlink()
        print(f"F{idx:04d}: {info['duration']:.1f}s silent={info['silent_secs']}/{info['total_secs']}s meanrms={info['mean_rms']:.0f}", flush=True)


if __name__ == "__main__":
    main()
