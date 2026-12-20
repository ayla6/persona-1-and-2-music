# SPDX-License-Identifier: GPL-3.0-or-later
"""Minimal MIPS I assembler for the PSF stub subset used in stub_*.asm.

Supports only the instruction forms those stubs use (lui/ori/addiu/addi,
loads/stores, branches, j/jal, addu/move/sll/sra, nop) plus labels and
`;` comments. Directives (.psx/.create/.close) are ignored; the origin
address is given with --origin.

Usage: asm_stub.py <in.asm> <out.bin> --origin 0x801bc000
"""
from __future__ import annotations

import argparse
import re
import struct
import sys

REGS = {
    "zero": 0, "at": 1, "v0": 2, "v1": 3,
    "a0": 4, "a1": 5, "a2": 6, "a3": 7,
    "t0": 8, "t1": 9, "t2": 10, "t3": 11, "t4": 12, "t5": 13, "t6": 14, "t7": 15,
    "s0": 16, "s1": 17, "s2": 18, "s3": 19, "s4": 20, "s5": 21, "s6": 22, "s7": 23,
    "t8": 24, "t9": 25, "k0": 26, "k1": 27, "gp": 28, "sp": 29, "fp": 30, "ra": 31,
}


def reg(name: str) -> int:
    name = name.strip().lower()
    if name.startswith("$"):
        name = name[1:]
    if name in REGS:
        return REGS[name]
    raise ValueError(f"unknown register {name}")


def imm(text: str) -> int:
    text = text.strip()
    neg = text.startswith("-")
    if neg:
        text = text[1:]
    v = int(text, 0)
    return -v if neg else v


def split_operands(rest: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in rest:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def encode(line: str, pc: int, labels: dict[str, int]) -> int:
    parts = line.split(None, 1)
    op = parts[0].lower()
    rest = parts[1] if len(parts) > 1 else ""
    args = split_operands(rest) if rest else []

    def target(text: str) -> int:
        text = text.strip()
        if text in labels:
            return labels[text]
        return imm(text)

    def branch_off(text: str) -> int:
        return ((target(text) - (pc + 4)) >> 2) & 0xFFFF

    def mem(text: str) -> tuple[int, int]:
        m = re.match(r"(-?0x[0-9a-fA-F]+|-?\d+)?\((\$?\w+)\)", text.strip())
        if not m:
            raise ValueError(f"bad memory operand {text}")
        off = imm(m.group(1)) if m.group(1) else 0
        return reg(m.group(2)), off

    if op == "nop":
        return 0
    if op == "lui":
        return (0x0F << 26) | (reg(args[0]) << 16) | (imm(args[1]) & 0xFFFF)
    if op == "move":
        return (reg(args[1]) << 21) | (reg(args[0]) << 11) | 0x21
    if op == "addu":
        return (reg(args[1]) << 21) | (reg(args[2]) << 16) | (reg(args[0]) << 11) | 0x21
    if op == "subu":
        return (reg(args[1]) << 21) | (reg(args[2]) << 16) | (reg(args[0]) << 11) | 0x23
    if op in ("sll", "sra", "srl"):
        funct = {"sll": 0x00, "srl": 0x02, "sra": 0x03}[op]
        return (reg(args[1]) << 16) | (reg(args[0]) << 11) | ((imm(args[2]) & 31) << 6) | funct
    if op == "jr":
        return (reg(args[0]) << 21) | 0x08
    if op in ("j", "jal"):
        opcode = 0x02 if op == "j" else 0x03
        return (opcode << 26) | ((target(args[0]) >> 2) & 0x03FFFFFF)
    if op in ("beq", "bne"):
        opcode = 0x04 if op == "beq" else 0x05
        return (opcode << 26) | (reg(args[0]) << 21) | (reg(args[1]) << 16) | branch_off(args[2])
    if op in ("beqz", "bnez", "bltz", "bgez", "blez", "bgtz"):
        if op == "beqz":
            return (0x04 << 26) | (reg(args[0]) << 21) | branch_off(args[1])
        if op == "bnez":
            return (0x05 << 26) | (reg(args[0]) << 21) | branch_off(args[1])
        rt = {"bltz": 0x00, "bgez": 0x01, "blez": 0x06, "bgtz": 0x07}[op]
        return (0x01 << 26) | (reg(args[0]) << 21) | (rt << 16) | branch_off(args[1])
    if op in ("addiu", "addi", "ori", "andi", "xori", "slti", "sltiu"):
        opcode = {"addiu": 0x09, "addi": 0x08, "ori": 0x0D, "andi": 0x0C,
                  "xori": 0x0A, "slti": 0x0A, "sltiu": 0x0B}[op]
        return (opcode << 26) | (reg(args[1]) << 21) | (reg(args[0]) << 16) | (imm(args[2]) & 0xFFFF)
    if op in ("lw", "sw", "lb", "lbu", "lh", "lhu", "sb", "sh"):
        opcode = {"lb": 0x20, "lh": 0x21, "lhu": 0x25, "lw": 0x23,
                  "lbu": 0x24, "sb": 0x28, "sh": 0x29, "sw": 0x2B}[op]
        rs, off = mem(args[1])
        return (opcode << 26) | (rs << 21) | (reg(args[0]) << 16) | (off & 0xFFFF)
    raise ValueError(f"unsupported instruction: {line}")


def assemble(text: str, origin: int) -> bytes:
    lines: list[str] = []
    labels: dict[str, int] = {}
    pc = origin
    for raw in text.splitlines():
        line = raw.split(";", 1)[0].strip()
        if not line or line.startswith("."):
            continue
        while True:
            m = re.match(r"^([A-Za-z_][\w]*):\s*(.*)$", line)
            if not m:
                break
            labels[m.group(1)] = pc
            line = m.group(2).strip()
            if not line:
                break
        if line:
            lines.append((pc, line))
            pc += 4
    out = bytearray()
    for addr, line in lines:
        out += struct.pack("<I", encode(line, addr, labels))
    return bytes(out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--origin", type=lambda s: int(s, 0), default=0x801BC000)
    args = ap.parse_args()
    data = assemble(open(args.src).read(), args.origin)
    open(args.dst, "wb").write(data)
    print(f"{args.src} -> {args.dst} ({len(data)} bytes)", file=sys.stderr)


if __name__ == "__main__":
    main()
