# SPDX-License-Identifier: GPL-3.0-or-later
"""Generate a per-disc PSF stub from tools/stub_is.asm by address substitution.

Usage: gen_stub.py <out.asm> <init> <stopTick> <vabOpen> <trans> <transC>
       <play> <frameCb> <tick> <gp> <slotState> <slotTbl>
All addresses hex (0x...). gp is the game's crt0 gp value; slotState and
slotTbl are the container slot-state bytes and slot table addresses.
Assemble the result with tools/asm_stub.py.
"""
from __future__ import annotations

import sys
from pathlib import Path


def hi_imm(addr: int) -> tuple[int, int]:
    hi = (addr >> 16) & 0xFFFF
    imm = addr - (hi << 16)
    if imm >= 0x8000:
        hi += 1
        imm -= 0x10000
    return hi, imm


def fmt_imm(imm: int) -> str:
    return f"{imm}" if imm < 0 else hex(imm)


def main() -> None:
    out_asm = sys.argv[1]
    names = ["init", "stopTick", "vabOpen", "trans", "transC", "play", "frameCb", "tick"]
    addrs = {n: int(v, 16) for n, v in zip(names, sys.argv[2:10])}
    gp = int(sys.argv[10], 16)
    slot_state = int(sys.argv[11], 16)
    slot_tbl = int(sys.argv[12], 16)

    # IS addresses in stub_is.asm -> placeholder game addresses
    replacements = [
        ("0x80024ef0", "init"),
        ("0x80034c34", "stopTick"),
        ("0x8003b894", "vabOpen"),
        ("0x8003c064", "trans"),
        ("0x8003c3d4", "transC"),
        ("0x800255a8", "play"),
        ("0x80025004", "frameCb"),
        ("0x80034ca0", "tick"),
    ]
    text = Path(__file__).parent.joinpath("stub_is.asm").read_text()
    for is_addr, name in replacements:
        text = text.replace(is_addr, f"0x{addrs[name]:08x}")

    # gp setup lines in stub_is.asm: lui gp, 0x8008 / addiu gp, gp, -0x7f40
    hi, imm = hi_imm(gp)
    text = text.replace("lui   gp, 0x8008", f"lui   gp, 0x{hi:04x}")
    text = text.replace("addiu gp, gp, -0x7f40", f"addiu gp, gp, {fmt_imm(imm)}")

    # slot_state lui/addiu pair (occurs twice in stub_is.asm)
    hi, imm = hi_imm(slot_state)
    text = text.replace(
        "lui   t0, 0x8008\n    addiu t0, t0, 0x970       ; slot_state 0x80080970",
        f"lui   t0, 0x{hi:04x}\n    addiu t0, t0, {fmt_imm(imm)}")
    text = text.replace(
        "lui   t0, 0x8008\n    addiu t0, t0, 0x970\n",
        f"lui   t0, 0x{hi:04x}\n    addiu t0, t0, {fmt_imm(imm)}\n")

    # slot_tbl lui/addiu pair
    hi, imm = hi_imm(slot_tbl)
    text = text.replace(
        "lui   t0, 0x8007\n    addiu t0, t0, -0x2928     ; slot_tbl 0x8006d6d8",
        f"lui   t0, 0x{hi:04x}\n    addiu t0, t0, {fmt_imm(imm)}")

    text = text.replace('.create "stub_is.bin"', '.create "stub_gen.bin"')
    Path(out_asm).write_text(text)
    print(f"wrote {out_asm} gp={gp:#x} slot_state={slot_state:#x} slot_tbl={slot_tbl:#x}")


if __name__ == "__main__":
    main()
