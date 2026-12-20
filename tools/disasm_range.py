# SPDX-License-Identifier: GPL-3.0-or-later
"""Disassemble a RAM range of a PS-X EXE file with capstone.

Usage: disasm_range.py <exe> <ram-base-hex> <start-hex> <end-hex> [out]
"""
from __future__ import annotations

import argparse

import capstone


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("exe")
    ap.add_argument("ram_base")
    ap.add_argument("start")
    ap.add_argument("end")
    ap.add_argument("out", nargs="?")
    args = ap.parse_args()
    ram0 = int(args.ram_base, 16)
    start = int(args.start, 16)
    end = int(args.end, 16)
    data = open(args.exe, "rb").read()
    off = start - ram0
    chunk = data[off : off + (end - start)]
    md = capstone.Cs(capstone.CS_ARCH_MIPS, capstone.CS_MODE_MIPS32 + capstone.CS_MODE_LITTLE_ENDIAN)
    md.skipdata = True
    lines = []
    for ins in md.disasm(chunk, start):
        lines.append(f"{ins.address:#010x}: {ins.mnemonic:<10} {ins.op_str}")
    text = "\n".join(lines) + "\n"
    if args.out:
        open(args.out, "w").write(text)
        print(f"wrote {args.out} ({len(lines)} insns)")
    else:
        print(text)


if __name__ == "__main__":
    main()
