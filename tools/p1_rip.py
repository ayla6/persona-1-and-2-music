# SPDX-License-Identifier: GPL-3.0-or-later
"""Persona 1 (Megami Ibunroku Persona, SLPS-00500) BGM ripper.

Persona 1 uses stock Sony libsnd (SEQ/VAB) code linked into the main
executable, so every song is: one SEQ + one VAB header + one headerless
sample body.  This script finds them on the disc image, builds a
(lib.psf, mini.psf) pair per song in tools/psxdrv's libsnd mode
(tools/p1_drv.cfg), renders it with the real game code and encodes FLAC.

Song sources:
  ADV/BGM.BIN + ADV/BVB.BIN   64 songs (u16 sector tables; BGM block i
                              holds the SEQ + VAB header, BVB block i the
                              VAB body)
  Dxx/DxxS.BIN + DxxA.VB      one dungeon BGM per dungeon (u32 offset
                              table; entry 0 = SEQ, entries 32.. = VAB
                              headers; the first VAB's body is DxxA.VB)

Usage:
  p1_rip.py list [--disc PATH | --discs DIR]
  p1_rip.py render <out_dir> [--disc PATH | --discs DIR] [--only NAME ...] [--redo] [--jobs N]

Without --disc the Persona 1 image is found automatically (find_discs.py).
If <out_dir>/names.tsv exists (identify_p1.py) files get OST names.
"""
from __future__ import annotations

import argparse
import hashlib
import tempfile
import re
import struct
import subprocess
import sys
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import asm_stub  # noqa: E402,F401
import disc  # noqa: E402

PSXDRV = HERE / "psxdrv"
CFG = HERE / "p1_drv.cfg"
CFG_REV1 = HERE / "p1_rev1_drv.cfg"
GP_REV1 = 0x80055BD0
REV1_EXE_SHA1 = "fd0af59ae98d"   # Rev 1 build: different libsnd addresses + gp

TEXT_ADDR = 0x80010000
PARAM_ADDR = 0x80100200
HDR_ADDR = 0x80101000
SEQ_ADDR = 0x80105000
BODY_ADDR = 0x80120000


@dataclass
class Song:
    name: str          # file-system friendly id, e.g. adv_bgm_00 / dng_d00
    source: str        # human description
    seq: bytes
    vab_hdr: bytes
    vab_body: bytes
    play_mode: int = 1
    l_count: int = 0   # 0 = loop forever (psxdrv stops after --loops loops)
    volume: int = 0x7F
    aliases: list = field(default_factory=list)
    alt_banks: list = field(default_factory=list)  # further (hdr, body) pairs to try if primary renders silent


# ---------------------------------------------------------------- VAB ----

def vab_sizes(h: bytes) -> tuple[int, int]:
    """(header_size, body_size) of a VAB header."""
    magic, _ver, _vid, _fsize, _r, ps, _ts, vs = struct.unpack_from("<4sIIIHHHH", h, 0)
    if magic != b"pBAV":
        raise ValueError("not a VAB header")
    base = 32 + 2048 + ps * 512
    lens = struct.unpack_from("<256H", h, base)
    return base + 512, sum(v * 8 for v in lens[1:vs + 1])


# ------------------------------------------------------------ sources ----

def sector_table(d: bytes, n: int) -> list[int]:
    return [struct.unpack_from("<H", d, 2 * i)[0] for i in range(n + 1)]


def adv_bgm_songs(bgm: bytes, bvb: bytes) -> list[Song]:
    bt = sector_table(bgm, 64)
    vt = sector_table(bvb, 64)
    out = []
    for i in range(64):
        b = bgm[bt[i] * 2048:bt[i + 1] * 2048]
        n = (struct.unpack_from("<I", b, 8)[0] + 8) // 4 - 2
        offs = [struct.unpack_from("<I", b, 8 + 4 * k)[0] + 8 for k in range(n)]
        # offs: VAB A hdr, VAB B hdr (shared SE bank), main SEQ, 3 SE SEQs
        hs, bs = vab_sizes(b[offs[0]:])
        # BVB blocks carry an 8-byte (load addr, end addr) prefix like BGM blocks
        body = bvb[vt[i] * 2048 + 8:vt[i + 1] * 2048][:bs]
        out.append(Song(f"adv_bgm_{i:02d}", f"ADV/BGM.BIN #{i}",
                        b[offs[2]:offs[3]], b[offs[0]:offs[0] + hs], body))
    return out


