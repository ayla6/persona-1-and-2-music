# SPDX-License-Identifier: GPL-3.0-or-later
"""Static search for the sound driver: SPU register bases, DMA4, SEQp/VABp
tag constants, and string hints, in the exe and in code files.

Usage: python3 tools/find_driver.py <disc.bin> [--exe-out PATH]
RAM addr for the exe = file offset + 0x8000f800 (0x800 header included)."""
from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from disc import Image  # noqa: E402
from inventory import positions  # noqa: E402

BASE = 0x8000F800  # exe file offset -> RAM (header included in offset)


def is_code(data: bytes) -> bool:
    if data[:8] == b"PS-X EXE":
        return True
    # >=16 jr $ra (0x03e00008) per 4 KiB window, at least one window
    n = 0
    for off in range(0, len(data) - 3, 4):
        if data[off : off + 4] == b"\x08\x00\xe0\x03":
            n += 1
    return n >= 16 and n >= len(data) / 4096


def find_all(data: bytes, pat: bytes) -> list[int]:
    out: list[int] = []
    i = data.find(pat)
    while i >= 0:
        out.append(i)
        i = data.find(pat, i + 1)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("disc")
    ap.add_argument("--limit-files", type=int, default=0)
    args = ap.parse_args()
    im = Image(args.disc)
    iso = im.iso()
    exe_path = im.executable()
    exe = im.read_iso_file(iso[exe_path])
    print(f"exe {exe_path} len={len(exe):#x}")

    targets: dict[str, bytes] = {
        "u32 0x1f801c00 (SPU base)": struct.pack("<I", 0x1F801C00),
        "u32 0x1f801000 (DMA base)": struct.pack("<I", 0x1F801000),
        "SEQp tag": b"\x70\x51\x45\x53",
        "VABp tag": b"\x70\x42\x41\x56",
        "lui 0x1f80 (any reg)": b"",  # handled specially below
    }
    # lui rt,0x1f80 : (0x0f<<26)|(rt<<16)|0x1f80
    lui_words = {((0x0F << 26) | (rt << 16) | 0x1F80): rt for rt in range(32)}

    def scan(label: str, data: bytes, ram0: int) -> None:
        hits: list[str] = []
        for name, pat in targets.items():
            if not pat:
                continue
            for off in find_all(data, pat):
                hits.append(f"{name} @file {off:#x} (RAM {ram0+off:#x})")
        # lui scan on word boundaries
        lui_hits = []
        for off in range(0, len(data) - 3, 4):
            (w,) = struct.unpack_from("<I", data, off)
            if w in lui_words:
                lui_hits.append(off)
        if lui_hits:
            hits.append(f"lui 0x1f80 x{len(lui_hits)} at {[hex(ram0+h) for h in lui_hits[:20]]}")
        strs = []
        for s in (b"SEQ", b"VAB", b".smd", b".seq", b".vab", b"sound", b"Sound", b"SOUND", b"BGM"):
            for off in find_all(data, s):
                ctx = data[max(0, off - 8) : off + 24]
                strs.append(f"{s!r}@{off:#x} {ctx!r}")
        if hits or strs:
            print(f"\n== {label} (RAM base {ram0:#x}, len {len(data):#x})")
            for h in hits:
                print(" ", h)
            for s in strs[:15]:
                print("  str", s)

    scan(exe_path, exe, BASE)
    files = [f for f in im.files() if not f.raw]
    if args.limit_files:
        files = files[: args.limit_files]
    code_count = 0
    for f in files:
        data = im.file_data(f)
        if not is_code(data):
            continue
        code_count += 1
        # only report files with SPU lui or tag constants (noise filter)
        has = any(
            struct.unpack_from("<I", data, off)[0] in lui_words
            for off in range(0, len(data) - 3, 4)
        ) or b"\x70\x51\x45\x53" in data or b"\x70\x42\x41\x56" in data
        if has:
            scan(f"F{f.index:04d}", data, 0)
    print(f"\ncode files scanned: {code_count}")


if __name__ == "__main__":
    main()
