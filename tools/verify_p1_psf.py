# SPDX-License-Identifier: GPL-3.0-or-later
"""Play every p1/psf/*.minipsf through its real PSF stub (psxdrv --run-stub)
and compare the first seconds with the matching FLAC.

Usage: verify_p1_psf.py [p1_dir] [--seconds 40] [--jobs 6]
The stub (VBlank interrupt phase, cycle count) and the offline render differ
by sub-tick timing, so raw waveforms only match to a few percent on
percussive material. A song passes when the 10 ms RMS envelopes correlate
>= 0.92 and the log spectra >= 0.90 (a different song or a broken stub
scores far lower, typically < 0.7).
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

HERE = Path(__file__).parent


def check(mini: Path, flac: Path, lib: Path, secs: int, tmp: Path) -> tuple[str, float]:
    wav = tmp / (mini.stem.replace("/", "_") + ".wav")
    subprocess.run([str(HERE / "psxdrv"), str(lib), str(mini), str(wav), "--run-stub",
                    "--seconds", str(secs)], capture_output=True, check=True)
    with wave.open(str(wav)) as w:
        a = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(float).reshape(-1, 2).mean(1)
    wav.unlink()
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(flac), "-t", str(secs), "-f", "s16le", "-"],
                         capture_output=True, check=True).stdout
    b = np.frombuffer(raw, np.int16).astype(float).reshape(-1, 2).mean(1)
    n = (min(len(a), len(b)) // 441) * 441
    a, b = a[:n], b[:n]
    ea, eb = (np.sqrt((x.reshape(-1, 441) ** 2).mean(1)) for x in (a, b))
    env = float(np.corrcoef(ea, eb)[0, 1])

    def spec(x: np.ndarray) -> np.ndarray:
        m = len(x) // 4410 * 4410
        return np.log10(np.abs(np.fft.rfft(x[:m].reshape(-1, 4410) * np.hanning(4410), axis=1)) + 1).ravel()
    sp = float(np.corrcoef(spec(a), spec(b))[0, 1])
    best = min(env / 0.92, sp / 0.90) * 0.95
    return f"{mini.name}  env={env:.4f} spec={sp:.3f}", best


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("p1_dir", nargs="?", default="p1")
    ap.add_argument("--seconds", type=int, default=40)
    ap.add_argument("--jobs", type=int, default=6)
    args = ap.parse_args()
    root = Path(args.p1_dir)
    lib = next((root / "psf").glob("*.psflib"))
    rows = {}
    for ln in (root / "songlist.tsv").read_text(encoding="utf-8").splitlines()[1:]:
        c = ln.split("\t")
        if len(c) >= 12 and c[10]:
            rows[c[0]] = (root / c[11], root / c[10], min(args.seconds, int(float(c[3]) - float(c[4] or 0))))
    bad = 0
    with tempfile.TemporaryDirectory() as td, ThreadPoolExecutor(args.jobs) as ex:
        futs = {n: ex.submit(check, m, f, lib, sec, Path(td)) for n, (m, f, sec) in rows.items()}
        for n, fu in futs.items():
            name, corr = fu.result()
            ok = corr >= 0.95
            bad += not ok
            print(f"{'ok  ' if ok else 'FAIL'} {corr:.4f} {n}")
    print(f"{len(rows) - bad}/{len(rows)} pass")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
