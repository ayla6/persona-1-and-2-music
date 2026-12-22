#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Write the metadata of every ripped FLAC and PSF (audio is never touched).

Usage:
  tag_files.py [GAME ...]              tag <game>/flac and <game>/psf (default: all)
  tag_files.py --credits OST_DIR       rebuild p1/credits.tsv's composers from the
                                       tags of the Persona 1 OST files (needs ffprobe)

Titles come from the file names ("<title> (<ids>).flac"), i.e. from names.tsv.
Composers come from <game>/credits.tsv (id, OST track, composer); files without a
credit get the artist "ATLUS Sound Team". Tags this tool does not own (ReplayGain,
...) are kept in the FLACs. PSF length and fade are kept from the file; the old
millisecond values this project used to write are converted to seconds.

Needs metaflac for the FLACs.
"""
from __future__ import annotations

import argparse
import csv
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PSF_BY = "persona-1-and-2-music"
TEAM = "ATLUS Sound Team"
# game -> (album, year or "")
GAMES = {
    "p1": ("Megami Ibunroku Persona", "1996"),
    "is": ("Persona 2: Innocent Sin", "1999"),
    "ep": ("Persona 2: Eternal Punishment", "2000"),
    "is-demo": ("Persona 2: Innocent Sin (Demo)", "1999"),
    "sumaru-tv": ("Persona 2: Sumaru TV Special Preview Disc", ""),
}


def psf_seconds(ms: float) -> str:
    """PSF time in seconds. One decimal only: Audacious reads the digits after
    the point as a count of tenths, so "79.873" would become 79 + 87.3 s."""
    return f"{ms / 1000:.1f}"


def psf_tag_block(tags: dict[str, str]) -> bytes:
    """[TAG] section: name=value lines, newline separated, UTF-8 (utf8=1)."""
    lines = {k: " ".join(v.split()) for k, v in tags.items() if v}
    if not all(v.isascii() for v in lines.values()):
        lines["utf8"] = "1"
    return b"[TAG]" + "".join(f"{k}={v}\n" for k, v in lines.items()).encode("utf-8")


def psf_split(d: bytes) -> tuple[bytes, dict[str, str]]:
    """(file without tags, tags). Accepts NUL separators (old P2 files)."""
    if d[:3] != b"PSF":
        raise ValueError("not a PSF")
    end = 16 + int.from_bytes(d[4:8], "little") + int.from_bytes(d[8:12], "little")
    tags: dict[str, str] = {}
    if d[end:end + 5] == b"[TAG]":
        for ln in re.split(rb"[\n\0]", d[end + 5:]):
            k, eq, v = ln.partition(b"=")
            if eq:
                tags[k.decode().strip()] = v.decode("utf-8").strip()
    return d[:end], tags


def split_stem(stem: str) -> tuple[str, list[str]]:
    """"Title (id id)" -> (title, ids); untitled files are just their ids."""
    m = re.fullmatch(r"(.+) \(([^()]+)\)", stem)
    if m and m[2] != "beta variant":
        return m[1], m[2].split()
    return stem, stem.replace(" (beta variant)", "").split()


def read_tsv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE))


def song_info(game: str, base: Path) -> dict[str, tuple[int, str]]:
    """id -> (track number, where it comes from on the disc)."""
    info: dict[str, tuple[int, str]] = {}
    for r in read_tsv(base / "songlist.tsv"):
        if game == "p1":
            if r["status"] == "ok":
                info[r["name"]] = (len(info) + 1, r["source"])
        else:
            info[f"{int(r['sid_hex'], 16):04x}_{r['container']}"] = (
                len(info) + 1, f"BGM {r['sid_hex']}, {r['hint']}" if r["hint"] else f"BGM {r['sid_hex']}")
    n = len(info)
    for r in read_tsv(base / "movies.tsv"):
        if r["name"] not in info and (r.get("audio_channels") or "0") != "0":
            n += 1
            info[r["name"]] = (n, f"movie {r['source']}")
    return info


def describe(ids: list[str], info: dict[str, tuple[int, str]]) -> tuple[str, str]:
    """(track number, comment)."""
    found = [info[i] for i in ids if i in info]
    if not found:
        return "", ", ".join(ids)
    return str(found[0][0]), "; ".join(f"{i} ({info[i][1]})" if i in info else i for i in ids)


def tag_psf(path: Path, new: dict[str, str]) -> bool:
    d = path.read_bytes()
    head, old = psf_split(d)
    tags = {k: v for k, v in old.items() if k.startswith("_")}
    tags.update(new)
    for k in ("length", "fade"):
        v = old.get(k, "")
        if v.isdigit():             # whole number: written by us in ms
            v = psf_seconds(int(v))
        tags[k] = v
    tags["psfby"] = PSF_BY
    out = head + psf_tag_block(tags)
    if out != d:
        path.write_bytes(out)
    return out != d


def tag_flac(path: Path, new: dict[str, str]) -> bool:
    cur = subprocess.run(["metaflac", "--no-utf8-convert", "--export-tags-to=-", str(path)],
                         capture_output=True, check=True).stdout.decode("utf-8").splitlines()
    want = [f"{k}={v}" for k, v in new.items() if v]
    owned = {k.upper() for k in new}
    have = [ln for ln in cur if ln.partition("=")[0].upper() in owned]
    if sorted(have) == sorted(want):
        return False
    subprocess.run(["metaflac", "--no-utf8-convert", *(f"--remove-tag={k}" for k in new),
                    *(f"--set-tag={w}" for w in want), str(path)], check=True)
    return True


def tag_game(game: str, base: Path | None = None) -> None:
    base = base or ROOT / game
    album, year = GAMES[game]
    info = song_info(game, base)
    credit = {r["id"]: r["composer"] for r in read_tsv(base / "credits.tsv")}
    changed = total = 0
    for p in sorted((base / "psf").glob("*.minipsf")):
        title, ids = split_stem(p.stem)
        _, comment = describe(ids, info)
        composer = next((credit[i] for i in ids if credit.get(i)), "")
        changed += tag_psf(p, {"title": title, "artist": composer or TEAM, "game": album, "year": year,
                               "genre": "Game", "copyright": f"{year} Atlus".strip(), "comment": comment})
        total += 1
    for p in sorted((base / "psf").glob("*.psflib")):
        changed += tag_psf(p, {"game": album, "year": year, "copyright": f"{year} Atlus".strip()})
        total += 1
    for p in sorted((base / "flac").glob("*.flac")):
        title, ids = split_stem(p.stem)
        track, comment = describe(ids, info)
        composer = next((credit[i] for i in ids if credit.get(i)), "")
        changed += tag_flac(p, {"TITLE": title, "ARTIST": composer or TEAM, "ALBUM": album,
                                "ALBUMARTIST": TEAM, "COMPOSER": composer, "DATE": year,
                                "TRACKNUMBER": track, "GENRE": "Game", "COMMENT": comment})
        total += 1
    print(f"{game}: {changed} of {total} files retagged")


def tag_output(path: Path) -> None:
    """Called by the rippers when they finish: tag the game folder that holds
    `path`. Scratch output outside the game folders is left alone."""
    path = path.resolve()
    for g in GAMES:
        if path.is_relative_to(ROOT / g):
            tag_game(g)


def rebuild_credits(ost: Path) -> None:
    """Fill the composer column of p1/credits.tsv, adding names.tsv's OST matches."""
    path = ROOT / "p1/credits.tsv"
    tracks = {r["id"]: r["ost_track"] for r in read_tsv(path)}
    for r in read_tsv(ROOT / "p1/names.tsv"):
        if r["confidence"] == "sure" and (m := re.search(r"(\d-\d\d) ", r["ost_track"])):
            tracks[r["id"]] = m[1]
    who: dict[str, str] = {}
    for f in ost.glob("*/*.opus"):
        s = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream_tags=COMPOSERSORT",
                            "-of", "default=nk=1:nw=1", str(f)], capture_output=True, text=True, check=True).stdout
        who[f.name[:4]] = ", ".join(" ".join(reversed(n.strip().split(", "))) for n in s.strip().split(";") if n)
    with open(path, "w", encoding="utf-8") as o:
        o.write("id\tost_track\tcomposer\n")
        for i, t in sorted(tracks.items()):
            o.write(f"{i}\t{t}\t{who.get(t, '')}\n")
    print(f"{path}: {len(tracks)} credits")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("games", nargs="*", help=", ".join(GAMES))
    ap.add_argument("--credits", metavar="OST_DIR")
    a = ap.parse_args()
    if a.credits:
        rebuild_credits(Path(a.credits))
        return
    if bad := [g for g in a.games if g not in GAMES]:
        sys.exit(f"unknown game: {', '.join(bad)}")
    for g in a.games or [g for g in GAMES if (ROOT / g).is_dir()]:
        tag_game(g)


if __name__ == "__main__":
    main()
