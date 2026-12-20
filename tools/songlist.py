# SPDX-License-Identifier: GPL-3.0-or-later
"""Build songlist.tsv per game: sid, hint (area/event/battle), container,
duration, and delivered file paths. Hints come from the disc data itself
(map-file dungeon containers, event-file BGM copies) and, for IS, the
translation repo's PSP place names (read-only).

Usage: songlist.py <disc.bin> <bgm.tsv> <out.tsv> [--areas areas.tsv]
       [--game-dir is|ep]
"""
from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from disc import Image  # noqa: E402
from inventory import positions  # noqa: E402
from parse_container import parse  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("disc")
    ap.add_argument("bgm_tsv")
    ap.add_argument("out")
    ap.add_argument("--areas", default="")
    ap.add_argument("--game-dir", default="")
    args = ap.parse_args()

    areas: dict[str, str] = {}
    if args.areas:
        for ln in Path(args.areas).read_text(encoding="utf-8").splitlines()[1:]:
            parts = ln.split("\t")
            if len(parts) >= 2:
                areas[parts[0]] = parts[1]

    im = Image(args.disc)
    by_index = {f.index: f for f in im.files()}
    # all copies per sid: (file, entry, container name, group byte)
    copies: dict[int, list[tuple[int, int, str, int]]] = {}
    for f in im.files():
        if f.raw:
            continue
        data = im.file_data(f)
        for n, p in enumerate(positions(data)):
            if data[p] != 3:
                continue
            size = struct.unpack_from("<I", data, p + 4)[0]
            body = data[p + 8 : p + size]
            if len(body) < 20:
                continue
            try:
                c = parse(body)
            except Exception:
                continue
            for e in c.entries:
                if e.field_a == 0 and e.sid != 0x3F00:
                    copies.setdefault(e.sid, []).append((f.index, n, c.name, c.group))

    rows = [ln.split("\t") for ln in Path(args.bgm_tsv).read_text(encoding="utf-8").splitlines()[1:] if ln]
    out = ["sid_hex\tcontainer\thint\tduration_s\tnotes\tpsf\tflac\tsamples_bank\tcopies"]
    for r in rows:
        sid_hex, sid_s, file_s, entry_s, name = r[0], r[1], r[2], r[3], r[4]
        sid = int(sid_s)
        dur = r[7]
        notes = r[8]
        fidx = int(file_s[1:])
        hint = ""
        cp = copies.get(sid, [])
        # battle containers
        if name.startswith("bgm"):
            hint = f"Battle BGM ({name})"
        # dungeon area via map-file copy (IS F0097-F0136 named dXX_snd/dXX_snd2)
        for (fi, en, nm, grp) in cp:
            if nm.startswith("d") and "_snd" in nm and areas:
                area = areas.get(f"F{fi:04d}")
                if area:
                    hint = f"{area} dungeon ({nm})"
                    break
        if not hint:
            for (fi, en, nm, grp) in cp:
                if nm.startswith("d") and "_snd" in nm:
                    hint = f"Dungeon {nm} ({file_s} entry {entry_s})"
                    break
        # first event-file copy (EP eXXXXbgm / mXXXXbgm)
        if not hint:
            ev = [fi for (fi, en, nm, grp) in cp if nm.endswith("bgm") and not nm.startswith("bgm")]
            if ev:
                hint = f"First in event file F{min(ev):04d}"
        if not hint:
            if sid >= 0x3000 and sid < 0x4000:
                hint = "Main bank (field/event BGM)"
            elif sid >= 0x4000:
                hint = "Main bank (special)"
            else:
                hint = "Dungeon/main bank"
        gd = args.game_dir
        psf = f"{gd}/psf/{sid:04x}_{name}.minipsf" if gd else ""
        flac = f"{gd}/flac/{sid:04x}_{name}.flac" if gd else ""
        bank = ""
        for (fi, en, nm, grp) in cp:
            if (fi, en) == (fidx, int(entry_s)):
                bank = f"{gd}/samples/F{fi:04d}_{nm}_bank0" if gd else ""
                break
        copies_str = ";".join(f"F{fi:04d}#{en}:{nm}" for fi, en, nm, grp in cp[:6])
        out.append(f"{sid_hex}\t{name}\t{hint}\t{dur}\t{notes}\t{psf}\t{flac}\t{bank}\t{copies_str}")
    Path(args.out).write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"wrote {args.out} ({len(out) - 1} songs)")


if __name__ == "__main__":
    main()
