#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""One command to run the extractions that can be rebuilt from the discs alone.

  python3 tools/rip_all.py --discs /path/to/folder/with/your/dumps

Finds your disc images itself (tools/find_discs.py: recognises each game by
its boot executable, so file names and folders do not matter) and writes into
the repository root:

  p1/flac, p1/psf, p1/songlist.tsv   Persona 1 soundtrack (FLAC + PSF set)
  <game>/flac (+ movies.tsv)         movie soundtracks, every game found
  is/xa, ep/xa (+ flac)              Innocent Sin / Eternal Punishment XA music

Options:
  --discs DIR        folder to search for .bin dumps (repeatable)
  --disc GAME=PATH   use this image for GAME (p1, is, ep, is-demo, sumaru-tv)
  --games LIST       comma separated subset (default: every game found)
  --stages LIST      subset of: build,p1,xa,movies (default: all)
  --p1-ost DIR       Persona 1 OST folder; titles the tracks (p1/names.tsv)
  --jobs N           parallel workers (default 4)

The Persona 2 BGM sets (is/, ep/, is-demo/, sumaru-tv/ flac, psf, samples)
need per-game analysis files and are not regenerated here; see README.md for
those tools. Needs: gcc (+zlib), ffmpeg, metaflac, python3 with numpy.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import find_discs  # noqa: E402

ALL_STAGES = ["build", "p1", "xa", "movies"]


def run(cmd: list[str]) -> None:
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, cwd=ROOT)


def check_tools() -> None:
    missing = [t for t in ("ffmpeg", "metaflac") if not shutil.which(t)]
    try:
        import numpy  # noqa: F401
    except ImportError:
        missing.append("python3-numpy")
    if missing:
        sys.exit(f"missing requirements: {', '.join(missing)}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--discs", action="append", default=[])
    ap.add_argument("--disc", action="append", default=[], metavar="GAME=PATH")
    ap.add_argument("--games", default="")
    ap.add_argument("--stages", default=",".join(ALL_STAGES))
    ap.add_argument("--p1-ost", default="")
    ap.add_argument("--jobs", type=int, default=4)
    a = ap.parse_args()
    stages = set(a.stages.split(","))
    wanted = [g for g in a.games.split(",") if g] or list(find_discs.BOOT.values())
    explicit = dict(d.split("=", 1) for d in a.disc)
    check_tools()
    (ROOT / "work_extract").mkdir(exist_ok=True)

    discs: dict[str, Path] = {}
    for game in wanted:
        try:
            discs[game] = find_discs.resolve(game, explicit.get(game), a.discs)
        except SystemExit as e:
            print(f"skip {game}: {e}")
    print("\ndiscs:")
    for game, p in discs.items():
        print(f"  {game:10} {p}")
    print()

    if "build" in stages and (not (HERE / "psxdrv").exists() or (HERE / "psxdrv.c").stat().st_mtime >
                              (HERE / "psxdrv").stat().st_mtime):
        run(["gcc", "-O2", "-o", "tools/psxdrv", "tools/psxdrv.c", "-lz", "-lm"])

    py = sys.executable
    if "p1" in stages and "p1" in discs:
        base = [py, "tools/p1_rip.py", "render", "p1", "--disc", str(discs["p1"]), "--jobs", str(a.jobs)]
        run(base)
        if a.p1_ost:
            run([py, "tools/identify_p1.py", a.p1_ost, "p1/flac", "work_extract/p1_ost_match.tsv", "p1/names.tsv"])
            run(base)       # second pass only renames files and rewrites PSF titles
        run([py, "tools/verify_p1_psf.py", "p1", "--jobs", str(a.jobs)])
    if "xa" in stages:
        for game in ("is", "ep"):
            if game in discs:
                run([py, "tools/extract_xa.py", game, str(discs[game]), f"{game}/xa", f"{game}/flac"])
    if "movies" in stages:
        for game, p in discs.items():
            run([py, "tools/extract_movies.py", str(p), f"{game}/flac", "--jobs", str(a.jobs)])


if __name__ == "__main__":
    main()
