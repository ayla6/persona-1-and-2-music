# SPDX-License-Identifier: GPL-3.0-or-later
"""Build a combined PS-X EXE for DuckStation testing: game exe image +
stub + params + one song container, entry = stub.

Usage: build_test_exe.py <disc.bin> <bgm.tsv> <game-exe> <stub.bin>
       <container-file-entry Fxxxx:n> <sid 0xXXXX> <out.exe> [--play-a2 N]
"""
from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from disc import Image  # noqa: E402
from inventory import positions  # noqa: E402
from parse_container import parse  # noqa: E402

STUB_ADDR = 0x801BC000
PARAMS_OFF = 0x200
CONTAINER_OFF = 0x1000


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("disc")
    ap.add_argument("game_exe")
    ap.add_argument("stub_bin")
    ap.add_argument("file_entry")  # F0010:0
    ap.add_argument("sid")
    ap.add_argument("out")
    ap.add_argument("--play-a2", type=int, default=0)
    args = ap.parse_args()
    sid = int(args.sid, 0)
    fidx_s, entry_s = args.file_entry.split(":")
    fidx, entry_n = int(fidx_s[1:]), int(entry_s)
    im = Image(args.disc)
    by_index = {f.index: f for f in im.files()}
    data = im.file_data(by_index[fidx])
    pos = positions(data)
    p = pos[entry_n]
    size = struct.unpack_from("<I", data, p + 4)[0]
    body = data[p + 8 : p + size]
    c = parse(body)
    ent = next(e for e in c.entries if e.sid == sid and e.field_a == 0)
    exe = Path(args.game_exe).read_bytes()
    t_addr, t_size = struct.unpack_from("<2I", exe, 0x18)
    stub = Path(args.stub_bin).read_bytes()
    need = (STUB_ADDR + CONTAINER_OFF + len(body)) - t_addr
    out_body = bytearray(max(t_size, need))
    out_body[0:t_size] = exe[0x800 : 0x800 + t_size]
    stub_off = STUB_ADDR - t_addr
    out_body[stub_off : stub_off + len(stub)] = stub
    vab0 = c.vabs[0]
    params = struct.pack(
        "<9I",
        STUB_ADDR + CONTAINER_OFF,
        vab0.offset,
        vab0.sample_offset + 4,
        c.vabs[1].offset if len(c.vabs) > 1 else 0,
        c.seq_offsets[ent.seq_index],
        c.vabs[1].sample_offset + 4 if len(c.vabs) > 1 else 0,
        ent.bank,
        args.play_a2,
        vab0.sample_size,
    )
    out_body[stub_off + PARAMS_OFF : stub_off + PARAMS_OFF + len(params)] = params
    coff = STUB_ADDR + CONTAINER_OFF - t_addr
    out_body[coff : coff + len(body)] = body
    hdr = bytearray(0x800)
    hdr[0:8] = b"PS-X EXE"
    struct.pack_into("<8I", hdr, 0x10, STUB_ADDR, 0x800780C0, t_addr, len(out_body), 0, 0, 0, 0)
    Path(args.out).write_bytes(bytes(hdr) + bytes(out_body))
    print(f"wrote {args.out} t_size={len(out_body):#x} container={len(body)} sid={sid:#x}")


if __name__ == "__main__":
    main()
