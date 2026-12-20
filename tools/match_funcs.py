# SPDX-License-Identifier: GPL-3.0-or-later
"""Find IS functions in the EP exe by masked instruction-sequence matching.

Masking clears immediates that legitimately differ between builds:
imm16 (lui/addiu/ori/andi/xori/slti...), jump targets, branch offsets.
Usage: match_funcs.py <is-exe> <ep-exe> <is-ram-base> <ep-ram-base>
       <addr1,addr2,...> (IS RAM addresses of function starts)
Prints candidate EP addresses with match lengths.
"""
from __future__ import annotations

import struct
import sys


def words(data: bytes) -> tuple[int, ...]:
    n = len(data) // 4
    return struct.unpack(f"<{n}I", data[: n * 4])


def mask(w: int) -> int:
    op = w >> 26
    if op in (0x0F,):  # lui: keep rt, clear imm
        return w & 0xFFFF0000
    if op in (0x08, 0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x0E):  # addi/addiu/slti/sltiu/andi/ori/xori
        return w & 0xFFFF0000
    if op in (0x02, 0x03):  # j/jal
        return w & 0xFC000000
    if op in (0x04, 0x05, 0x06, 0x07, 0x14, 0x15):  # branches
        return w & 0xFFFF0000
    if op in (0x20, 0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x28, 0x29, 0x2A, 0x2B, 0x2E, 0x2F, 0x30, 0x31, 0x36, 0x37, 0x38, 0x39, 0x3A, 0x3E, 0x3F):
        # loads/stores: keep everything except imm16 offset? offsets often differ (globals shift) -> mask imm
        return w & 0xFFFF0000
    return w


def find_func_end(ws: tuple[int, ...], start_idx: int, max_insns: int = 400) -> int:
    """End index (exclusive) at first jr $ra + delay slot after start."""
    for i in range(start_idx, min(len(ws), start_idx + max_insns)):
        if ws[i] == 0x03E00008:  # jr $ra
            return i + 2
    return start_idx + max_insns


def main() -> None:
    is_path, ep_path = sys.argv[1], sys.argv[2]
    is_base = int(sys.argv[3], 16)
    ep_base = int(sys.argv[4], 16)
    targets = [int(x, 16) for x in sys.argv[5].split(",")]
    is_w = words(open(is_path, "rb").read())
    ep_w = words(open(ep_path, "rb").read())
    ep_masked = [mask(w) for w in ep_w]
    # index EP by first masked word
    from collections import defaultdict
    index: dict[int, list[int]] = defaultdict(list)
    for i, mw in enumerate(ep_masked):
        index[mw].append(i)
    for t in targets:
        si = (t - is_base) // 4
        ei = find_func_end(is_w, si)
        pat = [mask(w) for w in is_w[si:ei]]
        best: list[tuple[int, int]] = []
        for cand in index.get(pat[0], []):
            # extend match
            k = 0
            while k < len(pat) and cand + k < len(ep_masked) and ep_masked[cand + k] == pat[k]:
                k += 1
            if k >= min(len(pat), 12):
                best.append((k, cand))
        best.sort(reverse=True)
        print(f"IS {t:#x} len={len(pat)} words:")
        for k, cand in best[:4]:
            print(f"  EP candidate {ep_base + cand*4:#x} matched {k}/{len(pat)}")


if __name__ == "__main__":
    main()
