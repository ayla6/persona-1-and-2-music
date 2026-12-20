# Persona 2: Innocent Sin Demo (SLPS-019.23) — sound

Same engine/formats as Innocent Sin — see `../is/FORMAT.md`.
Two dumps of this demo were provided and are the same disc content
(verified: identical user-data SHA-256 over all sectors):
`Persona 2 - Tsumi - Innocent Sin (Japan) (Demo).bin` and
`Persona 2 - Tsumi (Demo) (J) [SLPS-01923].bin.ecm` (ECM-decoded by
`tools/ecm_decode.py`; differences are only ECC/EDC bytes and the
4 streamed files' bodies). Extraction was done once, from the .bin.

953 FILEPOS files, 125 BGM sids (mostly IS retail content, but NOT a
pure subset):
- 128/157 BGM entries share their exact (seq, bank) pair with an IS
  retail BGM entry (sid numbering shifted in places).
- 19 sids use demo-only sequence revisions absent from IS retail
  anywhere: 0x1040, 0x10e0, 0x1120, 0x1140, 0x1801, 0x1802, 0x3003,
  0x3005, 0x302c, 0x303e, 0x303f, 0x3060, 0x3061, 0x3062, 0x306a,
  0x306f, 0x3072, 0x3075, 0x307a (earlier arrangements; e.g. demo
  0x1801/0x1802 are longer than retail and identical to each other).
- A few banks are demo-only; sids 0x100e-0x1011, 0x3027, 0x3028,
  0x3053, 0x3057-0x305c exist only in the demo's numbering.
- Placeholder range: demo sids 0x11a0-0x1400 and 0x4000 point at the
  sid 0x1000 (`d00_snd`) sequence/bank — aliases for tracks not in
  the demo; their FLAC renders duplicate sid 0x1000's song.
See `../duplicates.tsv` (exclusivity there is vs all five discs,
so demo+demo01923-shared content counts as shared).
Driver entry points (matched from IS, full-length pattern matches):

| function | Demo address | IS address |
|---|---|---|
| Atlus sound init | 0x80023138 | 0x80024ef0 |
| SsSeqOpen | 0x8002fd7c | 0x80031e84 |
| SsSeqPlay | 0x800321dc | 0x800342e4 |
| SsVabOpenHeadWT | 0x8003988c | 0x8003b894 |
| SsVabTransBlock | 0x8003a05c | 0x8003c064 |
| transfer complete | 0x8003a3cc | 0x8003c3d4 |
| SsSetTickMode(0) stop | 0x80032b6c | 0x80034c34 |
| libseq tick dispatcher | 0x80032bd8 | 0x80034ca0 |
| SsSetReverbDepth | 0x8003514c (args 64,64) | 0x80037224 |
| game gp (crt0) | 0x8006f420 | 0x800780c0 |
| simple play(sid) / per-frame callback | 0x800237a0 / 0x8002324c | 0x800255a8 / 0x80025004 |
| SsSeqSetVol | 0x800340bc | 0x80036184 |
| container slots / state / groups / seq table | 0x80063a2c / 0x800760e0 / 0x800760f0 / 0x800762f0 | 0x8006d6d8 / 0x80080970 / 0x80080980 / 0x80080be0 |

Deliverables: `psf/` (125 minipsf + is_demo.psflib, stub from
`tools/stub_isdemo.asm`; plays through the game wrapper like the IS
stub), `samples/` (88 unique banks), `flac/` (125 songs, 2 loops +
10 s fade, rendered by running this disc's driver via
`tools/psxdrv.c` + `tools/isdemo_drv.cfg`; lengths in
`drv_info.tsv`). Cross-disc duplicate FLACs are deduplicated in
favour of IS/EP (see `tools/dedup_flac.py`); this disc uniquely
keeps its 20 demo-only-sequence songs here. Movie audio
is intentionally not extracted. F0889 is the voice stream
(8 channels, skipped as a movie; see IS F0000 handling in
../is/FORMAT.md).
