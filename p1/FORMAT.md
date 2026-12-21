# Persona 1 (Megami Ibunroku Persona, SLPS-00500) sound formats

Reverse-engineered from the disc and the executable. Integers are
little-endian unless noted. Unlike Persona 2, the game uses *stock Sony
libsnd* (SEQp sequences + VAB banks) with no Atlus wrapper layer, and a
plain ISO 9660 file system (no FILEPOS.DAT).

Tool: `tools/p1_rip.py render p1` (disc found automatically, see
`tools/find_discs.py`; both pressings supported). It builds a `(lib, mini)` PSF pair per
song and renders it with `tools/psxdrv` in its libsnd mode
(`tools/p1_drv.cfg`, or `p1_rev1_drv.cfg` for Rev 1), i.e. the game's own libsnd code runs on an emulated
R3000 + SPU. Output: `flac/`, `psf/`, `songlist.tsv` (name, title, status,
length, fade, loop jumps, source, aliases, flac, psf) and `names.tsv`.
Both pressings work: the Rev 1 build uses `tools/p1_rev1_drv.cfg`
(derived by call-site matching; gp `0x80055bd0`) — its renders are
bit-identical to the original pressing's (verified on test songs).

## PSF layout

`psf/megami_ibunroku_persona.psflib` = the game text with an 80-instruction
stub at `0x801b0000` (pc0 = stub, gp `0x80055bf4`; generated from
`p1_drv.cfg` by `p1_rip.stub_asm`). The stub makes the same libsnd calls
as `psxdrv` (reset callbacks, SsInit, SsSetTableSize, SsSetTickMode,
SsStart, volume/reverb, SsVabOpenHead/TransBody, SsSeqOpen/SetVol/Play)
and then idles; the game's own libsnd tick runs from the VBlank
interrupt. Each `.minipsf` superimposes at `0x80100200`:

| address | content |
|---|---|
| `0x80100200` | params: VAB header addr, body addr, SEQ addr, play mode, loop count, volume (6 x u32) |
| `0x80101000` | VAB header |
| `0x80105000` | SEQ |
| `0x80120000` | sample body (up to 0x90000 bytes, below the stub) |

Tags: `_lib`, `game`, `title` (OST title or the id), `length`/`fade` (ms,
from the render: 2 loop passes, 10 s fade), `psfby`. Tags are
newline-separated as in the PSF spec. `tools/verify_p1_psf.py` plays each
file through the stub in `psxdrv --run-stub` and compares envelope/spectrum
with the FLAC (104/104 pass). It has not been tried in a third-party
player.

## Names

`tools/identify_p1.py` matches the official soundtrack
(`Persona: Be Your True Mind Original Soundtrack`) against the renders by
envelope correlation of the tracks + spectral correlation of the top
candidates. `names.tsv` lists "sure" matches (spectral >= 0.55 and the
runner-up 0.3 lower; used in file names) and "guess" ones (not used). Only
26 of the 104 unique songs are matched; the rest of the OST tracks are either
arranged versions, or tracks the correlation cannot separate.

## Executable

- `SLPS_005.00`: text at `0x80010000` (header `0x800`, RAM = file
  offset + `0x8000f800`), entry `0x800118b0`, gp `0x80055bf4` (set by
  crt0; the header field is 0).
- libsnd/libspu/libetc are statically linked into the main exe and
  therefore available to every overlay (ADV, DNG, S2D, BTLP, CASINO,
  NAME, OPEN `.BIN`). Entry points (main exe addresses):

| function | address | notes |
|---|---|---|
| SsInit | `0x80018c24` | |
| SsSetMVol | `0x8001b2f8` | game: 0x7f, 0x7f |
| SsSetTableSize | `0x8002093c` | `(0x801f0000, 0x20, 1)` |
| SsSetTickMode | `0x8001aee0` | arg 1 (60 Hz) |
| SsStart | `0x8001a3a4` (dungeon), `0x8001a3c4` (ADV) | |
| SsUtSetReverbType / Depth / On | `0x8001950c`, `0x8001b06c`, `0x80018e2c` | type 4, depth 0x40/0x40 |
| SsVabOpenHead | `0x8001a474` | `(header, -1)` |
| SsVabTransBody | `0x8002081c` | `(body, vab_id)` |
| SsVabTransCompleted | `0x80023b64` | |
| SsSeqOpen | `0x8002382c` | `(seq, vab_id)` |
| SsSeqSetVol | `0x80018b88` | game: `(seq, 0x7f, 0x7f)` |
| SsSeqPlay | `0x800239f8` | ADV `(seq, 1, 1)`, dungeons `(seq, 1, 0)` |
| sequencer tick | `0x80023df8` | called from the libsnd VSync/timer handler |

`psxdrv` runs `0x800250f0(0)` first (a libetc init call that installs the interrupt hook), then the
sequence above, mirroring the game's own ADV/DNG sound init.

## Music containers

