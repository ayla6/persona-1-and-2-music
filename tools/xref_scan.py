# SPDX-License-Identifier: GPL-3.0-or-later
"""Find MIPS xrefs to target addresses in a PS-X EXE (lui+addiu/ori/lw/sw pairs),
plus lui 0x1f80 uses with SPU (0xc00-0xdff) or DMA (0x1000-0x10ff) offsets.
Usage: xref_scan.py <exe> <ram-base-hex> <target1,target2,...>
"""
from __future__ import annotations

import argparse

import capstone
from capstone.mips import MIPS_OP_IMM, MIPS_OP_MEM, MIPS_OP_REG


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("exe")
    ap.add_argument("ram_base")
    ap.add_argument("targets")
    args = ap.parse_args()
    ram0 = int(args.ram_base, 16)
    targets = {int(t, 16) for t in args.targets.split(",") if t}
    data = open(args.exe, "rb").read()
    md = capstone.Cs(capstone.CS_ARCH_MIPS, capstone.CS_MODE_MIPS32 + capstone.CS_MODE_LITTLE_ENDIAN)
    md.detail = True
    insns = list(md.disasm(data, ram0))
    lui_state: dict[int, int] = {}  # reg id -> value (hi<<16, possibly extended)
    for ins in insns:
        if ins.mnemonic == "lui" and len(ins.operands) == 2:
            lui_state[ins.operands[0].reg] = ins.operands[1].imm << 16
            continue
        ops = ins.operands
        # addiu/ori/addi dst, src, imm
        if ins.mnemonic in ("addiu", "ori", "addi") and len(ops) == 3 and ops[2].type == MIPS_OP_IMM:
            src = ops[1].reg
            if src in lui_state:
                addr = (lui_state[src] + ops[2].imm) & 0xFFFFFFFF
                if addr in targets:
                    print(f"xref @{ins.address:#x}: {ins.mnemonic} {ins.op_str} -> {addr:#x}")
                base = lui_state[src]
                if base == 0x1F800000 and (0xC00 <= addr - base <= 0xDFF or 0x1000 <= addr - base <= 0x10FF):
                    print(f"IO @{ins.address:#x}: {ins.mnemonic} {ins.op_str} -> {addr:#x}")
                lui_state[ops[0].reg] = addr
                continue
        # load/store offset(base)
        for op in ops:
            if op.type == MIPS_OP_MEM and op.mem.base in lui_state:
                addr = (lui_state[op.mem.base] + op.mem.disp) & 0xFFFFFFFF
                if addr in targets:
                    print(f"xref @{ins.address:#x}: {ins.mnemonic} {ins.op_str} -> {addr:#x}")
                base = lui_state[op.mem.base]
                if base == 0x1F800000 and (0xC00 <= addr - base <= 0xDFF or 0x1000 <= addr - base <= 0x10FF):
                    print(f"IO @{ins.address:#x}: {ins.mnemonic} {ins.op_str} -> {addr:#x}")
        # any other write to a reg invalidates it (approx: dst is first operand for most)
        if ops and ops[0].type == MIPS_OP_REG and ins.mnemonic not in ("sw", "sb", "sh", "swl", "swr", "beq", "bne", "beqz", "bnez"):
            lui_state.pop(ops[0].reg, None)


if __name__ == "__main__":
    main()
