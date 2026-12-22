# SPDX-License-Identifier: GPL-3.0-or-later
"""Extract the soundtrack of the PS1 movies (MDEC video + XA audio interleaved).

Usage: extract_movies.py <disc.bin> <outdir> [--jobs N] [NAME ...]

Writes <outdir>/<name>.flac (44.1 kHz) for every movie of the disc and
movies.tsv (name, source, channels, duration, silent seconds, mean RMS)
in the parent of <outdir> when <outdir> is a game's flac/ folder (the
game folder itself), else in <outdir>. Movies with several audio
channels get one FLAC per channel
(<name>_chN.flac). Streams that are really voice/music XA banks (more
than 2 audio channels in one file, e.g. IS F0000 / EP F0865) are skipped;
use tools/extract_xa.py for those.

Disc types are detected automatically:
  Persona 2 discs (FILEPOS.DAT): every streamed file -> F<index>
  Persona 1 (plain ISO 9660):    every *.STR file     -> its file name
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import wave
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from tag_files import tag_output  # noqa: E402
from disc import Image  # noqa: E402
from xa_decode import decode_sector_data  # noqa: E402


def streams(im: Image) -> list[tuple[str, str, int, int]]:
    """[(name, source, lba, sectors)] of every movie-like stream on the disc."""
    try:
        files = [f for f in im.files() if f.raw]
    except Exception:
        files = []
    if files:
        return [(f"F{f.index:04d}", f"FILEPOS #{f.index}", f.lba, f.sectors) for f in files]
    out = []
    for path, rec in sorted(im.iso().items()):
        if path.upper().endswith(".STR"):
            out.append((Path(path).stem, path, rec.lba, -(-rec.size // 2048)))
    return out


def channel_audio(bodies: bytes) -> dict[int, tuple[np.ndarray, int]]:
    """Decode all audio sectors of a stream, separated by XA channel."""
    secs: dict[int, list[np.ndarray]] = {}
    rates: dict[int, int] = {}
    for i in range(len(bodies) // 2336):
        sub = bodies[i * 2336:i * 2336 + 8]
        if not (sub[2] & 0x04):  # audio bit
            continue
        chan, coding = sub[1], sub[3]
        stereo = bool(coding & 0x01)
        rates[chan] = 18900 if coding & 0x04 else 37800
        blk = decode_sector_data(bodies[i * 2336 + 8:i * 2336 + 8 + 2304], stereo)
        if blk.shape[1] == 1:
            blk = np.concatenate([blk, blk], axis=1)
        secs.setdefault(chan, []).append(blk)
    return {c: (np.concatenate(v, axis=0), rates[c]) for c, v in secs.items()}


def analyze(pcm: np.ndarray, rate: int) -> tuple[float, int, int, float]:
    mono = pcm.astype(np.float64).mean(axis=1)
    rms = [float(np.sqrt(np.mean(mono[s * rate:(s + 1) * rate] ** 2))) for s in range(len(mono) // rate)]
    return (len(mono) / rate, sum(1 for r in rms if r < 100), len(rms),
            float(np.mean(rms)) if rms else 0.0)


def do_one(args: tuple[str, str, str, int, int, str]) -> list[str]:
    disc, outdir, name, lba, sectors, source = args
    im = Image(disc)
    bodies = im.bodies(lba, sectors)
    chans = channel_audio(bodies)
    rows = []
    if len(chans) > 2:
        return [f"{name}\t{source}\t{len(chans)}\tSKIP (voice/music bank, use extract_xa.py)"]
    if not chans:
        return [f"{name}\t{source}\t0\tno audio"]
    for chan, (pcm, rate) in sorted(chans.items()):
        label = name if len(chans) == 1 else f"{name}_ch{chan}"
        dur, silent, total, mean = analyze(pcm, rate)
        wav = Path(outdir) / f"{label}.wav"
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm.tobytes())
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(wav), "-ar", "44100",
                        str(next(Path(outdir).glob(f"*({label}).flac"),   # keep a title given to the file
                                 Path(outdir) / f"{label}.flac"))], check=True)
        wav.unlink()
        rows.append(f"{label}\t{source}\t{len(chans)}\t{dur:.1f}\t{silent}/{total}\t{mean:.0f}")
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("disc")
    ap.add_argument("outdir")
    ap.add_argument("names", nargs="*")
    ap.add_argument("--jobs", type=int, default=4)
    args = ap.parse_args()
    out = Path(args.outdir)
    out.mkdir(parents=True, exist_ok=True)
    todo = [(args.disc, str(out), n, lba, secs, src)
            for n, src, lba, secs in streams(Image(args.disc))
            if not args.names or n in args.names]
    rows = ["name\tsource\taudio_channels\tduration_s\tsilent_s\tmean_rms"]
    with ProcessPoolExecutor(args.jobs) as ex:
        for r in ex.map(do_one, todo):
            for line in r:
                print(line, flush=True)
            rows += r
    if not args.names:
        tsv_path = out.parent / "movies.tsv" if out.name == "flac" else out / "movies.tsv"
        tsv_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    tag_output(out)


if __name__ == "__main__":
    main()