All SEQs are `pQES` (SEQp, resolution 0x1e0 / 480, tempo meta events,
CC 99 = loop start/end markers). A song = one SEQ + one VAB header +
one headerless sample body (ADPCM, size = sum of the VAB's vag sizes).
VAB header size = `32 + 2048 + programs*512 + 512`.

| source | songs | layout |
|---|---|---|
| `ADV/BGM.BIN` + `ADV/BVB.BIN` | 64 (`adv_bgm_NN`) | Both start with a u16 table of 65 cumulative sector offsets. A BGM block starts with `(load addr 0x80100008, end addr)` then u32 offsets (relative to block+8): VAB A header, VAB B header, main SEQ, 3 small SE SEQs. BVB block *i* is VAB A's sample body **prefixed by an 8-byte (load, end) header** (skip it!). VAB B (shared SE bank) has its body in BVB block 63. |
| `Dxx/DxxS.BIN` + `Dxx/DxxA.VB` | 36 dungeon BGMs (`dng_xx`) | u32 offset table: entry 0 = BGM SEQ, 3..22 SE SEQs, 32..34 = three VAB headers (A/B/C). `DxxA.VB` is the headerless body of VAB 1. |
| `2D/2DSEQnn.BIN` + `2D/MAPnn_WA.VB` | overworld/map songs (`mapNN_<seq offset>`) | u32 table: entry 0 = VAB header, 1.. = SEQs (a long main SEQ and one or two shorter ones). Body in `MAPnn_WA.VB`. |
| `CD0/{B,C,D,P,S}_DATA.BIN` | casino (`casino_x_<off>`) | VAB with inline body, then SEQs. The same 6630-byte BGM SEQ is in all five files, but only the C and S banks have the instrument tones for it (B/D/P tones are single-key SE, the render is silent and dropped). |
| `NAMEDT.BIN` | name entry | VAB with inline body, then SEQs |
| `ADV/TYNSE.BIN` | TYN scene | SEQs, VAB header, body at end of file |
| `D04/TUP.BIN` + `TUP.VB` | TUP scene | SEQ + external body |
| `EXE/END.BIN` | ending | sector-aligned VAB (inline body) + SEQ pairs |

Also ripped: dungeon entry-1 SEQs (`dng_xx_e1`, >= 10 s written, with the
A bank — these are second music cues per dungeon; banks B/C are SE banks
and render silent with them), the 3 SE SEQs per ADV/BGM block
(`adv_seNN_K`, VAB B header + BVB block 63 body; two of the three are
silent with every bank), and musical ADV/SE.BIN cues (`se_NN`, >= 10
notes, body from the matching ADV/SVB.BIN block).

Not ripped: `OPEN.BIN`
and the ADVCMD overlays (only <= 0.7 s SE trigger SEQs), `Dxx/DxxM.BIN`
(no audio), dungeon S.BIN entries under 1 s and 20 notes (sub-second
SE triggers), and the <5-note SE.BIN triggers (110 of 128 SEQs are
single-note). Dungeon entries 2+ that are >= 1 s ARE ripped
(`dng_xx_eNN`, bank auto-fallback A/B/C per entry).

SEQs are found by walking the event stream (`p1_rip.seq_extent`);
anything with fewer than 60 notes or under 20 s is treated as SE
(60/20 notes for `TUP`, 20/10 s for the ending). A render whose RMS is
below 30 (a SEQ that has no matching tones in its bank, such as the map
"581-byte" ambience SEQs) is dropped.

## Battle and negotiation music (SEP)

`B/BF.BIN` (battle, `battle_NN_S`) and `B/PS.BIN` (negotiation, `talk_NN_S`)
use SEP, not SEQ: magic `pPES`, one 6-byte header, then per part
`u16 id, u16 resolution, u24 tempo, u16 rhythm, u32 size, events`
(big-endian). Each sector-aligned entry starts with four RAM pointers
(sample body, VAB header, SEP, end; base `0x80140000` for BF,
`0x80152400` for PS). Parts >= 1 s or >= 20 notes are ripped; identical
banks are taken once. `battle_00_0` is Common Battle (checked against an
in-game recording: spectral 0.98, envelope 0.87). The other B files (`DD`, `DS`, `MS`, `PD`, `SS`) use the same entry
header (pointers or relative offsets); their parts of 3 s or more are
ripped as `ds_NNN_S` / `ms_NNN_S` (the rest have none that long). The
3 s part inside `BTLP.BIN` is not ripped.

## Duplicates

Byte-identical (SEQ + VAB header + body) songs are rendered once; the
other names are listed in the `aliases` column of `songlist.tsv`
(e.g. `adv_bgm_00` = `adv_bgm_06` = `adv_bgm_62`, many dungeons that
reuse a theme).

## Render conventions

Same as the Persona 2 sets: the song plays through the real driver at
the PSX VBlank rate (59.826 Hz), looping detected from the SEQ read
pointer jumping back; 2 loop passes + 10 s fade. `songlist.tsv`
`length_s` is the rendered length, `loop_jumps` the loop passes seen.

## Movies

`tools/extract_movies.py` decodes the XA audio of the STR movies
(`STR0/`..`STR2/MV*.STR`, `ATLUS.STR`) into `p1/flac/` (index: `p1/movies.tsv`).
