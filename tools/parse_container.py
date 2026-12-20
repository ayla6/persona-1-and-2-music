# SPDX-License-Identifier: GPL-3.0-or-later
"""Parse kind-3 sound containers (SEQp/VABp).

Layout (validated against SEQp/VABp tag positions on both discs):
  +0x00 u32  sample_data_offset (= header_len + sum(seq_sizes) + sum(vh_sizes))
  +0x04 u8   group_id (fe/ff/0c/0d/02/08/07/fd...)
  +0x05 u8   subtype: 1 = one VAB bank, 2 = two VAB banks
  +0x06 u16  n_entries (SE/song definitions in the table below; may alias)
  +0x08 u32  nseq (SEQ blocks; seq_sizes[] has this many entries)
  +0x0c char name[8] (NUL padded)
  +0x14 u32  seq_sizes[nseq]
  +0x.. u32  vh_sizes[subtype]   (VAB header sizes; sample data of all banks
             follows the VAB headers)
  +0x.. entry[n_entries] x 6 bytes: u16 sid, u8 seq_index, u8 bank,
             u8 field_a, u8 field_b
  +0x.. u16  0 terminator, pad to 4-byte boundary
  then nseq SEQp blocks, then subtype-many VABp blocks (headers only,
  back to back), then the banks' sample areas concatenated. Each bank's
  sample area is: u32 sample_size prefix (= VABp_i.total_size -
  vh_sizes[i] = sum of sample lengths), then that many bytes of
  SPU-ADPCM sample data. (Verified on every container of every disc:
  the prefix of bank i sits at sample_off + sum_{j<i}(4+size_j).)
"""
from __future__ import annotations

import struct
from dataclasses import dataclass


@dataclass(frozen=True)
class SeqEntry:
    sid: int
    seq_index: int
    bank: int
    field_a: int
    field_b: int


@dataclass(frozen=True)
class VabInfo:
    offset: int            # of VABp tag, in body
    header_size: int
    total_size: int        # VABp+12 field
    sample_offset: int     # in body
    sample_size: int       # total_size - header_size


@dataclass(frozen=True)
class Container:
    total: int
    group: int
    subtype: int
    n_entries: int
    nseq: int
    name: str
    seq_sizes: tuple[int, ...]
    vh_sizes: tuple[int, ...]
    entries: tuple[SeqEntry, ...]
    header_len: int
    seq_offsets: tuple[int, ...]
    vabs: tuple[VabInfo, ...]

    @property
    def sample_offset(self) -> int:
        return self.total


def parse(body: bytes) -> Container:
    if len(body) < 0x14:
        raise ValueError("short body")
    total, = struct.unpack_from("<I", body, 0)
    group, subtype = body[4], body[5]
    if not 1 <= subtype <= 8:
        raise ValueError(f"bad subtype {subtype}")
    n_entries, = struct.unpack_from("<H", body, 6)
    nseq, = struct.unpack_from("<I", body, 8)
    name = body[12:20].split(b"\0")[0].decode("ascii", "replace")
    off = 0x14
    seq_sizes = struct.unpack_from(f"<{nseq}I", body, off)
    off += 4 * nseq
    vh_sizes = struct.unpack_from(f"<{subtype}I", body, off)
    off += 4 * subtype
    entries: list[SeqEntry] = []
    for _ in range(n_entries):
        sid, idx, bank, fa, fb = struct.unpack_from("<HBBBB", body, off)
        entries.append(SeqEntry(sid, idx, bank, fa, fb))
        off += 6
    off = (off + 2 * subtype + 3) & ~3  # per-bank u16 terminators (0), pad to 4
    header_len = off
    seq_offsets: list[int] = []
    cur = header_len
    for sz in seq_sizes:
        seq_offsets.append(cur)
        cur += sz
    vab_offset = cur
    for so in seq_offsets:
        if body[so : so + 4] != b"\x70\x51\x45\x53":
            raise ValueError(f"no SEQp at {so:#x} (bytes {body[so:so+4]!r})")
    vabs: list[VabInfo] = []
    voff = vab_offset
    sample_off = vab_offset + sum(vh_sizes)
    # sample areas follow all VAB headers, bank by bank; each area starts
    # with a u32 sample-size prefix, then the ADPCM bytes
    cur_sample = sample_off
    for vh in vh_sizes:
        if body[voff : voff + 4] != b"\x70\x42\x41\x56":
            raise ValueError(f"no VABp at {voff:#x}")
        vtotal, = struct.unpack_from("<I", body, voff + 12)
        vabs.append(VabInfo(voff, vh, vtotal, cur_sample, vtotal - vh))
        voff += vh
        cur_sample += 4 + (vtotal - vh)
    if sample_off != total:
        raise ValueError(f"sample_off {sample_off:#x} != total {total:#x}")
    if cur_sample != len(body):
        raise ValueError(f"sample areas end {cur_sample:#x} != body len {len(body):#x}")
    c = Container(total, group, subtype, n_entries, nseq, name, seq_sizes, vh_sizes,
                  tuple(entries), header_len, tuple(seq_offsets), tuple(vabs))
    return c
