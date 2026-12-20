# SPDX-License-Identifier: GPL-3.0-or-later
"""Sony VABp bank format (Persona 2 PS1 containers).

VAB block (vh_size bytes header, then sample data):
  +0x00 char[4] "pBAV" (u32 LE 0x56414270)
  +0x04 u16 version (7), u16 id (0)
  +0x08 u32 reserved (0)
  +0x0c u32 total_size (header + sample data)
  +0x10 u16 0xeeee (reserved)
  +0x12 u16 n_programs
  +0x14 u16 n_tones (sum of program tone counts)
  +0x16 u16 n_samples
  +0x18 u16 reserved (0 in files seen; program table follows at +0x20,
        bytes +0x18..+0x1f are the first program's preceding filler in
        some dumps because programs actually start at +0x20)
  +0x20 program[n_programs] x 16 bytes (table capacity 128):
        u8 num_tones, u8 volume (0..127), u8 filler(0xff), u8 filler(0xff),
        u8 pan (0x40 = center), u8 filler(0xff),
        u16 reserved, u16 first_tone_block (0xFFFF in file; patched by
        SsVabOpenHead), u32 reserved.
        (Byte offsets verified statistically over 5337 IS programs:
        byte1 varies 0..127, byte4 is pan-like, bytes 2/3/5 are 0xff.)
  +0x20+128*16 tone blocks: one 512-byte block (16 tones x 32 B) per
        program, in program order.
  tone (32 B): u8 priority, u8 mode, u8 volume, u8 pan, u8 root_note,
        u8 fine (1/128 semitone), u8 key_min, u8 key_max,
        u16 sample_start (0 in file), u16 reserved, u16 adsr1, u16 adsr2
        (SPU register format), u16 field14, u8 sample_id, u8 reserved,
        u8 reserved[8]
  vh_size-512: u16 sample_lengths[256] (sample 0 unused, length 0;
        sample i length in bytes = value * 8, version >= 5)
Sample data: samples 1..n_samples concatenated, each sample_size bytes
of SPU ADPCM. After all banks' sample data in a container there is a
trailing u32 per bank.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass


@dataclass(frozen=True)
class Program:
    index: int
    num_tones: int
    field1: int
    mode: int
    volume: int
    pan: int
    field5: int


@dataclass(frozen=True)
class Tone:
    program: int
    index_in_program: int
    priority: int
    mode: int
    volume: int
    pan: int
    root: int
    fine: int
    key_min: int
    key_max: int
    adsr1: int
    adsr2: int
    field14: int
    sample_id: int
    bend_down: int = 0   # file byte 12: pitch-bend range down, semitones
    bend_up: int = 0     # file byte 13: pitch-bend range up, semitones


@dataclass(frozen=True)
class Vab:
    version: int
    n_programs: int
    n_tones_field: int
    n_samples: int
    programs: tuple[Program, ...]
    tones: tuple[Tone, ...]          # only tones within num_tones of each program
    sample_lengths: tuple[int, ...]  # index by sample_id, bytes (value*8)
    seq_volume: int = 127            # header byte +0x18 (127 in practice; used as the first volume multiplier by libsnd)


def parse_vab(vh: bytes, sample_data_len: int) -> Vab:
    if vh[:4] != b"\x70\x42\x41\x56":
        raise ValueError("bad VABp magic")
    version, _vid = struct.unpack_from("<HH", vh, 4)
    total, = struct.unpack_from("<I", vh, 12)
    if total != len(vh) + sample_data_len:
        raise ValueError(f"total {total:#x} != vh {len(vh):#x} + samples {sample_data_len:#x}")
    n_programs, n_tones_field, n_samples = struct.unpack_from("<3H", vh, 0x12)
    programs: list[Program] = []
    tones: list[Tone] = []
    tone_base = 0x20 + 128 * 16
    for pi in range(n_programs):
        b = vh[0x20 + pi * 16 : 0x20 + pi * 16 + 16]
        # volume is byte1, pan is byte4; bytes 2/3/5 are 0xff filler
        prog = Program(pi, b[0], b[3], b[2], b[1], b[4], b[5])
        programs.append(prog)
        block = tone_base + pi * 512
        for ti in range(prog.num_tones):
            t = vh[block + ti * 32 : block + ti * 32 + 32]
            if len(t) < 32:
                raise ValueError("tone overruns vh")
            tones.append(Tone(
                pi, ti, t[0], t[1], t[2], t[3], t[4], t[5], t[6], t[7],
                struct.unpack_from("<H", t, 0x10)[0],
                struct.unpack_from("<H", t, 0x12)[0],
                struct.unpack_from("<H", t, 0x14)[0],
                t[0x16], t[12], t[13],
            ))
    la = len(vh) - 512
    raw_lens = struct.unpack_from("<256H", vh, la)
    unit = 8 if version >= 5 else 4
    sample_lengths = tuple(v * unit for v in raw_lens)
    return Vab(version, n_programs, n_tones_field, n_samples,
               tuple(programs), tuple(tones), sample_lengths, vh[0x18])
