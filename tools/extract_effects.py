# SPDX-License-Identifier: GPL-3.0-or-later
"""Extract every non-BGM sound effect of a Persona 2 disc to FLAC.

BGM entries are container entries with field_a == 0 (see list_bgm.py);
this takes the rest -- field_a != 0, plus sid 0x3f00 (effe_snd, which sits
in group 0 in some containers but is an effect, not a song) -- and renders
each one through the game's own driver with tools/psxdrv (which plays any
entry group via --field-a), stopping at the first loop jump or natural
sequence end. Entries are deduplicated by (SEQ bytes, bank bytes,
field_a, field_b): the same effect is embedded in dozens of event files,
and field_b is the volume the game plays it at, so both belong to the key.

Outputs: <game_dir>/effects_flac/<sid>_<container>.flac and an index
<game_dir>/effects.tsv (canonical copy, alias sids, length/loops/peak,
status). Renders already recorded in the TSV with a FLAC present are
skipped unless --redo/--only. The raw event sound packs (IS F0058, EP
F0851) are a different, non-container format and are not covered here.

Usage: extract_effects.py <game_dir> <disc.bin> [--jobs N] [--redo]
                           [--only-sid 0xXXXX] [--outdir DIR] [--tsv FILE]
"""
from __future__ import annotations

import argparse
import hashlib
import re
import struct
import subprocess
import sys
import threading
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from build_psf import CONTAINER_OFF, PARAMS_OFF, STUB_ADDR, psf_file, psx_exe  # noqa: E402
from disc import Image  # noqa: E402
from inventory import positions  # noqa: E402
from parse_container import parse  # noqa: E402
from parse_seq import parse_seq  # noqa: E402
from tag_files import GAMES, PSF_BY  # noqa: E402

PSXDRV = HERE / "psxdrv"

# game key -> (gp, nslots for the stub params, stub bin, psxdrv cfg or None)
GAMES_CFG = {
    "is": (0x800780C0, 14, "stub_is.bin", None),
    "ep": (0x8007C970, 21, "stub_ep.bin", "ep_drv.cfg"),
}

TSV_FIELDS = [
    "sig", "sid_hex", "sid", "container", "file", "entry", "seq_index",
    "bank", "field_a", "field_b", "group", "duration_s", "notes", "copies",
    "aliases", "seq_hash", "bank_hash", "flac", "length_s", "ended",
    "loop_jumps", "peak", "rms", "status",
]


def scan(disc: str) -> list[dict]:
    """All non-BGM entries, deduplicated by (seq, bank, field_a, field_b)."""
    im = Image(disc)
    by_index = {f.index: f for f in im.files()}
    rows: dict[str, dict] = {}
    for fidx in sorted(by_index):
        f = by_index[fidx]
        if f.raw:
            continue
        data = im.file_data(f)
        for entry_n, p in enumerate(positions(data)):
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
                if e.field_a == 0 and e.sid != 0x3F00:
                    continue
                if e.seq_index >= len(c.seq_offsets) or e.bank >= len(c.vabs):
                    continue
                blk = body[c.seq_offsets[e.seq_index] :
                           c.seq_offsets[e.seq_index] + c.seq_sizes[e.seq_index]]
                v = c.vabs[e.bank]
                bank = (body[v.offset : v.offset + v.header_size] +
                        body[v.sample_offset + 4 : v.sample_offset + 4 + v.sample_size])
                seq_hash = hashlib.sha1(blk).hexdigest()
                bank_hash = hashlib.sha1(bank).hexdigest()
                sig = hashlib.sha1(f"{seq_hash}:{bank_hash}:{e.field_a}:{e.field_b}".encode()).hexdigest()[:12]
                r = rows.get(sig)
                if r is None:
                    dur, notes, status = 0.0, 0, ""
                    try:
                        s = parse_seq(blk)
                        dur = s.end_tick * s.tempo / s.resolution / 1e6
                        notes = sum(1 for ev in s.events
                                    if (ev.status & 0xF0) == 0x90 and ev.data[1] > 0)
                    except Exception:
                        status = "skipped-seq-parse"
                    if not status and notes == 0:
                        status = "skipped-no-notes"
                    r = dict(
                        sig=sig, sid=e.sid, container=c.name or "noname",
                        file=f.index, entry=entry_n, seq_index=e.seq_index,
                        bank=e.bank, field_a=e.field_a, field_b=e.field_b,
                        group=c.group, duration_s=dur, notes=notes,
                        seq_hash=seq_hash, bank_hash=bank_hash,
                        copies=0, alias_sids=set(), status=status or "pending",
                        length_s="", ended="", loop_jumps="", peak="", rms="",
                    )
                    rows[sig] = r
                r["copies"] += 1
                r["alias_sids"].add(e.sid)
    out = []
    for r in rows.values():
        sids = sorted(r.pop("alias_sids"))
        r["aliases"] = ";".join(f"{s:#06x}" for s in sids if s != r["sid"])
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", r["container"]) or "noname"
        r["stem"] = f"{r['sid']:04x}_{name}"
        out.append(r)
    # Disambiguate identical stems (e.g. the effe_snd variants share
    # sid+container name but are different effects).
    seen: dict[str, int] = {}
    for r in out:
        seen[r["stem"]] = seen.get(r["stem"], 0) + 1
    for r in out:
        if seen[r["stem"]] > 1:
            r["stem"] += f"_F{r['file']:04d}"
    seen = {}
    for r in out:
        seen[r["stem"]] = seen.get(r["stem"], 0) + 1
    for r in out:
        if seen[r["stem"]] > 1:
            r["stem"] += f"_{r['sig']}"
        r["flac_name"] = r["stem"] + ".flac"
    out.sort(key=lambda r: (r["sid"], r["container"], r["field_a"], r["field_b"], r["file"], r["entry"]))
    return out


