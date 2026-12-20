# SPDX-License-Identifier: GPL-3.0-or-later
"""Structural check of a PSF set: headers, CRCs, EXE fields, superimpose.

Usage: check_psf.py <psflib> <minipsf...>
"""
from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path


def load_psf(path: Path):
    d = path.read_bytes()
    assert d[:3] == b"PSF" and d[3] == 1, f"{path}: bad magic"
    r, n, crc = struct.unpack_from("<3I", d, 4)
    comp = d[16 + r : 16 + r + n]
    assert (zlib.crc32(comp) & 0xFFFFFFFF) == crc, f"{path}: CRC mismatch"
    exe = zlib.decompress(comp)
    assert exe[:8] == b"PS-X EXE", f"{path}: bad EXE magic"
    pc0, gp, taddr, tsize = struct.unpack_from("<4I", exe, 0x10)
    assert len(exe) == 0x800 + tsize, f"{path}: EXE size {len(exe):#x} != 0x800+{tsize:#x}"
    rest = d[16 + r + n:]
    tags = {}
    if rest.startswith(b"[TAG]"):
        for part in rest[5:].replace(b"\n", b"\0").split(b"\0"):
            if b"=" in part:
                k, v = part.split(b"=", 1)
                tags[k.decode()] = v.decode()
    return exe, dict(pc0=pc0, gp=gp, taddr=taddr, tsize=tsize, tags=tags)


def main() -> None:
    lib_path = Path(sys.argv[1])
    lib_exe, lib_info = load_psf(lib_path)
    print(f"lib {lib_path.name}: pc0={lib_info['pc0']:#010x} taddr={lib_info['taddr']:#010x} tsize={lib_info['tsize']:#x}")
    ok = 0
    for fn in sys.argv[2:]:
        exe, info = load_psf(Path(fn))
        assert info["tags"].get("_lib") == lib_path.name, f"{fn}: _lib mismatch"
        # superimpose range must start at/after stub params area and not cover stub entry code (< +0x200)
        assert (info["taddr"] >= lib_info["pc0"] + 0x200 or info["taddr"] == lib_info["pc0"]
                or info["taddr"] + info["tsize"] <= lib_info["pc0"]), fn  # P2: params after stub; P1: below it
        ok += 1
    print(f"{ok} minipsf OK")


if __name__ == "__main__":
    main()
