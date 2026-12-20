# SPDX-License-Identifier: GPL-3.0-or-later
"""Extract BGM bank samples to WAV + per-bank TSV (tones + loops).

Usage: extract_samples.py <disc.bin> <bgm.tsv> <outdir>
Banks are deduplicated by (vh bytes + sample data) hash; canonical TSV
notes duplicate counts. Layout per bank:
  <outdir>/<bankname>/sample_<id:03d>.wav
  <outdir>/<bankname>.tsv
"""
from __future__ import annotations

import argparse
import hashlib
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from adpcm import decode, write_wav  # noqa: E402
from disc import Image  # noqa: E402
from inventory import positions  # noqa: E402
from parse_container import parse  # noqa: E402
from parse_vab import parse_vab  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("disc")
    ap.add_argument("bgm_tsv")
    ap.add_argument("outdir")
    args = ap.parse_args()
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    im = Image(args.disc)
    by_index = {f.index: f for f in im.files()}

    # canonical containers from bgm.tsv
    containers: dict[tuple[int, int], None] = {}
    rows = [ln.split("\t") for ln in Path(args.bgm_tsv).read_text(encoding="utf-8").splitlines()[1:] if ln]
    for r in rows:
        key = (int(r[2][1:]), int(r[3]))
        containers.setdefault(key)

    seen: dict[str, str] = {}  # bank hash -> bankname (canonical)
    banks_done = 0
    for (fidx, entry_n) in containers:
        data = im.file_data(by_index[fidx])
        pos = positions(data)
        p = pos[entry_n]
        size = struct.unpack_from("<I", data, p + 4)[0]
        body = data[p + 8 : p + size]
        c = parse(body)
        for bi, v in enumerate(c.vabs):
            vh = body[v.offset : v.offset + v.header_size]
            sdata = body[v.sample_offset : v.sample_offset + v.sample_size]
            h = hashlib.sha1(vh + sdata).hexdigest()[:12]
            bankname = f"F{fidx:04d}_{c.name}_bank{bi}"
            if h in seen:
                continue
            seen[h] = bankname
            vb = parse_vab(vh, v.sample_size)
            bdir = outdir / bankname
            bdir.mkdir(parents=True, exist_ok=True)
            # decode samples (VB area starts with a u32 total-size header;
            # sample data follows, back to back)
            sample_info: dict[int, tuple[int, int | None, int | None]] = {}
            off = 4
            for sid in range(1, vb.n_samples + 1):
                ln = vb.sample_lengths[sid]
                dec = decode(body[v.sample_offset + off : v.sample_offset + off + ln])
                off += ln
                fname = f"sample_{sid:03d}.wav"
                rep = dec.end_flag == 3
                write_wav(str(bdir / fname), dec.samples, 44100,
                          dec.loop_start if rep else None, dec.loop_end if rep else None)
                sample_info[sid] = (len(dec.samples), dec.loop_start, dec.loop_end)
            tsv = ["kind\tprogram\ttone\tkey_min\tkey_max\troot\tfine\tvol\tpan\tmode\tadsr1\tadsr2\trelease_rate\tsample_id\tsample_file\tsamples\tloop_start\tloop_end"]
            used_samples = set()
            for t in vb.tones:
                used_samples.add(t.sample_id)
                ns, ls, le = sample_info.get(t.sample_id, (0, None, None))
                tsv.append(
                    f"tone\t{t.program}\t{t.index_in_program}\t{t.key_min}\t{t.key_max}\t{t.root}\t{t.fine}\t"
                    f"{t.volume}\t{t.pan}\t{t.mode}\t{t.adsr1:#06x}\t{t.adsr2:#06x}\t{t.adsr2 & 0x1F}\t"
                    f"{t.sample_id}\tsample_{t.sample_id:03d}.wav\t{ns}\t{ls if ls is not None else ''}\t{le if le is not None else ''}"
                )
            for sid in range(1, vb.n_samples + 1):
                if sid in used_samples:
                    continue
                ns, ls, le = sample_info[sid]
                tsv.append(
                    f"sample\t\t\t\t\t\t\t\t\t\t\t\t\t\t{sid}\tsample_{sid:03d}.wav\t{ns}\t"
                    f"{ls if ls is not None else ''}\t{le if le is not None else ''}"
                )
            (outdir / f"{bankname}.tsv").write_text("\n".join(tsv) + "\n", encoding="utf-8")
            banks_done += 1
    print(f"banks extracted (unique): {banks_done} from {len(containers)} containers -> {outdir}")


if __name__ == "__main__":
    main()
