# SPDX-License-Identifier: GPL-3.0-or-later
"""Inventory a Persona 2 PS1 disc: FILEPOS files, chain entries (kind/method/
section/count/size), exe header, and signature hits inside sound bodies.

Usage: python3 tools/inventory.py <disc.bin> <out.tsv> [--dump-dir DIR]
"""
from __future__ import annotations

import argparse
import struct
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from disc import Image  # noqa: E402

SECTOR = 2048
HEAD = 8
MARKER = bytes((3, 0xFF, 0, 0, 8, 0, 0, 0))


def head_size(kind: int, method: int) -> int:
    if kind == 2:
        return 8
    return 4 if kind == 1 and method != 0 else 0


def is_entry(data: bytes, pos: int) -> bool:
    if pos + HEAD > len(data):
        return False
    if data[pos : pos + HEAD] == MARKER:
        return True
    kind, method = data[pos], data[pos + 1]
    if kind not in (1, 2, 3) or method not in (0, 1, 2):
        return False
    size = struct.unpack_from("<I", data, pos + 4)[0]
    return HEAD + head_size(kind, method) <= size and pos + size <= len(data)


def positions(data: bytes) -> list[int]:
    out: list[int] = []
    pos = 0
    zero = bytes(SECTOR)
    while pos < len(data):
        if is_entry(data, pos):
            out.append(pos)
            pos = (pos + struct.unpack_from("<I", data, pos + 4)[0] + 3) & ~3
            continue
        sector_end = (pos // SECTOR + 1) * SECTOR
        if data[pos:sector_end] != zero[: sector_end - pos]:
            break
        pos = sector_end
    return out


def exe_info(exe: bytes) -> str:
    if exe[:8] != b"PS-X EXE":
        return f"bad magic {exe[:8]!r}"
    pc, gp, taddr, tsize, daddr, dsize, baddr, bsize = struct.unpack_from("<8I", exe, 0x10)
    return (f"pc={pc:#010x} gp={gp:#010x} t_addr={taddr:#010x} t_size={tsize:#x} "
            f"d_addr={daddr:#010x} d_size={dsize:#x} b_addr={baddr:#010x} b_size={bsize:#x} "
            f"len={len(exe):#x}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("disc")
    ap.add_argument("out")
    ap.add_argument("--dump-dir", default="")
    args = ap.parse_args()
    im = Image(args.disc)
    iso = im.iso()
    exe_path = im.executable()
    exe = im.read_iso_file(iso[exe_path])
    print(f"exe {exe_path}: {exe_info(exe)}")
    files = im.files()
    print(f"FILEPOS files: {len(files)} (raw/streamed: {sum(f.raw for f in files)})")
    dump = Path(args.dump_dir) if args.dump_dir else None
    if dump:
        dump.mkdir(parents=True, exist_ok=True)
        (dump / exe_path.replace("/", "_")).write_bytes(exe)
    rows: list[str] = ["file\tlba\tsize\traw\tchain_entries\tkinds\tsections\tentry_sizes_head"]
    sig_counter: Counter[str] = Counter()
    for f in files:
        if f.raw:
            rows.append(f"F{f.index:04d}\t{f.lba}\t{f.size}\t1\tSTREAMED\t\t\t")
            continue
        data = im.file_data(f)
        if dump and (f.index in (0, 1, 2, 3, 4) or len(data) > 200_000):
            pass
        pos = positions(data)
        kinds: Counter[int] = Counter()
        sections: Counter[int] = Counter()
        sizes: list[str] = []
        for p in pos:
            kind, method, section, count = data[p], data[p + 1], data[p + 2], data[p + 3]
            kinds[kind] += 1
            sections[section] += 1
            size = struct.unpack_from("<I", data, p + 4)[0]
            sizes.append(f"{kind}.{method}.{section}.{count}:{size}")
        rows.append(
            f"F{f.index:04d}\t{f.lba}\t{f.size}\t0\t{len(pos)}\t"
            f"{dict(sorted(kinds.items()))}\t{dict(sorted(sections.items()))}\t{','.join(sizes[:12])}"
        )
    Path(args.out).write_text("\n".join(rows) + "\n", encoding="utf-8")
    print(f"wrote {args.out} ({len(rows) - 1} files)")


if __name__ == "__main__":
    main()
