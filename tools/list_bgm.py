# SPDX-License-Identifier: GPL-3.0-or-later
"""List BGM songs for a disc: container entries with field_a == 0
(the driver's BGM group slot), excluding effe_snd (sid 0x3f00), deduped
by sid. Canonical copy preference: main music banks first.

Usage: list_bgm.py <disc.bin> <out.tsv> [preferred-files-csv]
"""
from __future__ import annotations

import argparse
import hashlib
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from disc import Image  # noqa: E402
from inventory import positions  # noqa: E402
from parse_container import parse  # noqa: E402
from parse_seq import parse_seq  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("disc")
    ap.add_argument("out")
    ap.add_argument("--prefer", default="", help="comma-separated file indices, best first")
    args = ap.parse_args()
    prefer = [int(x) for x in args.prefer.split(",") if x]
    rank = {f: i for i, f in enumerate(prefer)}
    im = Image(args.disc)
    by_sid: dict[int, list[dict]] = {}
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
                if e.field_a != 0 or e.sid == 0x3F00:
                    continue
                blk = body[c.seq_offsets[e.seq_index] : c.seq_offsets[e.seq_index] + c.seq_sizes[e.seq_index]]
                try:
                    s = parse_seq(blk)
                except Exception:
                    continue
                dur = s.end_tick * s.tempo / s.resolution / 1e6
                notes = sum(1 for ev in s.events if (ev.status & 0xF0) == 0x90 and ev.data[1] > 0)
                rec = dict(
                    sid=e.sid, file=f.index, entry=n, name=c.name, group=c.group,
                    seq_index=e.seq_index, bank=e.bank, dur=dur, notes=notes,
                    tempo=s.tempo, resolution=s.resolution,
                    hash=hashlib.sha1(blk).hexdigest()[:12],
                    bank_hash=hashlib.sha1(body[c.vabs[e.bank].sample_offset + 4: c.vabs[e.bank].sample_offset + 4 + c.vabs[e.bank].sample_size]).hexdigest()[:12] if e.bank < len(c.vabs) else "",
                )
                by_sid.setdefault(e.sid, []).append(rec)
    rows = ["sid_hex\tsid\tfile\tentry\tname\tseq_index\tbank\tduration_s\tnotes\ttempo\tresolution\tseq_sha1_12\tcopies\tcopies_identical"]
    for sid in sorted(by_sid):
        recs = sorted(by_sid[sid], key=lambda r: (rank.get(r["file"], 10000), r["file"], r["entry"]))
        r = recs[0]
        identical = len({x["hash"] for x in recs}) == 1 and len({x["bank_hash"] for x in recs}) == 1
        rows.append(
            f"{sid:#06x}\t{sid}\tF{r['file']:04d}\t{r['entry']}\t{r['name']}\t{r['seq_index']}\t{r['bank']}\t"
            f"{r['dur']:.2f}\t{r['notes']}\t{r['tempo']}\t{r['resolution']}\t{r['hash']}\t{len(recs)}\t{1 if identical else 0}"
        )
    Path(args.out).write_text("\n".join(rows) + "\n", encoding="utf-8")
    print(f"{len(by_sid)} unique BGM sids -> {args.out}")


if __name__ == "__main__":
    main()