def dungeon_songs(im: disc.Image, iso: dict) -> list[Song]:
    out = []
    for key in sorted(iso):
        m = re.fullmatch(r"(D\d\d)/(D[0-9A-F]{2})S\.BIN", key)
        if not m:
            continue
        s = im.read_iso_file(iso[key])
        a = f"{m.group(1)}/{m.group(2)}A.VB"
        if a not in iso:
            continue
        n = struct.unpack_from("<I", s, 0)[0] // 4
        tab = [struct.unpack_from("<I", s, 4 * k)[0] for k in range(n)]
        nxt = min([o for o in tab if o > tab[0]] + [len(s)])
        seq = s[tab[0]:nxt]
        hdr_off = tab[32] if n > 32 else None
        if hdr_off is None:
            continue
        hs, bs = vab_sizes(s[hdr_off:])
        body = im.read_iso_file(iso[a])
        if len(body) != bs:
            print(f"warning: {key}: VAB wants {bs} body bytes, {a} has {len(body)}", file=sys.stderr)
        out.append(Song(f"dng_{m.group(2).lower()}", f"{key} + {a}",
                        seq, s[hdr_off:hdr_off + hs], body[:bs]))
    return out


def dungeon_cue_songs(im: disc.Image, iso: dict) -> list[Song]:
    """Dungeon S.BIN entries 1..31 that are music/cues (>= 1 s written or
    >= 20 notes). Entry 1 uses the main A bank; later entries are SE cues
    usually on the B bank, sometimes A or C — render() falls back through
    alt_banks until one is audible."""
    out = []
    for key in sorted(iso):
        m = re.fullmatch(r"(D\d\d)/(D[0-9A-F]{2})S\.BIN", key)
        if not m:
            continue
        s = im.read_iso_file(iso[key])
        n = struct.unpack_from("<I", s, 0)[0] // 4
        if n < 35:
            continue
        tab = [struct.unpack_from("<I", s, 4 * k)[0] for k in range(n)]
        banks = {}
        for ei, suf in ((32, "A"), (33, "B"), (34, "C")):
            bk = f"{m.group(1)}/{m.group(2)}{suf}.VB"
            if bk not in iso:
                continue
            hs, bs = vab_sizes(s[tab[ei]:])
            body = im.read_iso_file(iso[bk])[:bs]
            if len(body) == bs:
                banks[suf] = (s[tab[ei]:tab[ei] + hs], body)
        if not banks:
            continue
        for ei in range(1, 32):
            if not tab[ei] or tab[ei] >= len(s) - 16:
                continue
            r = seq_extent(s, tab[ei])
            if not r or (r[2] < 1.0 and r[1] < 20):
                continue
            order = ["A", "B", "C"] if ei == 1 else ["B", "A", "C"]
            avail = [x for x in order if x in banks]
            if not avail:
                continue
            out.append(Song(f"dng_{m.group(2).lower()}_e{ei}", f"{key} entry {ei}",
                            s[tab[ei]:tab[ei] + r[0]], banks[avail[0]][0], banks[avail[0]][1],
                            alt_banks=[banks[x] for x in avail[1:]]))
    return out


def adv_bgm_se_songs(bgm: bytes, bvb: bytes) -> list[Song]:
    """The 3 small SE SEQs in each ADV/BGM.BIN block (offs[3..5]), played
    with that block's VAB B header and the shared SE body (BVB block 63)."""
    bt = sector_table(bgm, 64)
    vt = sector_table(bvb, 64)
    b63 = bgm[bt[63] * 2048:bt[64] * 2048]
    n63 = (struct.unpack_from("<I", b63, 8)[0] + 8) // 4 - 2
    offs63 = [struct.unpack_from("<I", b63, 8 + 4 * k)[0] + 8 for k in range(n63)]
    _, bs63 = vab_sizes(b63[offs63[1]:])
    body63 = bvb[vt[63] * 2048 + 8:vt[64] * 2048][:bs63]
    out = []
    for i in range(64):
        b = bgm[bt[i] * 2048:bt[i + 1] * 2048]
        n = (struct.unpack_from("<I", b, 8)[0] + 8) // 4 - 2
        offs = [struct.unpack_from("<I", b, 8 + 4 * k)[0] + 8 for k in range(n)]
        hs, bs = vab_sizes(b[offs[1]:])
        for k in range(3, min(n, 6)):
            r = seq_extent(b, offs[k])
            if not r:
                continue
            out.append(Song(f"adv_se{i:02d}_{k - 2}", f"ADV/BGM.BIN #{i} SE{k - 2}",
                            b[offs[k]:offs[k] + r[0]], b[offs[1]:offs[1] + hs],
                            body63[:bs]))
    return out


