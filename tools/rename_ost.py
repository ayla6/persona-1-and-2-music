# SPDX-License-Identifier: GPL-3.0-or-later
"""Rename song FLAC/minipsf files to "<OST name> (<sid>_<name>).<ext>".

OST names come from is/songlist.tsv's ost column, propagated to the
other discs by SEQ hash (same sequence bytes = same song), then by
same-sid fallback (e.g. the IS Demo's earlier arrangements). Songs
without an OST name keep their sid_name. Also writes <game>/names.tsv
(sid_hex <TAB> OST display name) for build_psf.py --names-tsv and
updates songlist.tsv psf/flac paths. (FLAC deduplication across discs
is tools/dedup_flac.py's job; it runs after this.)

Usage: rename_ost.py [--dry-run] [repo_root]
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from tag_files import tag_output  # noqa: E402

GAMES = {
    "is": "is_bgm.tsv",
    "ep": "ep_bgm.tsv",
    "is-demo": "isdemo_bgm.tsv",
    "sumaru-tv": "sumaru_bgm.tsv",
}


def sanitize(name: str) -> str:
    return " ".join(name.replace("/", "-").split()).strip()


def clean_ost(ost: str) -> str:
    """Drop OST catalog prefixes ('Disc 01/1-03 ...', also after ';' in
    multi-track names) — these are game rips named after OST tracks,
    not the OST itself."""
    import re
    s = re.sub(r"Disc\s*\d+\s*[/-]\s*\d+-\d+\s*", "", ost.strip())
    return " ".join(s.split()).strip(" ;")


def read_tsv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with open(path, encoding="utf-8") as f:
        r = csv.DictReader(f, delimiter="\t")
        return list(r.fieldnames or []), list(r)


def seq_shas(bgm: Path) -> dict[int, str]:
    """sid -> seq sha1_12 from a bgm tsv."""
    out = {}
    for ln in bgm.read_text(encoding="utf-8").splitlines()[1:]:
        p = ln.split("\t")
        if len(p) > 11:
            out[int(p[1])] = p[11]
    return out


def main() -> None:
    dry = "--dry-run" in sys.argv
    root = Path(sys.argv[-1]) if len(sys.argv) > 1 and not sys.argv[-1].startswith("-") else Path(".")
    work = root / "work_extract"

    _, is_rows = read_tsv(root / "is/songlist.tsv")
    is_ost = {int(r["sid_hex"], 16): r["ost"].strip() for r in is_rows if r.get("ost", "").strip()}
    is_by_sid = {int(r["sid_hex"], 16): r for r in is_rows}
    is_seq = seq_shas(work / GAMES["is"])
    is_sha_to_sid = {sha: sid for sid, sha in is_seq.items()}

    for game, bgm_name in GAMES.items():
        gdir = root / game
        fields, rows = read_tsv(gdir / "songlist.tsv")
        seq = seq_shas(work / bgm_name)
        names: dict[int, str] = {}
        plan: list[tuple[Path, Path, dict]] = []
        for r in rows:
            sid = int(r["sid_hex"], 16)
            sidname = f'{sid:04x}_{r["container"]}'
            ost = ""
            sha = seq.get(sid, "")
            if sha in is_sha_to_sid:
                ost = is_ost.get(is_sha_to_sid[sha], "")
            if not ost and r.get("ost", "").strip():
                ost = r["ost"].strip()
            if not ost and sid in is_ost:
                ost = is_ost[sid]
            ost = clean_ost(ost)
            if ost:
                names[sid] = ost
            disp = sanitize(ost) if ost else None
            for col, ext in (("flac", ".flac"), ("psf", ".minipsf")):
                old = root / r[col]
                if col == "flac" and old.suffix == ".txt":
                    ext = ".txt"  # dedup pointer (tools/dedup_flac.py)
                beta = (game == "is-demo" and col == "flac" and ext == ".flac"
                        and sha and sha not in is_sha_to_sid)
                if beta:
                    new_name = (f"{disp} (beta variant) ({sidname}){ext}" if disp
                                else f"{sidname} (beta variant){ext}")
                else:
                    new_name = f"{disp} ({sidname}){ext}" if disp else f"{sidname}{ext}"
                new = old.with_name(new_name)
                if old != new:
                    plan.append((old, new, r))
                    r[col] = str(new.relative_to(root)) if new.is_relative_to(root) else str(new)
        # collisions?
        dests = [str(n) for _, n, _ in plan]
        assert len(dests) == len(set(dests)), f"{game}: name collisions"
        print(f"{game}: {len(plan)} renames, {len(names)} OST names")
        for old, new, _r in plan[:5]:
            print(f"  {old.name} -> {new.name}")
        if not dry:
            for old, new, _r in plan:
                if old.exists():
                    old.rename(new)
            with open(gdir / "songlist.tsv", "w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fields, delimiter="\t", lineterminator="\n")
                w.writeheader()
                w.writerows(rows)
            (gdir / "names.tsv").write_text(
                "".join(f"0x{sid:04x}\t{ost}\n" for sid, ost in sorted(names.items())),
                encoding="utf-8")
            tag_output(gdir)



if __name__ == "__main__":
    main()
