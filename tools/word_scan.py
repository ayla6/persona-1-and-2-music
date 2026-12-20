# SPDX-License-Identifier: GPL-3.0-or-later
"""Word-level MIPS scan (robust to data interleaving): find lui+addiu/ori/lw/sw
sequences forming target addresses, and SPU/DMA register accesses via lui 0x1f80."""
from __future__ import annotations

import argparse
import struct


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("exe")
    ap.add_argument("ram_base")
    ap.add_argument("targets")
    ap.add_argument("--window", type=int, default=8)
    args = ap.parse_args()
    ram0 = int(args.ram_base, 16)
    targets = {int(t, 16) for t in args.targets.split(",") if t}
    data = open(args.exe, "rb").read()
    n = len(data) // 4
    words = struct.unpack(f"<{n}I", data[: n * 4])
    for i, w in enumerate(words):
        if (w >> 26) != 0x0F or ((w >> 21) & 31) != 0:  # lui rt, imm
            continue
        rt = (w >> 16) & 31
        hi = (w & 0xFFFF) << 16
        for j in range(i + 1, min(n, i + 1 + args.window)):
            w2 = words[j]
            op = w2 >> 26
            rs = (w2 >> 21) & 31
            rt2 = (w2 >> 16) & 31
            imm = w2 & 0xFFFF
            simm = imm - 0x10000 if imm & 0x8000 else imm
            if rs != rt:
                continue
            if op in (0x09, 0x08):  # addiu/addi rt2, rs, imm
                addr = (hi + simm) & 0xFFFFFFFF
                if addr in targets:
                    print(f"xref lui@{ram0+i*4:#x} addiu@{ram0+j*4:#x} -> {addr:#x}")
                if hi == 0x1F800000 and (0xC00 <= (addr & 0xFFFF) <= 0xDFF or 0x1000 <= (addr & 0xFFFF) <= 0x10FF):
                    print(f"IO lui@{ram0+i*4:#x} addiu@{ram0+j*4:#x} -> {addr:#x}")
            elif op == 0x0D:  # ori
                addr = (hi | imm) & 0xFFFFFFFF
                if addr in targets:
                    print(f"xref lui@{ram0+i*4:#x} ori@{ram0+j*4:#x} -> {addr:#x}")
                if hi == 0x1F800000 and (0xC00 <= imm <= 0xDFF or 0x1000 <= imm <= 0x10FF):
                    print(f"IO lui@{ram0+i*4:#x} ori@{ram0+j*4:#x} -> {addr:#x}")
            elif op in (0x23, 0x21, 0x20, 0x25, 0x24):  # lw/lh/lb/lhu/lbu offset(rs)
                addr = (hi + simm) & 0xFFFFFFFF
                if addr in targets:
                    print(f"xref lui@{ram0+i*4:#x} load@{ram0+j*4:#x} -> {addr:#x}")
                if hi == 0x1F800000 and (0xC00 <= (addr & 0xFFFF) <= 0xDFF or 0x1000 <= (addr & 0xFFFF) <= 0x10FF):
                    print(f"IO lui@{ram0+i*4:#x} load@{ram0+j*4:#x} -> {addr:#x}")
            elif op in (0x2B, 0x29, 0x28):  # sw/sh/sb
                addr = (hi + simm) & 0xFFFFFFFF
                if addr in targets:
                    print(f"xref lui@{ram0+i*4:#x} store@{ram0+j*4:#x} -> {addr:#x}")
                if hi == 0x1F800000 and (0xC00 <= (addr & 0xFFFF) <= 0xDFF or 0x1000 <= (addr & 0xFFFF) <= 0x10FF):
                    print(f"IO lui@{ram0+i*4:#x} store@{ram0+j*4:#x} -> {addr:#x}")


if __name__ == "__main__":
    main()