def adv_se_songs(im: disc.Image, iso: dict) -> list[Song]:
    """Musical SEs from ADV/SE.BIN (128 two-sector blocks: SEQ + VAB header,
    body in the matching ADV/SVB.BIN block). One-note SFX triggers skipped."""
    se = im.read_iso_file(iso["ADV/SE.BIN"])
    svb = im.read_iso_file(iso["ADV/SVB.BIN"])
    st, svt = sector_table(se, 128), sector_table(svb, 128)
    out = []
    for i in range(128):
        blk = se[st[i] * 2048:st[i + 1] * 2048]
        q, v = blk.find(b"pQES"), blk.find(b"pBAV")
        if q < 0 or v < 0:
            continue
        r = seq_extent(blk, q)
        if not r or r[1] < 5:
            continue
        hs, bs = vab_sizes(blk[v:])
        body = svb[svt[i] * 2048 + 8:svt[i + 1] * 2048][:bs]
        if len(body) < bs:
            continue
        out.append(Song(f"se_{i:02d}", f"ADV/SE.BIN #{i}",
                        blk[q:q + r[0]], blk[v:v + hs], body))
    return out



def seq_extent(d: bytes, o: int) -> tuple[int, int, float] | None:
    """Walk the SEQp at d[o:]; return (length, note-on count, duration s)."""
    res = struct.unpack_from(">H", d, o + 8)[0]
    tempo = int.from_bytes(d[o + 10:o + 13], "big")
    pos, tick, running, notes, n = o + 13, 0, 0, 0, len(d)

    def vlq(p: int) -> tuple[int, int]:
        v = 0
        while True:
            b = d[p]
            p += 1
            v = (v << 7) | (b & 0x7F)
            if not b & 0x80:
                return v, p
    secs = 0.0
    try:
        while pos < n:
            f = d[pos]
            pos += 1
            if f & 0x80:
                st = running = f
            else:
                st = running
                pos -= 1
            hi = st & 0xF0
            if st == 0xFF:
                t = d[pos]
                pos += 1
                if t == 0x2F:
                    dl, pos = vlq(pos)
                    return pos - o, notes, secs + dl * tempo / res / 1e6
                pos += 3
                if t == 0x51:
                    tempo = int.from_bytes(d[pos - 3:pos], "big")
                dl, pos = vlq(pos)
                secs += dl * tempo / res / 1e6
                continue
            if hi == 0x90 and d[pos + 1] > 0:
                notes += 1
            pos += 1 if hi in (0xC0, 0xD0) else 2
            dl, pos = vlq(pos)
            secs += dl * tempo / res / 1e6
    except IndexError:
        pass
    return None


