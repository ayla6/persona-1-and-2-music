# SPDX-License-Identifier: GPL-3.0-or-later
"""Extract the IS XA long music clips in original form.

For each clip (channel, start_sector, end_sector) in F0000.EXT sector
units of that channel, writes the raw XA sector bodies (2336 bytes
each, file order) to <out>/<name>.xa — the original bytes as stored
on disc. The 44.1 kHz FLAC renders live in is/flac/ alongside these.
Usage: extract_xa_clips.py <disc.bin> <outdir>
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from disc import Image  # noqa: E402
from xa_decode import decode_sector_data  # noqa: E402

CLIPS = [
    ("xa_ch5_clip15", 5, 932, 3330),
    ("xa_ch6_clip32", 6, 1553, 3391),
    ("xa_ch7_channel", 7, 0, 3347),
]


def main() -> None:
    disc, outdir = Path(sys.argv[1]), Path(sys.argv[2])
    outdir.mkdir(parents=True, exist_ok=True)
    im = Image(str(disc))
    f0 = next(f for f in im.files() if f.index == 0)
    bodies = im.file_bodies_streamed(f0) if hasattr(im, "file_bodies_streamed") else im.bodies(f0.lba, f0.sectors)[: f0.size]
    print(f"F0000 bodies: {len(bodies)} bytes, {len(bodies) // 2336} sectors")
    for name, channel, start, end in CLIPS:
        raw = bytearray()
        pcm_parts = []
        rate = 37800
        chan_idx = -1
        for i in range(len(bodies) // 2336):
            sub = bodies[i * 2336: i * 2336 + 8]
            if sub[1] != channel:
                continue
            chan_idx += 1
            if chan_idx < start or chan_idx >= end:
                continue
            raw += bodies[i * 2336: i * 2336 + 2336]
            if not (sub[2] & 0x04):
                continue
            coding = sub[3]
            stereo = bool(coding & 0x01)
            rate = 18900 if coding & 0x04 else 37800
            data = bodies[i * 2336 + 8: i * 2336 + 8 + 2304]
            pcm_parts.append(decode_sector_data(data, stereo))
        (outdir / f"{name}.xa").write_bytes(bytes(raw))
        pcm = np.concatenate(pcm_parts, axis=0) if pcm_parts else np.zeros((0, 2), np.int16)
        print(f"{name}: {len(raw)} raw bytes, {len(pcm)} decoded frames @ {rate} Hz (frame count only)")


if __name__ == "__main__":
    main()
