# SPDX-License-Identifier: GPL-3.0-or-later
"""Minimal MODE2/2352 disc reader for Persona 2 PS1 (IS SLPS-02100, EP SLPS-02785).

Vendored from the translation project's src/pipeline/disc.py (read-only there);
this copy is standalone so the tools here can be handed on. FILEPOS.DAT at ISO
LBA 23 lists (sector,size) entries; file number = index.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Final

SECTOR: Final = 2352
BODY: Final = SECTOR - 16
PVD_LBA: Final = 16
FILEPOS_ENTRY: Final = 8


@dataclass(frozen=True)
class IsoRecord:
    path: str
    lba: int
    size: int


@dataclass(frozen=True)
class FileEntry:
    index: int
    lba: int
    size: int
    raw: bool  # streamed: 2336 bytes/sector, else 2048

    @property
    def sectors(self) -> int:
        return -(-self.size // (2336 if self.raw else 2048))


class Image:
    def __init__(self, path: str) -> None:
        self.path = path
        self.file = open(path, "rb")
        self.file.seek(0, 2)
        self.total = self.file.tell() // SECTOR

    def raw(self, lba: int) -> bytes:
        self.file.seek(lba * SECTOR)
        return self.file.read(SECTOR)

    def user(self, lba: int) -> bytes:
        return self.raw(lba)[24 : 24 + 2048]

    def bodies(self, lba: int, count: int) -> bytes:
        self.file.seek(lba * SECTOR)
        raw = self.file.read(count * SECTOR)
        return b"".join(raw[n * SECTOR + 16 : (n + 1) * SECTOR] for n in range(count))

    def iso(self) -> dict[str, IsoRecord]:
        pvd = self.user(PVD_LBA)
        out: dict[str, IsoRecord] = {}

        def walk(lba: int, size: int, prefix: str) -> None:
            for n in range(-(-size // 2048)):
                sec = self.user(lba + n)
                pos = 0
                while pos < 2048 and sec[pos]:
                    length = sec[pos]
                    ext = struct.unpack_from("<I", sec, pos + 2)[0]
                    esize = struct.unpack_from("<I", sec, pos + 10)[0]
                    name = sec[pos + 33 : pos + 33 + sec[pos + 32]]
                    if name not in (b"\0", b"\1"):
                        text = name.decode("ascii").split(";")[0]
                        if sec[pos + 25] & 2:
                            walk(ext, esize, prefix + text + "/")
                        else:
                            out[prefix + text] = IsoRecord(prefix + text, ext, esize)
                    pos += length

        walk(struct.unpack_from("<I", pvd, 158)[0], struct.unpack_from("<I", pvd, 166)[0], "")
        return out

    def read_iso_file(self, record: IsoRecord) -> bytes:
        return b"".join(
            self.user(record.lba + n) for n in range(-(-record.size // 2048))
        )[: record.size]

    def executable(self) -> str:
        config = self.read_iso_file(self.iso()["SYSTEM.CNF"]).decode("ascii", "replace")
        for line in config.splitlines():
            key, _, value = line.partition("=")
            if key.strip().upper() == "BOOT":
                return value.strip().split(":", 1)[-1].lstrip("\\/").split(";")[0].replace("\\", "/")
        raise ValueError(f"{self.path}: SYSTEM.CNF boots nothing")

    def files(self) -> list[FileEntry]:
        table = self.read_iso_file(self.iso()["FILEPOS.DAT"])
        out: list[FileEntry] = []
        for index in range(len(table) // FILEPOS_ENTRY):
            lba, size = struct.unpack_from("<II", table, index * FILEPOS_ENTRY)
            if size:
                raw = bool(self.raw(lba)[18] & 0x60)
                out.append(FileEntry(index, lba, size, raw))
        return out

    def file_data(self, entry: FileEntry) -> bytes:
        if entry.raw:
            raise ValueError(f"file {entry.index} is streamed, not data")
        bodies = self.bodies(entry.lba, entry.sectors)
        return b"".join(
            bodies[n * BODY + 8 : n * BODY + 8 + 2048] for n in range(entry.sectors)
        )[: entry.size]

    def file_bodies_streamed(self, entry: FileEntry) -> bytes:
        return self.bodies(entry.lba, entry.sectors)[: entry.size]
