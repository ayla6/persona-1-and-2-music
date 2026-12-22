# SPDX-License-Identifier: GPL-3.0-or-later
"""Extract the XA music streams of Innocent Sin and Eternal Punishment.

For each clip (channel, start..end sector, counted within that channel)
of the game's voice/music XA file, writes
  <xa_dir>/<name>.xa      original sector bodies (2336 B each, file order)
  <flac_dir>/<name>.flac  decoded audio, 44.1 kHz stereo FLAC
Clip tables (found by listening/analysis; everything else in these
streams is voice, see <game>/FORMAT.md):
  is  F0000: ch5 clip 15, ch6 clip 32, ch7 whole channel
  ep  F0865: ch5 and ch7, whole channels
Usage: extract_xa.py <is|ep> <disc.bin> <xa_dir> <flac_dir>

Inspection mode, for checking other channels or other discs' streams
(Sumaru TV: F0000, IS Demo: F0889):
  extract_xa.py --inspect <disc.bin> <file_index> <outdir>
decodes every audio channel of that file, splits it at silences
(>= 0.5 s under RMS 150) into <outdir>/chN_KK.flac and writes
<outdir>/clips.tsv. Nothing there is part of the deliverables.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from disc import Image  # noqa: E402
from tag_files import tag_output  # noqa: E402
from xa_decode import decode_sector_data  # noqa: E402

# game -> (file index, [(name, channel, start, end)]); end None = to channel end
GAMES = {
    "is": (0, [
        ("xa_ch5_clip15", 5, 932, 3330),
        ("xa_ch6_clip32", 6, 1553, 3391),
        ("xa_ch7_channel", 7, 0, 3347),
    ]),
    "ep": (865, [
        ("xa_ch5_channel", 5, 0, None),
        ("xa_ch7_channel", 7, 0, None),
    ]),
}
SILENCE_RMS = 150
MIN_SILENCE_S = 0.5
MIN_CLIP_S = 1.0


def write_flac(pcm: np.ndarray, rate: int, path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "s16le", "-ar", str(rate), "-ac", "2",
         "-i", "-", "-ar", "44100", str(path)],
        input=pcm.astype("<i2").tobytes(), check=True)


def stream_bodies(disc: str, idx: int) -> bytes:
    im = Image(disc)
    f = next(f for f in im.files() if f.index == idx)
    return im.bodies(f.lba, f.sectors)


def decode_range(bodies: bytes, ch: int, start: int, end: int | None) -> tuple[bytes, np.ndarray, int]:
    """Sectors [start,end) of channel ch (index counts that channel's
    sectors only). Returns (raw sector bodies, stereo pcm, rate)."""
    raw, parts, rate, idx = bytearray(), [], 37800, -1
    for i in range(len(bodies) // 2336):
        sub = bodies[i * 2336: i * 2336 + 8]
        if sub[1] != ch:
            continue
        idx += 1
        if idx < start or (end is not None and idx >= end):
            continue
        raw += bodies[i * 2336: i * 2336 + 2336]
        if not (sub[2] & 0x04):
            continue
        rate = 18900 if sub[3] & 4 else 37800
        blk = decode_sector_data(bodies[i * 2336 + 8: i * 2336 + 8 + 2304], bool(sub[3] & 1))
        if blk.shape[1] == 1:
            blk = np.concatenate([blk, blk], axis=1)
        parts.append(blk)
    return bytes(raw), np.concatenate(parts, axis=0), rate


def split_clips(pcm: np.ndarray, rate: int) -> list[tuple[int, int]]:
    win = rate // 20  # 50 ms
    mono = pcm.astype(np.float64).mean(axis=1)
    n = len(mono) // win
    rms = np.sqrt((mono[: n * win].reshape(n, win) ** 2).mean(axis=1))
    need = int(MIN_SILENCE_S * 20)
    clips, start, run = [], None, 0
    for i, quiet in enumerate(rms < SILENCE_RMS):
        if quiet:
            run += 1
            if run == need and start is not None:
                clips.append((start, i - need + 1))
                start = None
        else:
            if start is None:
                start = i
            run = 0
    if start is not None:
        clips.append((start, n))
    return [(a * win, b * win) for a, b in clips if (b - a) / 20 >= MIN_CLIP_S]


def inspect(disc: str, idx: int, outdir: Path) -> None:
    outdir.mkdir(parents=True, exist_ok=True)
    bodies = stream_bodies(disc, idx)
    chans = sorted({bodies[i * 2336 + 1] for i in range(len(bodies) // 2336) if bodies[i * 2336 + 2] & 4})
    rows = ["channel\tclip\tstart_s\tdur_s"]
    for ch in chans:
        raw, pcm, rate = decode_range(bodies, ch, 0, None)
        clips = split_clips(pcm, rate)
        for k, (a, b) in enumerate(clips):
            write_flac(pcm[a:b], rate, outdir / f"ch{ch}_{k:02d}.flac")
            rows.append(f"{ch}\t{k}\t{a / rate:.2f}\t{(b - a) / rate:.2f}")
        print(f"ch{ch}: {len(raw) // 2336} sectors, {len(pcm) / rate:.1f}s, {len(clips)} clips", flush=True)
    (outdir / "clips.tsv").write_text("\n".join(rows) + "\n")


def main() -> None:
    if sys.argv[1] == "--inspect":
        inspect(sys.argv[2], int(sys.argv[3]), Path(sys.argv[4]))
        return
    game, disc, xa_dir, flac_dir = sys.argv[1], sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])
    idx, clips = GAMES[game]
    xa_dir.mkdir(parents=True, exist_ok=True)
    flac_dir.mkdir(parents=True, exist_ok=True)
    bodies = stream_bodies(disc, idx)
    print(f"F{idx:04d}: {len(bodies) // 2336} sectors", flush=True)
    for name, ch, start, end in clips:
        raw, pcm, rate = decode_range(bodies, ch, start, end)
        (xa_dir / f"{name}.xa").write_bytes(raw)
        write_flac(pcm, rate, flac_dir / f"{name}.flac")
        print(f"{name}: {len(raw)} raw bytes, {len(pcm) / rate:.1f}s @ {rate} Hz", flush=True)
    tag_output(flac_dir)


if __name__ == "__main__":
    main()