def build_lib(disc: str, game: str, tmpdir: Path) -> Path:
    """The psflib half of the BGM PSF set (game exe + stub), as build_psf.py makes it."""
    gp, nslots, stub_name, _cfg = GAMES_CFG[game]
    im = Image(disc)
    exe = im.read_iso_file(im.iso()[im.executable()])
    stub = (HERE / stub_name).read_bytes()
    t_addr, t_size = struct.unpack_from("<2I", exe, 0x18)
    game_body = exe[0x800 : 0x800 + t_size]
    stub_off = STUB_ADDR - t_addr
    lib_body = bytearray(stub_off + PARAMS_OFF + 0x40)
    lib_body[0 : len(game_body)] = game_body
    lib_body[stub_off : stub_off + len(stub)] = stub
    lib_exe = psx_exe(STUB_ADDR, gp, t_addr, bytes(lib_body))
    lib = tmpdir / f"{game}.psflib"
    album = GAMES[game][0]
    lib.write_bytes(psf_file(lib_exe, {"game": album, "psfby": PSF_BY}))
    return lib


def build_mini(game: str, body: bytes, ent_sid: int, ent_fa: int) -> bytes:
    gp, nslots, _stub, _cfg = GAMES_CFG[game]
    c = parse(body)
    ent = next(e for e in c.entries if e.sid == ent_sid and e.field_a == ent_fa)
    vab0 = c.vabs[0]
    vab1_off = c.vabs[1].offset if len(c.vabs) > 1 else 0
    sample1_off = c.vabs[1].sample_offset + 4 if len(c.vabs) > 1 else 0
    params = struct.pack(
        "<12I",
        STUB_ADDR + CONTAINER_OFF,
        vab0.offset,
        vab0.sample_offset + 4,
        vab1_off,
        c.seq_offsets[ent.seq_index],
        sample1_off,
        ent.bank,
        0,
        vab0.sample_size,
        ent.sid,
        ent.seq_index,
        nslots,
    )
    mbody = bytearray((CONTAINER_OFF - PARAMS_OFF) + len(body))
    mbody[0 : len(params)] = params
    mbody[CONTAINER_OFF - PARAMS_OFF :] = body
    exe = psx_exe(STUB_ADDR + PARAMS_OFF, gp, STUB_ADDR + PARAMS_OFF, bytes(mbody))
    return psf_file(exe, {"_lib": f"{game}.psflib", "game": GAMES[game][0],
                          "title": f"[{ent.sid:#06x}] {c.name}", "length": "1.0", "fade": "0"})


