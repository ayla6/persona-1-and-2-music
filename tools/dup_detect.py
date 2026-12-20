"""Cross-disc duplicate detection: files, sound containers, sequences, banks.

Usage: dup_detect.py <out.tsv> <label=path> [<label=path> ...]
Labels are short disc names (is, ep, sumaru, demo, demo01923).
Output columns: kind, sha1_12, discs, locations (first few), exclusive_to
"""
from __future__ import annotations

import hashlib
import struct
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from disc import Image  # noqa: E402
from inventory import positions  # noqa: E402
from parse_container import parse  # noqa: E402


def sha1(b: bytes) -> str:
    return hashlib.sha1(b).hexdigest()


def main() -> None:
    out_path = sys.argv[1]
    discs = []
    for arg in sys.argv[2:]:
        label, path = arg.split("=", 1)
        discs.append((label, path))

    # kind -> hash -> {disc: [locations]}
    tables: dict[str, dict[str, dict[str, list[str]]]] = {
        "file": defaultdict(lambda: defaultdict(list)),
        "container": defaultdict(lambda: defaultdict(list)),
        "seq": defaultdict(lambda: defaultdict(list)),
        "bank": defaultdict(lambda: defaultdict(list)),
    }
    for label, path in discs:
        im = Image(path)
        for f in im.files():
            if f.raw:
                data = im.file_bodies_streamed(f) if hasattr(im, "file_bodies_streamed") else im.bodies(f.lba, f.sectors)[: f.size]
                loc = f"F{f.index:04d}"
            else:
                data = im.file_data(f)
                loc = f"F{f.index:04d}"
            tables["file"][sha1(data)][label].append(loc)
            if f.raw:
                continue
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
                cloc = f"F{f.index:04d}#{n}:{c.name}"
                tables["container"][sha1(body)][label].append(cloc)
                for e in c.entries:
                    blk = body[c.seq_offsets[e.seq_index] : c.seq_offsets[e.seq_index] + c.seq_sizes[e.seq_index]]
                    tables["seq"][sha1(blk)][label].append(f"{cloc}:sid{e.sid:04x}")
                for bi, v in enumerate(c.vabs):
                    vh = body[v.offset : v.offset + v.header_size]
                    # sample area = u32 size prefix + ADPCM bytes; hash the ADPCM
                    sd = body[v.sample_offset + 4 : v.sample_offset + 4 + v.sample_size]
                    tables["bank"][sha1(vh + sd)][label].append(f"{cloc}:bank{bi}")
        print(f"{label}: done", flush=True)

    rows = ["kind\tsha1_12\tdiscs\texclusive_to\tlocations"]
    summary: dict[str, dict[str, int]] = {}
    for kind, table in tables.items():
        shared = sum(1 for m in table.values() if len(m) > 1)
        excl_by_disc: dict[str, int] = defaultdict(int)
        for h, m in table.items():
            if len(m) == 1:
                excl_by_disc[next(iter(m))] += 1
        summary[kind] = dict(total=len(table), shared=shared, **{f"excl_{d}": excl_by_disc.get(d, 0) for d, _ in discs})
        for h, m in table.items():
            locs = ";".join(f"{d}:{locs[0]}" for d, locs in sorted(m.items()))
            excl = next(iter(m)) if len(m) == 1 else ""
            rows.append(f"{kind}\t{h[:12]}\t{','.join(sorted(m))}\t{excl}\t{locs}")
    Path(out_path).write_text("\n".join(rows) + "\n", encoding="utf-8")
    for kind, s in summary.items():
        print(kind, s)
    print(f"wrote {out_path}")


if __name__ == "__main__":
    main()
