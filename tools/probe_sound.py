# SPDX-License-Identifier: GPL-3.0-or-later
"""Probe kind-3 (sound) chain entries: sizes, first bytes, signatures."""
from __future__ import annotations

import argparse
import struct
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from disc import Image  # noqa: E402
from inventory import positions  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("disc")
    ap.add_argument("files", nargs="+", help="e.g. F0058 F0181 or ALL")
    ap.add_argument("--inject", action="store_true", help="also count first-4-bytes across all kind3")
    args = ap.parse_args()
    im = Image(args.disc)
    by_index = {f.index: f for f in im.files()}
    wanted: list[int]
    if args.files == ["ALL"]:
        wanted = sorted(by_index)
    else:
        wanted = [int(x[1:]) for x in args.files]
    first4: Counter[bytes] = Counter()
    for idx in wanted:
        f = by_index[idx]
        if f.raw:
            print(f"F{idx:04d} STREAMED size={f.size}")
            continue
        data = im.file_data(f)
        pos = positions(data)
        print(f"F{idx:04d} size={f.size} entries={len(pos)}")
        for n, p in enumerate(pos):
            kind, method, section, count = data[p], data[p + 1], data[p + 2], data[p + 3]
            size = struct.unpack_from("<I", data, p + 4)[0]
            body = data[p + 8 : p + size]
            if kind == 3:
                first4[body[:4]] += 1
            if idx in wanted and (len(wanted) <= 8 or kind == 3) and n < 40:
                print(f"  #{n} @{p:#x} kind={kind} m={method} sec={section} cnt={count} size={size} "
                      f"head={body[:32].hex()} ascii={body[:16]!r}")
    if args.inject or len(wanted) > 8:
        print(f"\nkind3 first4 histogram ({sum(first4.values())} entries):")
        for k, c in first4.most_common(30):
            print(f"  {k!r} {k.hex()} x{c}")


if __name__ == "__main__":
    main()
