# SPDX-License-Identifier: GPL-3.0-or-later
"""Linear-sweep disassembly scan (capstone, MIPS32 LE) for SPU/DMA references.

Usage: python3 tools/disasm_scan.py <exe-file> <ram-base-hex> <out.txt>
Writes all instructions mentioning 0x1f80 immediates or the given literal
addresses, with +/- context lines, to out.txt; prints a summary.
"""
from __future__ import annotations

import argparse
import struct
import sys

import capstone


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("exe")
    ap.add_argument("ram_base")  # hex, addr of file offset 0
    ap.add_argument("out")
    args = ap.parse_args()
    ram0 = int(args.ram_base, 16)
    data = open(args.exe, "rb").read()
    md = capstone.Cs(capstone.CS_ARCH_MIPS, capstone.CS_MODE_MIPS32 + capstone.CS_MODE_LITTLE_ENDIAN)
    md.skipdata = True
    insns = list(md.disasm(data, ram0))
    print(f"{len(insns)} instructions")
    lines: list[str] = []
    interesting: list[int] = []
    for i, ins in enumerate(insns):
        text = f"{ins.mnemonic} {ins.op_str}"
        if "0x1f80" in text or "0x1f801" in text:
            interesting.append(i)
    print(f"{len(interesting)} instructions mention 0x1f80")
    want: set[int] = set()
    for i in interesting:
        want.update(range(max(0, i - 6), min(len(insns), i + 7)))
    prev = -10
    for i in sorted(want):
        if i > prev + 1:
            lines.append("---")
        ins = insns[i]
        mark = ">>" if i in interesting else "  "
        lines.append(f"{mark} {ins.address:#010x}: {ins.mnemonic} {ins.op_str}")
        prev = i
    open(args.out, "w").write("\n".join(lines) + "\n")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
