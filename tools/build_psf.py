# SPDX-License-Identifier: GPL-3.0-or-later
"""Build PSF sets (psflib + minipsf per BGM song) for a Persona 2 disc.

Layout (per PSF spec): the _lib EXE provides the entry point. Our psflib
is the game executable image (t_addr from its header) extended with the
player stub at 0x801bc000; pc0 = stub entry, gp = game gp (0x800780c0 IS).
Each minipsf EXE is superimposed at 0x801bc200 (params) with the song's
container at 0x801bd000. See stub_is.asm for params.

Usage:
  build_psf.py <disc.bin> <bgm.tsv> <game-exe-file> <stub.bin> <outdir>
               <game-title> <lib-name> [--play-a2 N] [--loops N]
               [--fade-ms N] [--only-sid 0xXXXX] [--stub-addr 0x801bc000]
               [--gp 0x800780c0] [--sound-init 0xADDR] [--nslots 14]
                [--lengths-tsv FILE]
The last three are baked into the stub at assembly time; here they are
only documented for EP reuse (pass a stub assembled for that game).
"""
from __future__ import annotations

import argparse
import struct
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from disc import Image  # noqa: E402
from inventory import positions  # noqa: E402
from parse_container import parse  # noqa: E402
from parse_seq import parse_seq  # noqa: E402
from tag_files import PSF_BY, psf_seconds, psf_tag_block, tag_output  # noqa: E402

STUB_ADDR = 0x801BC000
PARAMS_OFF = 0x200
CONTAINER_OFF = 0x1000


def psf_file(exe_bytes: bytes, tags: dict[str, str]) -> bytes:
    comp = zlib.compress(exe_bytes)
    crc = zlib.crc32(comp) & 0xFFFFFFFF
    header = b"PSF\x01" + struct.pack("<3I", 0, len(comp), crc)
    return header + comp + psf_tag_block(tags)


def psx_exe(pc0: int, gp: int, t_addr: int, body: bytes) -> bytes:
    hdr = bytearray(0x800)
    hdr[0:8] = b"PS-X EXE"
    struct.pack_into("<8I", hdr, 0x10, pc0, gp, t_addr, len(body), 0, 0, 0, 0)
    return bytes(hdr) + body


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("disc")
    ap.add_argument("bgm_tsv")
    ap.add_argument("game_exe")
    ap.add_argument("stub_bin")
    ap.add_argument("outdir")
    ap.add_argument("game_title")
    ap.add_argument("lib_name")
    ap.add_argument("--play-a2", type=int, default=0)
    ap.add_argument("--loops", type=float, default=2.0)
    ap.add_argument("--fade-ms", type=int, default=10000)
    ap.add_argument("--only-sid", default="")
    ap.add_argument("--gp", type=lambda s: int(s, 0), default=0x800780C0)
    ap.add_argument("--nslots", type=int, default=14)
    ap.add_argument("--lengths-tsv", default="")
    ap.add_argument("--names-tsv", default="")
    args = ap.parse_args()

    names: dict[int, str] = {}
    if args.names_tsv:
        for ln in Path(args.names_tsv).read_text(encoding="utf-8").splitlines():
            parts = ln.split("\t")
            if len(parts) >= 2 and parts[0].startswith("0x"):
                names[int(parts[0], 16)] = parts[1]

    lengths: dict[int, tuple[int, int]] = {}
    if args.lengths_tsv:
        for ln in Path(args.lengths_tsv).read_text(encoding="utf-8").splitlines():
            parts = ln.split("\t")
            if len(parts) >= 3 and parts[0].startswith("0x"):
                lengths[int(parts[0], 16)] = (int(parts[1]), int(parts[2]))

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    stub = Path(args.stub_bin).read_bytes()
    im = Image(args.disc)
    by_index = {f.index: f for f in im.files()}

    # --- psflib: game exe image extended to stub, pc0 = stub entry
    exe = Path(args.game_exe).read_bytes()
    t_addr, t_size = struct.unpack_from("<2I", exe, 0x18)
    game_body = exe[0x800 : 0x800 + t_size]
    stub_file_off = STUB_ADDR - t_addr
    lib_body = bytearray(stub_file_off + PARAMS_OFF + 0x40)
    lib_body[0 : len(game_body)] = game_body
    lib_body[stub_file_off : stub_file_off + len(stub)] = stub
    lib_exe = psx_exe(STUB_ADDR, args.gp, t_addr, bytes(lib_body))
    lib_tags = {"game": args.game_title, "psfby": PSF_BY}
    (outdir / args.lib_name).write_bytes(psf_file(lib_exe, lib_tags))
    print(f"wrote {args.lib_name} (lib exe {len(lib_exe):#x} bytes)")

    only = int(args.only_sid, 0) if args.only_sid else None
    rows = [ln.split("\t") for ln in Path(args.bgm_tsv).read_text(encoding="utf-8").splitlines()[1:] if ln]
    count = 0
    # cache parsed containers
    cont_cache: dict[tuple[int, int], bytes] = {}
    for r in rows:
        sid = int(r[1])
        if only is not None and sid != only:
            continue
        fidx = int(r[2][1:])
        entry_n = int(r[3])
        key = (fidx, entry_n)
        if key not in cont_cache:
            data = im.file_data(by_index[fidx])
            pos = positions(data)
            p = pos[entry_n]
            size = struct.unpack_from("<I", data, p + 4)[0]
            cont_cache[key] = data[p + 8 : p + size]
        body = cont_cache[key]
        c = parse(body)
        ent = next(e for e in c.entries if e.sid == sid and e.field_a == 0)
        dur_s = float(r[7])
        vab0 = c.vabs[0]
        vab1_off = c.vabs[1].offset if len(c.vabs) > 1 else 0
        # sample data in SPU RAM starts after the 4-byte bank header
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
            args.play_a2,
            vab0.sample_size,
            sid,
            ent.seq_index,
            args.nslots,
        )
        # minipsf body superimposed at STUB_ADDR+PARAMS_OFF:
        # params, pad to container offset, container
        mbody = bytearray((CONTAINER_OFF - PARAMS_OFF) + len(body))
        mbody[0 : len(params)] = params
        mbody[CONTAINER_OFF - PARAMS_OFF:] = body
        exe_bytes = psx_exe(STUB_ADDR + PARAMS_OFF, args.gp, STUB_ADDR + PARAMS_OFF, bytes(mbody))
        disp = names.get(sid, "")
        tags = {
            "_lib": args.lib_name,
            "game": args.game_title,
            "title": disp if disp else f"[{sid:#06x}] {c.name}",
            "length": psf_seconds(lengths[sid][0] if sid in lengths else dur_s * args.loops * 1000),
            "fade": psf_seconds(lengths[sid][1] if sid in lengths else args.fade_ms),
            "psfby": PSF_BY,
        }
        if disp:
            safe = " ".join(disp.replace("/", "-").split())
            fname = f"{safe} ({sid:04x}_{c.name}).minipsf"
        else:
            fname = f"{sid:04x}_{c.name}.minipsf"
        (outdir / fname).write_bytes(psf_file(exe_bytes, tags))
        count += 1
        if only is not None:
            print(f"  {fname} dur={dur_s:.1f}s container={len(body)}")
    print(f"built {count} minipsf into {outdir}")
    tag_output(outdir)


if __name__ == "__main__":
    main()
