# SPDX-License-Identifier: GPL-3.0-or-later
"""CD-XA ADPCM decode for the IS XA voice stream (F0000.EXT).

Sector bodies are 2336 bytes: 8-byte subheader (file, channel, submode,
coding x2) then 2324 bytes data (18 sound groups of 128 bytes + tail).
4-bit group: 16 header bytes (param per unit: high nibble filter 0-3,
low nibble shift; bytes0-3 units0-3, bytes8-11 units4-7), then 28 words
(byte k = units 2k low nibble, 2k+1 high nibble). Stereo: even units left.
Sample: s = (t<<12)>>shift + ((old*POS[f] + older*NEG[f] + 32)>>6), clamp.
POS=(0,60,115,98), NEG=(0,0,-52,-55). Rate 37800 stereo / mono half 18900.
"""
from __future__ import annotations

import numpy as np

GROUPS = 18
GROUP = 128
UNIT = 28
POS = (0, 60, 115, 98)
NEG = (0, 0, -52, -55)


def decode_sector_data(data: bytes, stereo: bool) -> np.ndarray:
    """Sound data (2304 bytes) of one sector -> int16 (n, channels)."""
    groups = np.frombuffer(data, np.uint8).reshape(-1, GROUP)
    channels = 2 if stereo else 1
    params = np.concatenate([groups[:, 0:4], groups[:, 8:12]], axis=1)
    words = groups[:, 16:].reshape(-1, UNIT, 4)
    nib = np.zeros((len(groups), 8, UNIT), np.int64)
    nib[:, 0::2] = (words & 15).transpose(0, 2, 1)
    nib[:, 1::2] = (words >> 4).transpose(0, 2, 1)
    nib = np.where(nib >= 8, nib - 16, nib)
    out = np.zeros((len(groups) * 8 // channels * UNIT, channels), np.int16)
    for c in range(channels):
        units = nib[:, c::channels].reshape(-1, UNIT).tolist()
        unit_params = params[:, c::channels].reshape(-1).tolist()
        samples: list[int] = []
        old = older = 0
        for unit, p in zip(units, unit_params):
            f = min(p >> 4, 3)
            shift = p & 15
            if shift > 12:
                shift = 9
            for t in unit:
                s = ((t << 12) >> shift) + ((old * POS[f] + older * NEG[f] + 32) >> 6)
                s = -32768 if s < -32768 else 32767 if s > 32767 else s
                older, old = old, s
                samples.append(s)
        out[:, c] = samples
    return out


def decode_clip(bodies: bytes, channel: int, start_sector: int, end_sector: int) -> tuple[np.ndarray, int]:
    """Decode XA sectors [start,end) within a channel (sector index counts
    only that channel's sectors, in file order). Returns (pcm, rate)."""
    secs = []
    chan_idx = -1
    rate = 37800
    for i in range(len(bodies) // 2336):
        sub = bodies[i * 2336 : i * 2336 + 8]
        if sub[1] != channel:
            continue
        chan_idx += 1
        if chan_idx < start_sector or chan_idx >= end_sector:
            continue
        if not (sub[2] & 0x04):  # audio bit
            continue
        coding = sub[3]
        stereo = bool(coding & 0x01)
        rate = 18900 if coding & 0x04 else 37800
        data = bodies[i * 2336 + 8 : i * 2336 + 8 + 2304]
        secs.append(decode_sector_data(data, stereo))
    if not secs:
        return np.zeros((0, 1), np.int16), rate
    return np.concatenate(secs, axis=0), rate
