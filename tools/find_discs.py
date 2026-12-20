# SPDX-License-Identifier: GPL-3.0-or-later
"""Find the disc images the rip tools need, without hard-coded paths.

A disc is recognised by the executable named in its SYSTEM.CNF, not by
its file name, so any dump layout works (any folder depth, any naming):

  SLPS_005.00  p1         Megami Ibunroku Persona (Japan)
  SLPS_021.00  is         Persona 2 Tsumi - Innocent Sin (Japan)
  SLPS_027.85  ep         Persona 2 Batsu - Eternal Punishment (Japan)
  SLPS_019.23  is-demo    Innocent Sin demo disc
  SLPS_028.26  sumaru-tv  Sumaru TV Special Preview Disc

Where it looks, in priority order (first hit per game wins):
  1. an explicit path (command line option of the tool)
  2. the environment variable PERSONA_DISC_<GAME> (e.g. PERSONA_DISC_P1)
  3. <repo>/discs.json  {"p1": "/path/to/disc.bin", ...}
  4. a scan of: --discs directories, $PERSONA_DISCS (os.pathsep separated),
     <repo>/data/discs, <repo>/discs

Only raw 2352-byte `.bin` dumps are used (the tools read XA sectors);
`.iso`/PSP images and `.ecm` files are skipped (decode ECM first with
tools/ecm_decode.py). When several dumps of one game are found the first
in sorted path order wins; pass an explicit path to pick another.

P1: both the original SLPS-00500 pressing and the Rev 1 build are
supported (exe hash checked; p1_rip.py picks the matching driver config
and gp per build — Rev 1 renders bit-identical audio to the original).

CLI: find_discs.py [--discs DIR ...]   prints every disc found.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from disc import Image  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BOOT = {
    "SLPS_005.00": "p1",
    "SLPS_021.00": "is",
    "SLPS_027.85": "ep",
    "SLPS_019.23": "is-demo",
    "SLPS_028.26": "sumaru-tv",
}
GAME_NAMES = {
    "p1": "Megami Ibunroku Persona",
    "is": "Persona 2 Innocent Sin",
    "ep": "Persona 2 Eternal Punishment",
    "is-demo": "Persona 2 Innocent Sin demo",
    "sumaru-tv": "Sumaru TV Special Preview Disc",
}
MIN_SIZE = 100 * 1024 * 1024
# Builds the driver addresses were verified on (sha1 prefixes of the boot exe).
# Other dumps boot the same exe name but are different builds; they are
# reported but not used. P1: cafb3ce55e = original pressing, fd0af59ae98d = Rev 1.
KNOWN_EXE = {"p1": ("cafb3ce55e", "fd0af59ae98d")}


def identify(path: Path) -> str | None:
    """Game key of a raw 2352-byte BIN image, or None."""
    try:
        if path.stat().st_size < MIN_SIZE:
            return None
        im = Image(str(path))
        game = BOOT.get(im.executable())
        if game in KNOWN_EXE:
            exe = hashlib.sha1(im.read_iso_file(im.iso()[im.executable()])).hexdigest()
            if not exe.startswith(KNOWN_EXE[game]):
                print(f"note: {path.name}: unsupported {GAME_NAMES[game]} build "
                      f"({exe[:10]}); supported builds: {', '.join(KNOWN_EXE[game])}", file=sys.stderr)
                return None
        return game
    except Exception:
        return None


def search_dirs(extra: list[str] | None = None) -> list[Path]:
    dirs = [Path(d) for d in (extra or [])]
    dirs += [Path(d) for d in os.environ.get("PERSONA_DISCS", "").split(os.pathsep) if d]
    dirs += [ROOT / "data" / "discs", ROOT / "discs"]
    return [d for d in dirs if d.is_dir()]


def scan(dirs: list[Path]) -> dict[str, list[Path]]:
    found: dict[str, list[Path]] = {}
    seen: set[Path] = set()
    for d in dirs:
        for p in sorted(d.rglob("*")):
            if p.suffix.lower() != ".bin" or not p.is_file():
                continue
            real = p.resolve()
            if real in seen:
                continue
            seen.add(real)
            game = identify(p)
            if game:
                found.setdefault(game, []).append(p)
    return found


def resolve(game: str, explicit: str | None = None, dirs: list[str] | None = None) -> Path:
    """Disc image for `game`, or exit with a message saying how to supply it."""
    if explicit and explicit != "auto":
        p = Path(explicit)
        if not p.is_file():
            sys.exit(f"{game}: disc image not found: {p}")
        return p
    env = os.environ.get(f"PERSONA_DISC_{game.upper().replace('-', '_')}")
    if env:
        return Path(env)
    cfg = ROOT / "discs.json"
    if cfg.is_file():
        p = json.loads(cfg.read_text()).get(game)
        if p:
            return Path(p)
    hits = scan(search_dirs(dirs)).get(game)
    if hits:
        return hits[0]
    sys.exit(f"{game} ({GAME_NAMES.get(game, game)}): no disc image found. Pass its path, set "
             f"PERSONA_DISC_{game.upper().replace('-', '_')}, add it to {cfg}, or use --discs DIR "
             f"(a folder to search for .bin dumps).")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--discs", action="append", default=[])
    a = ap.parse_args()
    found = scan(search_dirs(a.discs))
    for game in BOOT.values():
        for i, p in enumerate(found.get(game, [])):
            print(f"{game:10} {'*' if i == 0 else ' '} {p}")
        if game not in found:
            print(f"{game:10}   (not found)")


if __name__ == "__main__":
    main()