def trim_wav(wav_path: Path, out_path: Path) -> tuple[int, float, float]:
    """Trim the driver's trailing silence pad; return (peak, rms, seconds)."""
    with wave.open(str(wav_path)) as w:
        params = w.getparams()
        raw = w.readframes(w.getnframes())
    a = np.frombuffer(raw, dtype=np.int16).reshape(-1, 2)
    if len(a) == 0:
        return 0, 0.0, 0.0
    ai = np.abs(a.astype(np.int32))
    peak = int(ai.max())
    rms = float(np.sqrt(np.mean(a.astype(np.float64) ** 2)))
    loud = np.flatnonzero((ai > 16).any(axis=1))
    keep = len(a) if len(loud) == 0 else min(len(a), int(loud[-1]) + 1 + params.framerate // 10)
    with wave.open(str(out_path), "wb") as w:
        w.setparams(params)
        w.writeframes(a[:keep].astype(np.int16).tobytes())
    return peak, rms, keep / params.framerate


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("game_dir", help="is or ep (folder in the repo root)")
    ap.add_argument("disc", help="disc .bin image")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--cfg", default="", help="psxdrv cfg (default: per game)")
    ap.add_argument("--max-seconds", type=float, default=180.0)
    ap.add_argument("--only-sid", default="")
    ap.add_argument("--redo", action="store_true")
    ap.add_argument("--outdir", default="", help="default <game_dir>/effects_flac")
    ap.add_argument("--tsv", default="", help="default <game_dir>/effects.tsv")
    args = ap.parse_args()

    game_dir = Path(args.game_dir)
    game = game_dir.name
    if game not in GAMES_CFG:
        sys.exit(f"{game_dir}: only {'/'.join(GAMES_CFG)} are supported (see GAMES_CFG)")
    outdir = Path(args.outdir) if args.outdir else game_dir / "effects_flac"
    outdir.mkdir(parents=True, exist_ok=True)
    tsv_path = Path(args.tsv) if args.tsv else game_dir / "effects.tsv"
    tmpdir = game_dir / ".effectstmp"
    tmpdir.mkdir(parents=True, exist_ok=True)
    cfg = args.cfg or (str(HERE / GAMES_CFG[game][3]) if GAMES_CFG[game][3] else "")
    album, year = GAMES[game]

    rows = scan(args.disc)
    print(f"{len(rows)} unique non-BGM effects on {game} "
          f"({sum(r['status'] == 'pending' for r in rows)} to render)", flush=True)

    # Resume: carry over finished renders recorded in the existing TSV.
    prev: dict[str, dict[str, str]] = {}
    if tsv_path.exists() and not args.redo:
        for ln in tsv_path.read_text(encoding="utf-8").splitlines()[1:]:
            parts = ln.split("\t")
            if len(parts) == len(TSV_FIELDS):
                prev[parts[0]] = dict(zip(TSV_FIELDS, parts))
    only = int(args.only_sid, 0) if args.only_sid else None
    lock = threading.Lock()

    def save_tsv() -> None:
        lines = ["\t".join(TSV_FIELDS)]
        for r in rows:
            vals = {
                "sig": r["sig"], "sid_hex": f"{r['sid']:#06x}", "sid": str(r["sid"]),
                "container": r["container"], "file": f"F{r['file']:04d}",
                "entry": str(r["entry"]), "seq_index": str(r["seq_index"]),
                "bank": str(r["bank"]), "field_a": str(r["field_a"]),
                "field_b": str(r["field_b"]), "group": f"{r['group']:#04x}",
                "duration_s": f"{r['duration_s']:.2f}", "notes": str(r["notes"]),
                "copies": str(r["copies"]), "aliases": r["aliases"],
                "seq_hash": r["seq_hash"][:12], "bank_hash": r["bank_hash"][:12],
                "flac": r["flac_name"] if r["status"] in ("ok", "capped") else "",
                "length_s": r["length_s"], "ended": r["ended"],
                "loop_jumps": r["loop_jumps"], "peak": r["peak"], "rms": r["rms"],
                "status": r["status"],
            }
            lines.append("\t".join(vals[k] for k in TSV_FIELDS))
        tmp = tsv_path.with_suffix(".tsv.tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(tsv_path)

    todo = []
    for r in rows:
        if r["status"] != "pending":
            continue
        if only is not None and r["sid"] != only:
            continue
        old = prev.get(r["sig"])
        if old and old["status"] in ("ok", "capped") and (outdir / r["flac_name"]).exists():
            for k in ("length_s", "ended", "loop_jumps", "peak", "rms", "status"):
                r[k] = old[k]
            continue
        todo.append(r)
    with lock:
        save_tsv()

    lib = build_lib(args.disc, game, tmpdir)
    local = threading.local()

    def thread_image() -> Image:
        if not hasattr(local, "im"):
            local.im = Image(args.disc)
            local.by_index = {f.index: f for f in local.im.files()}
        return local.im

    def render(r: dict) -> str:
        im = thread_image()
        data = im.file_data(local.by_index[r["file"]])
        pos = positions(data)
        p = pos[r["entry"]]
        size = struct.unpack_from("<I", data, p + 4)[0]
        body = data[p + 8 : p + size]
        mini = tmpdir / f"{r['sig']}.minipsf"
        wav = tmpdir / f"{r['sig']}.wav"
        info = tmpdir / f"{r['sig']}.tsv"
        try:
            mini.write_bytes(build_mini(game, body, r["sid"], r["field_a"]))
            cmd = [str(PSXDRV), str(lib), str(mini), str(wav),
                   "--sid", f"{r['sid']:#x}", "--field-a", str(r["field_a"]),
                   "--loops", "0", "--fade", "1", "--max-seconds", str(args.max_seconds),
                   "--info", str(info)]
            if cfg:
                cmd += ["--cfg", cfg]
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0 or not wav.exists():
                return f"failed-psxdrv-{res.returncode}: {res.stderr.strip()[-120:]}"
            kv = dict(ln.split("\t") for ln in info.read_text().splitlines() if "\t" in ln)
            trimmed = tmpdir / f"{r['sig']}-trim.wav"
            peak, rms, secs = trim_wav(wav, trimmed)
            r.update(peak=str(peak), rms=f"{rms:.1f}",
                     length_s=f"{secs:.3f}", ended=kv.get("ended", ""),
                     loop_jumps=kv.get("loop_jumps", ""))
            if peak <= 16:
                r["status"] = "silent"
                return f"silent peak={peak}"
            flac_tmp = outdir / f".{r['sig']}.flac.tmp"  # same dir: rename stays on one fs
            comment = (f"SE sid {r['sid']:#06x} container {r['container']} "
                       f"group {r['field_a']} F{r['file']:04d}#{r['entry']}")
            subprocess.run(
                ["flac", "-f", "-s",
                 "--tag", f"TITLE={r['stem']}", "--tag", "ARTIST=ATLUS Sound Team",
                 "--tag", f"ALBUM={album}", "--tag", f"DATE={year}",
                 "--tag", "GENRE=Game", "--tag", f"COMMENT={comment}",
                 str(trimmed), "-o", str(flac_tmp)],
                check=True, capture_output=True)
            outdir.mkdir(parents=True, exist_ok=True)
            flac_tmp.replace(outdir / r["flac_name"])
            capped = kv.get("ended") == "0" and kv.get("loop_jumps") == "0"
            r["status"] = "capped" if capped else "ok"
            return f"{secs:.1f}s peak={peak} rms={rms:.0f} {'CAPPED' if capped else ''}"
        except Exception as e:  # subprocess errors, parse errors, ...
            r["status"] = f"failed: {e!r}"[:160]
            return r["status"]
        finally:
            for pth in (mini, wav, info, tmpdir / f"{r['sig']}-trim.wav",
                        outdir / f".{r['sig']}.flac.tmp"):
                pth.unlink(missing_ok=True)

    failures = 0
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as ex:
        futs = {ex.submit(render, r): r for r in todo}
        for fut in as_completed(futs):
            r = futs[fut]
            try:
                msg = fut.result()
            except Exception as e:
                msg = f"failed: {e!r}"[:160]
                r["status"] = msg
            done += 1
            if r["status"].startswith("failed"):
                failures += 1
            if done % 25 == 0 or done == len(todo):
                print(f"[{done}/{len(todo)}] {r['sig']} {msg}", flush=True)
            with lock:
                save_tsv()
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"].split(":")[0]] = counts.get(r["status"].split(":")[0], 0) + 1
    print(f"done failures={failures} statuses={counts} -> {outdir} ({tsv_path})", flush=True)
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
