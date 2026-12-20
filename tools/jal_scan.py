# SPDX-License-Identifier: GPL-3.0-or-later
"""Scan disc files for jal targets in a RAM range (targets are absolute)."""
from __future__ import annotations

import argparse
import struct
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from disc import Image  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("disc")
    ap.add_argument("lo")
    ap.add_argument("hi")
    args = ap.parse_args()
    lo = int(args.lo, 16)
    hi = int(args.hi, 16)
    im = Image(args.disc)
    hits: Counter[int] = Counter()
    per_file: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for f in im.files():
        if f.raw:
            continue
        data = im.file_data(f)
        for off in range(0, len(data) - 3, 4):
            (w,) = struct.unpack_from("<I", data, off)
            if (w >> 26) == 3:
                tgt = 0x80000000 | ((w & 0x3FFFFFF) << 2)
                if lo <= tgt < hi:
                    hits[tgt] += 1
                    per_file[f"F{f.index:04d}"].append((off, tgt))
    for tgt, c in hits.most_common():
        files = sorted({fn for fn, lst in per_file.items() if any(t == tgt for _, t in lst)})
        print(f"{tgt:#010x} x{c} in {files[:12]}{'...' if len(files)>12 else ''}")


if __name__ == "__main__":
    main()
