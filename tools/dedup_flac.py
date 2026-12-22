# SPDX-License-Identifier: GPL-3.0-or-later
"""Deduplicate song FLACs across discs by (SEQ bytes + bank bytes) identity.

Priority order IS > EP > IS Demo > Sumaru TV. The highest-priority disc
keeps the song (alias sids within it merged into one multi-name file
"<OST name> (<sid>_<name> <sid>_<name> ...).flac"). Other discs' copies
are deleted and replaced by same-stem .txt pointers to the canonical
file, so each distinct song exists as audio exactly once and the tree
transfers at that size (reflink copies would inflate again when
archived/sent).
Demo-disc songs whose sequence exists only on the demo are marked
"(beta variant)" in their filenames. songlist.tsv flac paths updated
accordingly. PSF sets and sample banks untouched. Everything removed
can be regenerated with tools/render_drv.py. Idempotent; also repairs
previous pointer-.txt / plain-reflink dedup states.

Usage: dedup_flac.py [--dry-run] [repo_root]
"""
from __future__ import annotations

import csv
import hashlib
import struct
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from parse_container import parse  # noqa: E402
from tag_files import tag_output  # noqa: E402

PRIORITY = ["is", "ep", "is-demo", "sumaru-tv"]


def song_keys(minipsf: Path, sid: int) -> tuple[str, str]:
    """(combined seq+bank key, seq-only sha1[:12]) for a song entry."""
    d = minipsf.read_bytes()
    clen = struct.unpack_from("<I", d, 8)[0]
    exe = zlib.decompress(d[16:16 + clen])
    body = exe[0x800:]
    cont_base = struct.unpack_from("<I", body, 0)[0]
    cont = body[cont_base - 0x801BC200:]
    c = parse(cont)
    ent = next(e for e in c.entries if e.sid == sid and e.field_a == 0)
    so = c.seq_offsets[ent.seq_index]
    seq = cont[so:so + c.seq_sizes[ent.seq_index]]
    vab = c.vabs[ent.bank]
    bank = cont[vab.offset:vab.sample_offset + 4 + vab.sample_size]
    seq_h = hashlib.sha1(seq).hexdigest()[:12]
    return seq_h + hashlib.sha1(bank).hexdigest()[:12], seq_h


def sanitize(name: str) -> str:
    return " ".join(name.replace("/", "-").split()).strip()


def rel(root: Path, p: Path) -> str:
    return str(p.relative_to(root)) if p.is_relative_to(root) else str(p)


def display_name(disp: str, sidnames: list[str], beta: bool) -> str:
    inner = " ".join(sidnames)
    if beta:
        return f"{disp} (beta variant) ({inner})" if disp else f"{inner} (beta variant)"
    return f"{disp} ({inner})" if disp else inner


def main() -> None:
    dry = "--dry-run" in sys.argv
    root = Path(sys.argv[-1]) if len(sys.argv) > 1 and not sys.argv[-1].startswith("-") else Path(".")

    songlists: dict[str, tuple[list[str], list[dict[str, str]]]] = {}
    names: dict[str, dict[int, str]] = {}
    occ: list[tuple[str, int, str, str, dict]] = []  # game, sid, key, seq12, row
    for game in PRIORITY:
        with open(root / game / "songlist.tsv", encoding="utf-8") as f:
            r = csv.DictReader(f, delimiter="\t")
            fields = list(r.fieldnames or [])
            rows = list(r)
        songlists[game] = (fields, rows)
        names[game] = {}
        npth = root / game / "names.tsv"
        if npth.exists():
            for ln in npth.read_text(encoding="utf-8").splitlines():
                p = ln.split("\t")
                if len(p) >= 2 and p[0].startswith("0x"):
                    names[game][int(p[0], 16)] = p[1]
        for row in rows:
            sid = int(row["sid_hex"], 16)
            key, seq12 = song_keys(root / row["psf"], sid)
            occ.append((game, sid, key, seq12, row))

    is_seqs = {seq12 for g, _s, _k, seq12, _r in occ if g == "is"}

    groups: dict[str, list[tuple[str, int, str, dict]]] = {}
    for game, sid, key, seq12, row in occ:
        groups.setdefault(key, []).append((game, sid, seq12, row))

    pointers = merged = 0
    for key, members in groups.items():
        cgame, csid, cseq12, crow = members[0]
        canon = [(s, sq, r) for g, s, sq, r in members if g == cgame]
        sidnames = [f"{s:04x}_{r['container']}" for s, _sq, r in sorted(canon)]
        beta_c = cgame == "is-demo" and cseq12 not in is_seqs
        disp = sanitize(names[cgame].get(csid, ""))
        mname = display_name(disp, sidnames, beta_c) + ".flac"
        cflac_cur = root / crow["flac"]
        merged_path = (cflac_cur.parent if cflac_cur.suffix == ".flac"
                       else root / cgame / "flac") / mname
        if len(canon) > 1:
            merged += 1
            print(f"{cgame} merge {[hex(s) for s, _q, _r in canon]} -> {mname}")
        if not dry:
            if cflac_cur.suffix == ".flac" and merged_path != cflac_cur and cflac_cur.exists():
                cflac_cur.rename(merged_path)
            elif cflac_cur.suffix != ".flac":
                # canonical row currently a pointer (repaired state): the
                # merged file may exist under the old name in this folder;
                # find it via any canon member's current .flac
                for _s, _sq, r in canon:
                    p = root / r["flac"]
                    if p.suffix == ".flac" and p.exists() and p != merged_path:
                        p.rename(merged_path)
                        break
        for _s, _sq, r in canon:
            cur = root / r["flac"]
            if not dry and cur.suffix == ".txt" and cur.exists():
                cur.unlink()
            r["flac"] = rel(root, merged_path)

        for g, s, sq, r in members:
            if g == cgame:
                continue
            pointers += 1
            beta = g == "is-demo" and sq not in is_seqs
            disp_g = sanitize(names[g].get(s, ""))
            lname = display_name(disp_g, [f"{s:04x}_{r['container']}"], beta)
            cur = root / r["flac"]
            local = root / g / "flac" / (lname + ".txt")
            if not dry:
                if cur.exists() and cur != local:
                    cur.unlink()
                # drop a stale reflink/full copy at the .flac stem, if any
                stale = root / g / "flac" / (lname + ".flac")
                if stale.exists() and stale != cur:
                    stale.unlink()
                local.write_text(
                    f"Same song (identical SEQ + bank) as the copy kept in {cgame}:\n"
                    f"  {rel(root, merged_path)}\n"
                    f"Deduplicated by priority IS > EP > IS Demo > Sumaru TV "
                    f"(see tools/dedup_flac.py). Regenerate with tools/render_drv.py.\n",
                    encoding="utf-8")
            r["flac"] = rel(root, local)

    if not dry:
        for game, (fields, rows) in songlists.items():
            with open(root / game / "songlist.tsv", "w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fields, delimiter="\t", lineterminator="\n")
                w.writeheader()
                w.writerows(rows)
    print(f"distinct={len(groups)} merged_groups={merged} noncanonical={pointers}")
    if not dry:
        for game in PRIORITY:
            tag_output(root / game)


if __name__ == "__main__":
    main()
