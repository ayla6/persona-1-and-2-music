# SPDX-License-Identifier: GPL-3.0-or-later
"""Sony libseq SEQp sequence format (as used by Persona 2 PS1).

SEQ block:
  +0x00 char[4] "pQES" (u32 LE 0x53455170)
  +0x04 u32: bytes 00 00 00 01 (version byte at +7 must be 1)
  +0x08 u16 BE resolution (ticks per quarter: 384 or 480)
  +0x0a u24 BE tempo (microseconds per quarter)
  +0x0d u8, +0x0e u8: first-event bytes (usually 04 02; stored by SsSeqOpen
        at seq+0x24/+0x25; treated by the tick as a no-op running-status
        event with status 0)
  +0x0f events, each: [status] data bytes... then VLQ delta (postfix),
        running status for status < 0x80.
  Statuses: 8n note-off, 9n note-on (data: note, velocity), Bn control
  change (controller, value), Cn program change (program), En pitch bend
  (lsb, msb), FF meta (type; 2F = end of sequence, otherwise 3 data bytes
  = BE u24 tempo). Delta VLQ: 7-bit groups, high bit = continue; value is
  in resolution ticks (driver multiplies by 10 internally).
"""
from __future__ import annotations

import struct
from dataclasses import dataclass


@dataclass(frozen=True)
class SeqEvent:
    tick: int
    status: int          # full status incl. channel, 0xFF for meta, 0 for the header no-op
    data: tuple[int, ...]


@dataclass(frozen=True)
class Seq:
    resolution: int
    tempo: int
    events: tuple[SeqEvent, ...]
    end_tick: int


def parse_seq(block: bytes) -> Seq:
    if len(block) < 16 or block[:4] != b"\x70\x51\x45\x53":
        raise ValueError("bad SEQp magic")
    if block[7] != 1:
        raise ValueError(f"bad SEQ version {block[7]}")
    resolution, = struct.unpack_from(">H", block, 8)
    tempo = int.from_bytes(block[10:13], "big")
    pos = 13
    tick = 0
    running = 0
    events: list[SeqEvent] = []
    n = len(block)
    def vlq(p: int) -> tuple[int, int]:
        v = 0
        while True:
            if p >= n:
                raise ValueError("VLQ overruns block")
            b = block[p]
            p += 1
            v = (v << 7) | (b & 0x7F)
            if not (b & 0x80):
                return v, p
    while pos < n:
        first = block[pos]
        pos += 1
        if first & 0x80:
            status = first
            running = first
        else:
            status = running
            pos -= 1  # re-read as data1
        hi = status & 0xF0
        if status == 0xFF:
            if pos >= n:
                raise ValueError("FF meta overruns")
            mtype = block[pos]
            pos += 1
            if mtype == 0x2F:
                delta, pos = vlq(pos)
                events.append(SeqEvent(tick, 0xFF, (mtype,)))
                tick += delta
                break
            data = tuple(block[pos : pos + 3])
            if len(data) < 3:
                raise ValueError("FF meta data overruns")
            pos += 3
            delta, pos = vlq(pos)
            events.append(SeqEvent(tick, 0xFF, (mtype,) + data))
            tick += delta
            continue
        if hi == 0xC0 or hi == 0xD0:
            ndata = 1
        elif hi in (0x80, 0x90, 0xA0, 0xB0, 0xE0):
            ndata = 2
        elif status == 0:
            ndata = 2  # header no-op event (04 02 delta)
        else:
            raise ValueError(f"unsupported status {status:#04x} at {pos - 1:#x}")
        data = tuple(block[pos : pos + ndata])
        if len(data) < ndata:
            raise ValueError("event data overruns")
        pos += ndata
        delta, pos = vlq(pos)
        events.append(SeqEvent(tick, status, data))
        tick += delta
    else:
        raise ValueError("no FF 2F end marker")
    if any(block[pos:]):
        raise ValueError(f"trailing nonzero bytes: pos {pos:#x} != len {n:#x}")
    return Seq(resolution, tempo, tuple(events), tick)
