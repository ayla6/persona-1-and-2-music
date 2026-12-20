# SPDX-License-Identifier: GPL-3.0-or-later
"""Match Persona 1 OST tracks to the rendered p1/flac songs.

Usage: identify_p1.py <ost-dir> <flac-dir> <out.tsv> [names.tsv]

Same envelope-correlation idea as identify_tracks.py (the render is tiled
over the OST track's length, best offset by FFT cross-correlation), but
with every rendered song as a candidate. Output columns: ost_file,
ost_dur_s, best_flac, env_corr, offset_s, second_flac, second_corr.
Low correlations mean the OST track has no sequenced counterpart on the
disc (arranged/other tracks).

With names.tsv given, writes id, display name, OST track, spec_corr and
confidence: "sure" (spec >= 0.23, env >= 0.32, runner-up at least 0.08
lower, OST track >= 40 s), "guess" (spec >= 0.18 and env >= 0.25, OST
>= 40 s) or nothing. Thresholds recalibrated 2026-12-20 from 32
user-confirmed pairs (26 original sure + 6 newly confirmed: spec
0.235-0.94, env 0.32-0.91). p1_rip.py names files from the "sure" rows
only. Note: display names in names.tsv are then translated to English
by hand (OST file stems are Japanese); re-running write_names
regenerates Japanese display names.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from identify_tracks import HOP, RATE, envelope, spectral, spectral_corr, tile_corr  # noqa: E402


def write_names(rows: list[str], path: Path) -> None:
    import re
    best: dict[str, tuple[float, list[str]]] = {}
    for ln in rows[1:]:
        f = ln.split("\t")
        track, odur = f[0], float(f[1])
        spec, env, sec = float(f[3]), float(f[4]), float(f[6])
        conf = ("sure" if spec >= 0.23 and env >= 0.32 and spec - sec >= 0.08 and odur >= 40
                else "guess" if spec >= 0.18 and env >= 0.25 and odur >= 40 else "")
        if not conf:
            continue
        title = re.sub(r"^\d+-\d+\s+", "", Path(track).stem)
        cur = best.get(f[2])
        if cur is None or spec > cur[0]:
            best[f[2]] = (spec, [title, track, f"{spec:.3f}", conf])
    lines = ["id\tdisplay\tost_track\tspec_corr\tconfidence"]
    lines += [f"{k}\t" + "\t".join(v[1]) for k, v in sorted(best.items())]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    ost_dir, flac_dir, out = map(Path, sys.argv[1:4])
    # files may already carry a title: "<title> (<id>).flac" -> id
    cands = {}
    for f in sorted(flac_dir.glob("*.flac")):
        m = re.search(r"\((\w+)\)$", f.stem)
        cands[m.group(1) if m else f.stem] = (f, envelope(f)[: 400 * RATE // HOP])
    osts = sorted(p for p in ost_dir.rglob("*") if p.suffix.lower() in (".opus", ".flac", ".mp3", ".ogg", ".wav"))
    rows = ["ost_file\tost_dur_s\tbest_flac\tspec_corr\tenv_corr\tsecond_flac\tsecond_spec"]
    for ost in osts:
        env = envelope(ost)
        ost_spec = spectral(ost)
        cand = sorted(((tile_corr(env, e), n) for n, (_, e) in cands.items()),
                      key=lambda t: t[0][0], reverse=True)[:10]
        res = []
        for (c, off), n in cand:
            o = off * HOP / RATE
            sc = max(spectral_corr(ost_spec, spectral(cands[n][0]), x) for x in {o, 0.0})
            res.append((sc, c, n))
        res.sort(reverse=True)
        (sc, c, best), (sc2, _, second) = res[0], res[1]
        rows.append(f"{ost.relative_to(ost_dir)}\t{len(env) * HOP / RATE:.1f}\t{best}\t{sc:.3f}\t{c:.3f}\t"
                    f"{second}\t{sc2:.3f}")
        print(rows[-1], file=sys.stderr, flush=True)
    if len(sys.argv) > 4:
        write_names(rows, Path(sys.argv[4]))
    out.write_text("\n".join(rows) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