def looks_adpcm(b: bytes) -> bool:
    n = min(len(b) // 16, 256)
    if n < 16:
        return False
    ok = sum(1 for i in range(n) if b[16 * i + 1] < 8 and (b[16 * i] & 15) <= 12 and (b[16 * i] >> 4) <= 4)
    return ok / n > 0.95


def find_body(data: bytes, vab: int, hs: int, bs: int, ext: bytes | None) -> bytes | None:
    """Locate a VAB's sample body: external file, right after the header, or at EOF."""
    cands = []
    if ext is not None:
        cands.append(ext[:bs])
    cands.append(data[vab + hs:vab + hs + bs])
    cands.append(data[len(data) - bs:])
    for c in cands:
        if len(c) == bs and looks_adpcm(c):
            return c
    return None


def container_songs(name: str, data: bytes, ext_body: bytes | None = None,
                    min_notes: int = 60, min_secs: float = 20.0) -> list[Song]:
    """Songs in a file holding one VAB + several SEQs (music = long, many notes)."""
    v = data.find(b"pBAV")
    if v < 0:
        return []
    hs, bs = vab_sizes(data[v:])
    body = find_body(data, v, hs, bs, ext_body)
    if body is None:
        print(f"warning: {name}: no sample body found", file=sys.stderr)
        return []
    out = []
    pos = 0
    while (q := data.find(b"pQES", pos)) >= 0:
        pos = q + 4
        r = seq_extent(data, q)
        if r and r[1] >= min_notes and r[2] >= min_secs:
            out.append(Song(f"{name}_{q:x}", f"{name} SEQ@{q:#x}", data[q:q + r[0]],
                            data[v:v + hs], body))
    return out


def other_songs(im: disc.Image, iso: dict) -> list[Song]:
    out: list[Song] = []

    def rd(k: str) -> bytes:
        return im.read_iso_file(iso[k])

    for n in range(7):                      # 2D (overworld map) songs
        out += container_songs(f"map{n:02d}", rd(f"2D/2DSEQ{n:02d}.BIN"), rd(f"2D/MAP{n:02d}_WA.VB"))
    for c, label in (("B", "casino_b"), ("C", "casino_c"), ("D", "casino_d"),
                     ("P", "casino_p"), ("S", "casino_s")):
        out += container_songs(label, rd(f"CD0/{c}_DATA.BIN"))
    out += container_songs("name_entry", rd("NAMEDT.BIN"))
    out += container_songs("tyn", rd("ADV/TYNSE.BIN"))
    out += container_songs("tup", rd("D04/TUP.BIN"), rd("D04/TUP.VB"), min_notes=20)
    # ending: VAB, SEQ(s) repeated; pair every SEQ with the closest VAB before it
    end = rd("EXE/END.BIN")
    vabs = []
    pos = 0
    while (v := end.find(b"pBAV", pos)) >= 0:
        pos = v + 4
        hs, bs = vab_sizes(end[v:])
        vabs.append((v, hs, bs))
    for i, (v, hs, bs) in enumerate(vabs):
        stop = vabs[i + 1][0] if i + 1 < len(vabs) else len(end)
        # END.BIN objects are sector-aligned: a 4-byte load-address word at
        # each 2048 boundary, body right after it (not after the header).
        body_at = (v + hs + 2047) // 2048 * 2048 + 4
        body = end[body_at:body_at + bs]
        assert looks_adpcm(body), f"END.BIN VAB @{v:#x}: body at {body_at:#x} is not ADPCM"
        q = end.find(b"pQES", body_at + bs, stop)
        while q >= 0:
            r = seq_extent(end, q)
            if r and r[1] >= 20 and r[2] >= 10:
                out.append(Song(f"ending_{q:x}", f"EXE/END.BIN SEQ@{q:#x}", end[q:q + r[0]],
                                end[v:v + hs], body))
            q = end.find(b"pQES", q + 4, stop)
    return out


def sep_split(d: bytes, o: int) -> list[bytes]:
    """Split the SEP (multi-sequence, "pPES") at d[o:] into standalone SEQp files."""
    subs: list[bytes] = []
    p = o + 6
    while p + 13 <= len(d):
        sid = struct.unpack_from(">H", d, p)[0]
        size = int.from_bytes(d[p + 9:p + 13], "big")
        if sid != len(subs) or not 0 < size <= len(d) - p - 13:
            break
        subs.append(b"pQES\0\0\0\1" + d[p + 2:p + 9] + d[p + 13:p + 13 + size])
        p += 13 + size
    return subs


def battle_songs(im: disc.Image, iso: dict) -> list[Song]:
    """SEP music in the battle files: battle (BF), negotiation (PS) and the
    pieces of 3 s or more in the other banks. Each sector-aligned entry opens with
    pointers (RAM or relative) to its sample body, VAB header, SEP and, in some, end."""
    out: list[Song] = []
    for path, prefix, min_s in (("B/BF.BIN", "battle", 1), ("B/PS.BIN", "talk", 1),
                                ("B/DD.BIN", "dd", 3), ("B/DS.BIN", "ds", 3), ("B/MS.BIN", "ms", 3),
                                ("B/PD.BIN", "pd", 3), ("B/SS.BIN", "ss", 3)):
        r = iso[path]
        data = b"".join(im.user(r.lba + i) for i in range(r.size // 2048))
        banks: list[bytes] = []
        for o in range(0, len(data) - 16, 2048):
            words = struct.unpack_from("<4I", data, o)
            base = 0 if words[0] < 0x40 else words[0] & ~0xFF
            vb, vh, seq, end = (w - base for w in words)
            if not (0 < vb < vh < seq < len(data) - o - 16):
                continue
            if data[o + vh:o + vh + 4] != b"pBAV" or data[o + seq:o + seq + 4] != b"pPES":
                continue
            if not seq < end <= len(data) - o:   # three-pointer entry: runs to the SEP's last part
                end = min(seq + 0x20000, len(data) - o)
            bank = data[o + vb:o + seq] + b"".join(sep_split(data[o:o + end], seq))
            if bank in banks:
                continue
            banks.append(bank)
            hs, bs = vab_sizes(data[o + vh:o + seq])
            for i, sub in enumerate(sep_split(data[o:o + end], seq)):
                ext = seq_extent(sub, 0)
                if ext is None or (ext[2] < min_s and (min_s > 1 or ext[1] < 20)):
                    continue
                out.append(Song(f"{prefix}_{len(banks) - 1:02d}_{i}", f"{path} +{o:#x} seq {i}",
                                sub, data[o + vh:o + vh + hs], data[o + vb:o + vb + bs]))
    return out


def dedupe(songs: list[Song]) -> list[Song]:
    """Merge songs with byte-identical SEQ + VAB header + body (the game stores
    the same music in several places); aliases keep the other names."""
    seen: dict[bytes, Song] = {}
    out = []
    for s in songs:
        key = hashlib.sha1(s.seq + b"|" + s.vab_hdr + b"|" + s.vab_body).digest()
        if key in seen:
            seen[key].aliases.append(s.name)
        else:
            seen[key] = s
            out.append(s)
    return out


def load_songs(im: disc.Image) -> tuple[bytes, list[Song]]:
    iso = im.iso()
    exe = im.read_iso_file(iso[im.executable()] if isinstance(im.executable(), str)
                           and im.executable() in iso else iso["SLPS_005.00"])
    bgm = im.read_iso_file(iso["ADV/BGM.BIN"])
    bvb = im.read_iso_file(iso["ADV/BVB.BIN"])
    songs = adv_bgm_songs(bgm, bvb)
    songs += dungeon_songs(im, iso)
    songs += dungeon_cue_songs(im, iso)
    songs += adv_bgm_se_songs(bgm, bvb)
    songs += adv_se_songs(im, iso)
    songs += other_songs(im, iso)
    songs += battle_songs(im, iso)
    return exe, dedupe(songs)


# ---------------------------------------------------------------- PSF ----

def psf(exe: bytes, tags: bytes = b"") -> bytes:
    comp = zlib.compress(exe, 9)
    return (b"PSF\x01" + struct.pack("<III", 0, len(comp), zlib.crc32(comp) & 0xFFFFFFFF)
            + comp + (b"[TAG]" + tags if tags else b""))


def mkexe(addr: int, data: bytes, pc: int = 0, gp: int = 0, sp: int = 0) -> bytes:
    h = bytearray(0x800)
    h[:8] = b"PS-X EXE"
    struct.pack_into("<IIIIII", h, 0x10, pc, gp, addr, len(data), 0, 0)
    struct.pack_into("<II", h, 0x30, sp, 0)
    return bytes(h) + data


GAME_TITLE = "Megami Ibunroku Persona"
LIB_NAME = "megami_ibunroku_persona.psflib"
GAME_GP = 0x80055BF4
STUB_ADDR = 0x801B0000   # above the largest sample body, below the libsnd table (0x801f0000)


def read_cfg(path: Path = CFG) -> dict[str, int]:
    cfg: dict[str, int] = {}
    for ln in path.read_text().splitlines():
        ln = ln.split("#", 1)[0].split()
        if len(ln) == 2:
            cfg[ln[0]] = int(ln[1], 16)
        elif len(ln) == 1:
            cfg[ln[0]] = 1
    return cfg


def stub_asm(c: dict[str, int]) -> str:
    """PSF entry stub: the same call sequence as psxdrv's libsnd mode
    (tools/psxdrv.c play_song_ss), then idle; the game's own libsnd tick
    runs from the VBlank interrupt like in the game."""
    L = [
        "    lui sp, 0x8020", "    addiu sp, sp, -0x100", "    move fp, sp",
        f"    lui gp, {GAME_GP >> 16:#x}", f"    ori gp, gp, {GAME_GP & 0xFFFF:#x}",
        "    lui s7, 0x8010", "    ori s7, s7, 0x200",
    ]
    L += ["    move a0, zero", "    move a1, zero", "    move a2, zero"]
    L += [f"    jal {c['ss_pre']:#x}", "    nop"]
    L += ["    move a0, zero", f"    jal {c['ss_init']:#x}", "    nop"]
    L += [f"    lui a0, {c['ss_table_addr'] >> 16:#x}", f"    ori a0, a0, {c['ss_table_addr'] & 0xFFFF:#x}",
          f"    ori a1, zero, {c['ss_smax']:#x}", f"    ori a2, zero, {c['ss_tmax']:#x}",
          f"    jal {c['ss_settable']:#x}", "    nop"]
    L += [f"    ori a0, zero, {c['ss_tick_mode']:#x}", f"    jal {c['ss_tickmode']:#x}", "    nop"]
    if c.get("ss_flag_on"):
        L += ["    move a0, zero", f"    jal {c['ss_flag_on']:#x}", "    nop"]
    L += ["    move a0, zero", f"    jal {c['ss_start']:#x}", "    nop"]
    L += ["    ori a0, zero, 0x7f", "    ori a1, zero, 0x7f", f"    jal {c['ss_mvol']:#x}", "    nop"]
    L += [f"    ori a0, zero, {c['ss_rev_type_val']:#x}", f"    jal {c['ss_rev_type']:#x}", "    nop"]
    L += [f"    ori a0, zero, {c['ss_rev_depth_val']:#x}", f"    ori a1, zero, {c['ss_rev_depth_val']:#x}",
          f"    jal {c['ss_rev_depth']:#x}", "    nop"]
    L += ["    move a0, zero", f"    jal {c['ss_rev_on']:#x}", "    nop"]
    # vid = (s16) SsVabOpenHead(params.hdr, -1)
    L += ["    lw a0, 0(s7)", "    addiu a1, zero, -1", "    nop", f"    jal {c['ss_vab_open']:#x}", "    nop",
          "    sll v0, v0, 16", "    sra s1, v0, 16"]
    L += ["    lw a0, 4(s7)", "    move a1, s1", "    nop", f"    jal {c['ss_vab_trans']:#x}", "    nop"]
    L += ["    ori a0, zero, 1", f"    jal {c['ss_vab_wait']:#x}", "    nop"]
    L += ["    lw a0, 8(s7)", "    move a1, s1", "    nop", f"    jal {c['ss_seq_open']:#x}", "    nop",
          "    sll v0, v0, 16", "    sra s2, v0, 16"]
    L += ["    move a0, s2", "    lw a1, 0x14(s7)", "    lw a2, 0x14(s7)", "    nop",
          f"    jal {c['ss_seq_vol']:#x}", "    nop"]
    L += ["    move a0, s2", "    lw a1, 0xc(s7)", "    lw a2, 0x10(s7)", "    nop",
          f"    jal {c['ss_seq_play']:#x}", "    nop"]
    L += ["idle:", "    j idle", "    nop"]
    return "\n".join(L) + "\n"


def build_stub() -> bytes:
    import asm_stub
    return asm_stub.assemble(stub_asm(read_cfg(CFG)), STUB_ADDR)


def tag_bytes(tags: dict[str, str]) -> bytes:
    return "".join(f"{k}={v}\n" for k, v in tags.items()).encode("utf-8")


def lib_psf(exe: bytes) -> bytes:
    """psflib: game text + player stub at STUB_ADDR; pc0 = stub."""
    taddr, tsize = struct.unpack_from("<2I", exe, 0x18)
    body = bytearray(STUB_ADDR - taddr)
    body[:tsize] = exe[0x800:0x800 + tsize]
    stub = build_stub()
    body += stub
    return psf(mkexe(taddr, bytes(body), pc=STUB_ADDR, gp=GAME_GP, sp=0x801FFF00),
               tag_bytes({"game": GAME_TITLE, "psfby": "persona-2-music rip"}))


def mini_psf(s: Song, tags: dict[str, str] | None = None) -> bytes:
    """minipsf: params + VAB header + SEQ + sample body superimposed at 0x80100200."""
    assert len(s.vab_hdr) <= SEQ_ADDR - HDR_ADDR and len(s.seq) <= BODY_ADDR - SEQ_ADDR
    buf = bytearray(BODY_ADDR - PARAM_ADDR + len(s.vab_body))
    struct.pack_into("<IIIIII", buf, 0, HDR_ADDR, BODY_ADDR, SEQ_ADDR,
                     s.play_mode, s.l_count, s.volume)
    buf[HDR_ADDR - PARAM_ADDR:HDR_ADDR - PARAM_ADDR + len(s.vab_hdr)] = s.vab_hdr
    buf[SEQ_ADDR - PARAM_ADDR:SEQ_ADDR - PARAM_ADDR + len(s.seq)] = s.seq
    buf[BODY_ADDR - PARAM_ADDR:] = s.vab_body
    t = {"_lib": LIB_NAME, "game": GAME_TITLE, **(tags or {})}
    return psf(mkexe(PARAM_ADDR, bytes(buf), pc=PARAM_ADDR, gp=GAME_GP), tag_bytes(t))


# ------------------------------------------------------------- render ----

def rms16(wav: Path) -> float:
    import array
    import wave
    with wave.open(str(wav)) as w:
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
    return (sum(x * x for x in a) / len(a)) ** 0.5 if a else 0.0


def safe(name: str) -> str:
    return " ".join(name.replace("/", "-").replace("\\", "-").split())


def load_names(out: Path) -> dict[str, str]:
    """id -> OST display name, from <out>/names.tsv rows marked "sure"."""
    f = out / "names.tsv"
    names: dict[str, str] = {}
    if f.exists():
        for ln in f.read_text(encoding="utf-8").splitlines()[1:]:
            c = ln.split("\t")
            if len(c) >= 5 and c[4] == "sure":
                names[c[0]] = c[1]
    return names


def stem(name: str, names: dict[str, str]) -> str:
    return f"{safe(names[name])} ({name})" if name in names else name


def load_prev(out: Path) -> dict[str, dict]:
    f = out / "songlist.tsv"
    prev: dict[str, dict] = {}
    if f.exists():
        lines = f.read_text(encoding="utf-8").splitlines()
        cols = lines[0].split("\t")
        for ln in lines[1:]:
            r = dict(zip(cols, ln.split("\t")))
            prev[r["name"]] = r
    return prev


def render(s: Song, out: Path, tmp: Path, lib: Path, redo: bool, extra: list[str],
           names: dict[str, str], prev: dict[str, dict]) -> dict:
    st = stem(s.name, names)
    flac = out / "flac" / f"{st}.flac"
    rec = {"name": s.name, "title": names.get(s.name, ""), "source": s.source,
           "aliases": ",".join(s.aliases)}
    for old in (out / "flac").glob(f"*({s.name}).flac"):   # renamed since last run
        if old != flac and not flac.exists():
            old.rename(flac)
    if (out / "flac" / f"{s.name}.flac").exists() and not flac.exists():
        (out / "flac" / f"{s.name}.flac").rename(flac)
    # songs with fallback banks are always re-rendered: that is what picks the bank the PSF must carry
    if flac.exists() and not redo and s.name in prev and not s.alt_banks:
        rec.update({k: prev[s.name].get(k, "") for k in ("length_s", "fade_s", "loop_jumps", "ended", "rms")})
        rec["status"] = "ok"
    else:
        mini = tmp / f"{s.name}.minipsf"
        wav = tmp / f"{s.name}.wav"
        info = tmp / f"{s.name}.tsv"
        rms = 0.0
        for hdr, body in [(s.vab_hdr, s.vab_body)] + list(s.alt_banks):
            s.vab_hdr, s.vab_body = hdr, body
            mini.write_bytes(mini_psf(s))
            r = subprocess.run([str(PSXDRV), str(lib), str(mini), str(wav), "--cfg", str(CFG),
                                "--info", str(info), *extra], capture_output=True, text=True)
            if r.returncode != 0 or not wav.exists():
                rec["status"] = "FAIL " + " ".join(r.stderr.strip().splitlines()[-1:])
                return rec
            rms = rms16(wav)
            if rms >= 30:
                break
        kv = dict(ln.split("\t") for ln in info.read_text().splitlines() if "\t" in ln)
        rec.update(length_s=kv.get("length_s", ""), fade_s=kv.get("fade_s", ""),
                   loop_jumps=kv.get("loop_jumps", ""), ended=kv.get("ended", ""), rms=f"{rms:.0f}")
        if rms < 30:       # SE/other-bank sequence: nothing audible with any candidate VAB
            rec["status"] = "silent"
            wav.unlink()
            return rec
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(wav), "-c:a", "flac", str(flac)],
                       check=True)
        wav.unlink()
        rec["status"] = "ok"
    # playable PSF: length = rendered length without the fade
    total, fade = float(rec["length_s"]), float(rec.get("fade_s") or 0)
    tags = {"title": names.get(s.name, s.name), "length": str(round((total - fade) * 1000)),
            "fade": str(round(fade * 1000)), "psfby": "persona-2-music rip"}
    (out / "psf" / f"{st}.minipsf").write_bytes(mini_psf(s, tags))
    for old in list((out / "psf").glob(f"*({s.name}).minipsf")) + [out / "psf" / f"{s.name}.minipsf"]:
        if old.name != f"{st}.minipsf" and old.exists():
            old.unlink()
    rec["flac"] = f"flac/{st}.flac"
    rec["psf"] = f"psf/{st}.minipsf"
    return rec


def main() -> None:
    ap = argparse.ArgumentParser(description="Persona 1 BGM ripper (see module docstring)")
    ap.add_argument("cmd", choices=["list", "render"])
    ap.add_argument("out", nargs="?", help="output directory (render)")
    ap.add_argument("--disc", default="auto", help="disc image (default: auto-detect, see find_discs.py)")
    ap.add_argument("--discs", action="append", default=[], help="directory to search for disc images")
    ap.add_argument("--only", nargs="*", default=[])
    ap.add_argument("--redo", action="store_true")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--psxdrv-args", default="")
    a = ap.parse_args()
    import find_discs
    im = disc.Image(str(find_discs.resolve("p1", a.disc, a.discs)))
    exe, songs = load_songs(im)
    if hashlib.sha1(exe).hexdigest().startswith(REV1_EXE_SHA1):
        globals()["CFG"], globals()["GAME_GP"] = CFG_REV1, GP_REV1
        print("Rev 1 build: using p1_rev1_drv.cfg", file=sys.stderr)
    if a.only:
        songs = [s for s in songs if s.name in a.only]
    if a.cmd == "list":
        for s in songs:
            print(f"{s.name}\t{s.source}\tseq={len(s.seq)}\thdr={len(s.vab_hdr)}\tbody={len(s.vab_body)}"
                  f"\taliases={','.join(s.aliases)}")
        return
    if not a.out:
        ap.error("render needs an output directory")
    out = Path(a.out)
    (out / "flac").mkdir(parents=True, exist_ok=True)
    (out / "psf").mkdir(exist_ok=True)
    names, prev = load_names(out), load_prev(out)
    extra = a.psxdrv_args.split()
    cols = ["name", "title", "status", "length_s", "fade_s", "loop_jumps", "ended", "rms",
            "source", "aliases", "flac", "psf"]
    with tempfile.TemporaryDirectory(prefix="p1rip-") as td:
        tmp = Path(td)
        lib = tmp / "lib.psf"
        lib.write_bytes(lib_psf(exe))
        (out / "psf" / LIB_NAME).write_bytes(lib.read_bytes())
        with ThreadPoolExecutor(a.jobs) as ex:
            recs = list(ex.map(lambda s: render(s, out, tmp, lib, a.redo, extra, names, prev), songs))
    for r in recs:
        print(f"{r['name']}\t{r['status']}\t{r.get('length_s', '')}", flush=True)
    if not a.only:
        with open(out / "songlist.tsv", "w", encoding="utf-8") as f:
            f.write("\t".join(cols) + "\n")
            for r in recs:
                f.write("\t".join(str(r.get(c, "")) for c in cols) + "\n")


if __name__ == "__main__":
    main()
