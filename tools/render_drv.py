# SPDX-License-Identifier: GPL-3.0-or-later
"""Render all BGM FLACs of one game with the real driver (tools/psxdrv).

For each songlist row: psxdrv <lib> <minipsf> tmp.wav --sid N
[--cfg F] --info tmp.tsv, sanity-check RMS, encode FLAC over the old
file, and record length/fade/loops in <game>/drv_info.tsv (also used
for PSF length tags via build_psf.py --lengths-tsv).

Usage: render_drv.py <game_dir> <lib.psf> [--cfg FILE] [--redo]
                     [--only 0xXXXX] [--tmpdir DIR] [--jobs N]
Songs already in drv_info.tsv with an existing FLAC are skipped
unless --redo/--only, so an interrupted run resumes. --jobs runs
that many songs concurrently (each psxdrv/flac is a subprocess).
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import threading
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from tag_files import tag_output  # noqa: E402

PSXDRV = HERE / "psxdrv"


def load_info(path: Path) -> dict[str, str]:
    info: dict[str, str] = {}
    if path.exists():
        for ln in path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                info[ln.split("\t")[0]] = ln
    return info


def save_info(path: Path, info: dict[str, str]) -> None:
    tmp = path.with_suffix(".tsv.tmp")
    tmp.write_text("".join(v + "\n" for _, v in sorted(info.items())), encoding="utf-8")
    tmp.replace(path)


def rms16(wav_path: Path) -> float:
    with wave.open(str(wav_path)) as w:
        n = w.getnframes()
        data = w.readframes(n)
    import array
    a = array.array("h")
    a.frombytes(data)
    return (sum(x * x for x in a) / len(a)) ** 0.5 if a else 0.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("game_dir")
    ap.add_argument("lib_psf")
    ap.add_argument("--cfg", default="")
    ap.add_argument("--redo", action="store_true")
    ap.add_argument("--only", default="")
    ap.add_argument("--tmpdir", default="")
    ap.add_argument("--jobs", type=int, default=1)
    args = ap.parse_args()

    game = Path(args.game_dir)
    lib = Path(args.lib_psf)
    tmpdir = Path(args.tmpdir) if args.tmpdir else game / ".drvtmp"
    tmpdir.mkdir(parents=True, exist_ok=True)

    songlist = game / "songlist.tsv"
    rows = [ln.split("\t") for ln in songlist.read_text(encoding="utf-8").splitlines()[1:] if ln]
    info_path = game / "drv_info.tsv"
    info = load_info(info_path)
    lock = threading.Lock()
    only = int(args.only, 0) if args.only else None

    todo: list[tuple[int, str, Path, Path]] = []
    for r in rows:
        sid_hex = r[0]
        sid = int(sid_hex, 16)
        if only is not None and sid != only:
            continue
        if not args.redo and only is None and sid_hex in info and Path(r[6]).exists():
            continue
        todo.append((sid, sid_hex, Path(r[5]), Path(r[6])))

    def render(job: tuple[int, str, Path, Path]) -> tuple[str, str]:
        sid, sid_hex, mini, flac = job
        wav_path = tmpdir / f"{sid:04x}.wav"
        info_tsv = tmpdir / f"{sid:04x}.tsv"
        flac_tmp = tmpdir / f"{sid:04x}.flac"
        cmd = [str(PSXDRV), str(lib), str(mini), str(wav_path),
               "--sid", sid_hex, "--info", str(info_tsv)]
        if args.cfg:
            cmd += ["--cfg", args.cfg]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0 or not wav_path.exists():
            return sid_hex, f"FAILED psxdrv rc={res.returncode}\n{res.stderr[-500:]}"
        kv = dict(ln.split("\t") for ln in info_tsv.read_text().splitlines() if "\t" in ln)
        length_s = float(kv["length_s"])
        fade_s = float(kv["fade_s"])
        loops = int(kv["loop_jumps"])
        ended = int(kv["ended"])
        rms = rms16(wav_path)
        if rms < 50:
            return sid_hex, f"FAILED near-silent rms={rms:.1f}"
        subprocess.run(["flac", "-f", "-s", str(wav_path), "-o", str(flac_tmp)],
                       check=True, capture_output=True)
        flac.parent.mkdir(parents=True, exist_ok=True)
        flac_tmp.replace(flac)
        length_ms = round((length_s - fade_s) * 1000)
        line = (f"{sid_hex}\t{length_ms}\t{round(fade_s * 1000)}\t"
                f"{loops}\t{ended}\t{length_s:.3f}")
        with lock:
            info[sid_hex] = line
            save_info(info_path, info)
        wav_path.unlink(missing_ok=True)
        info_tsv.unlink(missing_ok=True)
        tag = " CAPPED(no loop/end)" if loops == 0 and not ended else ""
        return sid_hex, (f"{length_s:.1f}s fade={fade_s:.0f} loops={loops} "
                         f"ended={ended} rms={rms:.0f}{tag}")

    failures = 0
    capped: list[str] = []
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as ex:
        futs = {ex.submit(render, job): job[1] for job in todo}
        for fut in as_completed(futs):
            sid_hex = futs[fut]
            try:
                _, msg = fut.result()
            except Exception as e:  # flac encode etc.
                failures += 1
                print(f"{sid_hex} FAILED {e!r}", flush=True)
                continue
            done += 1
            if msg.startswith("FAILED"):
                failures += 1
            if "CAPPED" in msg:
                capped.append(sid_hex)
            print(f"[{done}/{len(todo)}] {sid_hex} {msg}", flush=True)
    print(f"done failures={failures} capped={capped}", flush=True)
    tag_output(game)
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
