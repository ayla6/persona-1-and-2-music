# SPDX-License-Identifier: GPL-3.0-or-later
"""SPU ADPCM decode (PS1): 16-byte blocks, 28 samples each.

Block: byte0 = shift (low nibble) | filter (high nibble, bits 4-6),
byte1 = flags (bit2 loop start, bit0 loop end/end, bit1 repeat),
bytes2-15 = 28 nibbles (low nibble = even sample).
Prediction filters: 0:(0,0) 1:(60,0) 2:(115,-52) 3:(98,-55) 4:(122,-60)
separate >>6 shifts with no rounding (DuckStation-exact), sample = (nibble<<12)>>shift + pred,
clamped to int16. Nibbles are signed 4-bit.
Flag combinations (psxspx): bits0-1 = 0 normal, 1 end+mute (jump to
loop address, release), 2 ignored, 3 end+repeat (jump to loop address).
Decoding stops after the first block with bit0 set.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

FILTERS = ((0, 0), (60, 0), (115, -52), (98, -55), (122, -60))


@dataclass(frozen=True)
class Decoded:
    samples: tuple[int, ...]
    loop_start: int | None    # sample index of loop-start block
    loop_end: int | None      # sample index just past loop-end block
    end_flag: int = 0         # flags byte of end block (1=end+mute, 3=end+repeat)


def decode(data: bytes) -> Decoded:
    data = data[: len(data) // 16 * 16]  # ignore trailing partial block (padding)
    out: list[int] = []
    old = older = 0
    loop_start: int | None = None
    loop_end: int | None = None
    end_flag = 0
    for blk in range(len(data) // 16):
        b = data[blk * 16 : blk * 16 + 16]
        shift = b[0] & 0xF
        filt = (b[0] >> 4) & 7
        if filt > 4:
            filt = 4  # padding blocks after the end flag may hold filler
        flags = b[1]
        if flags & 0x04 and loop_start is None:
            loop_start = blk * 28
        if flags & 0x01 and loop_end is None:
            loop_end = (blk + 1) * 28
        k0, k1 = FILTERS[filt]
        for i in range(28):
            byte = b[2 + i // 2]
            nib = (byte >> 4) if i & 1 else (byte & 0xF)
            if nib >= 8:
                nib -= 16
            s = ((nib << 12) >> shift) + ((old * k0) >> 6) + ((older * k1) >> 6)
            s = -32768 if s < -32768 else 32767 if s > 32767 else s
            older, old = old, s
            out.append(s)
        if flags & 0x01:
            end_flag = flags & 0x03
            break  # loop-end / end block is the last real block
    return Decoded(tuple(out), loop_start, loop_end, end_flag)


def write_wav(path: str, samples: tuple[int, ...], rate: int = 44100,
              loop_start: int | None = None, loop_end: int | None = None) -> None:
    """Write mono 16-bit WAV, with smpl chunk if loop set."""
    pcm = struct.pack(f"<{len(samples)}h", *samples)
    data_chunk = b"data" + struct.pack("<I", len(pcm)) + pcm
    fmt_chunk = b"fmt " + struct.pack("<IhhIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    extra = b""
    if loop_start is not None and loop_end is not None and loop_end > loop_start:
        period = round(1e9 / rate)
        smpl_body = struct.pack(
            "<9I", 0, 0, period, 60, 0, 0, 0, 1, 0
        ) + struct.pack("<6I", 0, 0, loop_start, loop_end, 0, 0)
        extra = b"smpl" + struct.pack("<I", len(smpl_body)) + smpl_body
        if len(smpl_body) % 2:
            extra += b"\0"
    riff_body = b"WAVE" + fmt_chunk + extra + data_chunk
    with open(path, "wb") as f:
        f.write(b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body)
