"""ECM (Error Code Modeler) decoder in pure Python.

Port of Neill Corlett's unecm logic (GPLv2, see work_extract/unecm.c
reference): records are varint type+count; type 0 literal, type 1 mode1
sectors, type 2 mode2 form1, type 3 mode2 form2. EDC/ECC are written as
zeros instead of regenerated (our disc reader only consumes user data
and XA bodies, which exclude ECC; streamed-file EDC tails are ignored
by the XA decoder). Output .bin is therefore extraction-faithful but
not byte-identical to the original in ECC/EDC positions.

Usage: ecm_decode.py <in.ecm> <out.bin>
"""
from __future__ import annotations

import struct
import sys


def main() -> None:
    inp, outp = sys.argv[1], sys.argv[2]
    data = open(inp, "rb").read()
    if data[:4] != b"ECM\x00":
        raise SystemExit("bad ECM magic")
    pos = 4
    out = bytearray()
    sync = b"\x00" + b"\xff" * 10 + b"\x00"
    while pos < len(data):
        c = data[pos]
        pos += 1
        typ = c & 3
        num = (c >> 2) & 0x1F
        bits = 5
        while c & 0x80:
            c = data[pos]
            pos += 1
            num |= (c & 0x7F) << bits
            bits += 7
        if num == 0xFFFFFFFF:
            break
        num += 1
        if num >= 0x80000000:
            raise SystemExit("corrupt count")
        if typ == 0:
            out += data[pos : pos + num]
            pos += num
        elif typ == 1:
            for _ in range(num):
                sector = bytearray(2352)
                sector[0:12] = sync
                sector[12:15] = data[pos : pos + 3]
                pos += 3
                sector[15] = 0x01
                sector[16 : 16 + 2048] = data[pos : pos + 2048]
                pos += 2048
                out += sector
        elif typ == 2:
            for _ in range(num):
                body = bytearray(2336)
                flags = data[pos : pos + 4]
                body[0:4] = flags
                body[4:8] = flags
                body[8 : 8 + 2048] = data[pos + 4 : pos + 4 + 2048]
                pos += 4 + 2048
                out += body
        else:
            for _ in range(num):
                body = bytearray(2336)
                flags = data[pos : pos + 4]
                body[0:4] = flags
                body[4:8] = flags
                body[8 : 8 + 2324] = data[pos + 4 : pos + 4 + 2324]
                pos += 4 + 2324
                out += body
    open(outp, "wb").write(bytes(out))
    print(f"decoded {inp} -> {outp}: {len(out)} bytes, {len(out)//2352} sectors (if 2352-aligned)")


if __name__ == "__main__":
    main()
