# Eternal Punishment (SLPS-02785) sound formats

Same container / SEQ / VAB formats as Innocent Sin — see
`../is/FORMAT.md` for the full format description. This file lists only
the EP-specific deltas: driver addresses, file layout, and song list.

## Disc layout

- SLPS_027.85 at 0x80010000 (t_size 0x1ba000). RAM = file offset + 0x8000F800.
- FILEPOS.DAT lists 881 files. Reader: `tools/disc.py` (same code).
- Chain files use the same entry format with two freedoms (already in
  the proven container parser): section byte past 0x10, and marker
  entries (03 ff 00 00 08...) between groups. EP event files carry
  2 sound entries each; battle events are F0792/F0793.

## Main music banks

- **F0051** (789 containers, group 0xfe): main bank, sids 0x3000... plus
  0x1000/0x4000 ranges. This is the EP equivalent of IS F0171.
- **F0052** (48 containers `d00_snd...`): dungeon BGM, arrays of
  sid ranges 0x1000-0x15e0 (with +0/+1/+2/+3 variants, subtype 1-2).
- **F0799** battle BGM (bgm00/bgm01, sids 0x2000/0x2001...).
- Event files also carry copies named `eXXXXbgm`/`mXXXXbgm`
  (group 0xfd) of the same BGM entries — duplicates, deduped by sid.

Song definition (same rule as IS): entries with group_slot == 0,
excluding effe_snd (sid 0x3f00), deduped by sid, canonical copy preferred
from F0051/F0052/F0799. **EP: 197 sids**
(0x1000-0x15e0 dungeon range incl. variants, 0x2000 battle,
0x3000 main bank (98 sids), 0x4000 x3). Group-0x3000 sid copies in
event files are byte-identical except F0053 `test_sub` (group 0xff,
reuses sid 0x3000 with different data — ignored, canonical is F0051).

## EP pack file F0851 (checked: no BGM)

F0851 (18 MB) is a raw pack of standalone SEQ/VAB records for event/battle
SEs (slot offsets table recorded in F0846/F0848 per repo docs).
1092 SEQp blocks were extracted and parsed; the longest non-chain
sequence is 7.9 s with 1 note. No BGM lives there — all EP BGM is in
chain containers (F0051/F0052/F0799/events).

EP voices are mostly F0865 (XA stream, 207 clips per repo docs) and SPU
voice banks (F0850 `plyse1xx`, F0833, F0864 contact talk, F0051/F0851
SEs). BGM is chain-container only, except for XA music in F0865
(8 stereo 37.8 kHz channels, 3016-3822 sectors each): channels 5
(185.3 s, Persona Mambo) and 7 (203.8 s) are continuous music with no
silences; channels 0-4 are voice (many silence-separated clips).
Delivered as `ep/flac/xa_ch5_channel.flac`, `xa_ch7_channel.flac`
(44.1 kHz) with raw sector streams in `ep/xa/`. Channel 6 is mostly
voice/speech, but its tail is Persona Rock: waveform-aligned to the
OST track, the song starts at 130.555 s in the channel; the delivered
extract `ep/flac/xa_ch6_persona_rock.flac` is trimmed to 131.255 s
(past the intro moan) through the channel end (43.4 s), with raw
sectors in `ep/xa/xa_ch6_persona_rock.xa`. (An earlier note here,
based on the translation repo's doc, wrongly called the whole stream
voice.)

## Driver entry points (EP, matched to IS by masked pattern matching)

| function | EP address | IS address |
|---|---|---|
| Atlus sound init | 0x800278e0 | 0x80024ef0 |
| SsInit (Sony) | 0x80037f20 | 0x80031b04 |
| SsSeqOpen | 0x800382a0 | 0x80031e84 |
| SsSeqPlay(seq,mode,arg) | 0x8003a700 | 0x800342e4 |
| play-by-sid wrapper | 0x80027d9c | 0x800253a0 |
| simple play(sid) | 0x80027fa4 | 0x800255a8 |
| SsVabOpenHeadWT wrapper | 0x80041f90 | 0x8003b894 |
| SsVabTransBlock | 0x800423f0 | 0x8003c064 |
| transfer complete wait | 0x80042760 | 0x8003c3d4 |
| SsSetTickMode(0) stop | 0x8003b050 | 0x80034c34 |
| libseq tick dispatcher | 0x8003b0bc | 0x80034ca0 |
| per-frame group callback | 0x80027a00 | 0x80025004 |
| SsSeqSetVol | 0x8003c5a0 | 0x80036184 |
| container slots (21 × 24 B) | 0x80072a54 | 0x8006d6d8 (14) |
| slot state bytes | 0x80085d40 | 0x80080970 |
| BGM group slots (12 × 20 B) | 0x80085d58 | 0x80080980 |
| seq pointer table | 0x80085fd8 | 0x80080be0 |
| game gp (crt0, pc0 0x80042890) | 0x8007c970 | 0x800780c0 |
| SEQ check string xref | 0x8003a4b0 | 0x80034094 |

The EP PSF stub (`tools/stub_ep.asm`) is the IS stub with these
addresses and gp (21 slots — pass `--nslots 21` to build_psf.py);
it registers the container and plays through the game wrapper
(0x80027fa4), like the IS stub. Verified in DuckStation with a
combined test EXE (sid 0x2000 from F0799: 12 voices active after
120 frames) for the original stub design; the current class of stub
was re-verified as described in `../is/FORMAT.md`.

## PSF / samples / FLAC layout (both games)

- `ep/psf/eternal_punishment.psflib` + 197 `.minipsf` (one per sid).
- `ep/samples/<bank>/sample_NNN.wav` + `<bank>.tsv` (125 unique banks
  deduped by hash from 151 canonical containers).
- `ep/flac/<sid>_<name>.flac`: 2 loops + 10 s fade (or natural end),
  44.1 kHz, rendered by running the EP driver itself
  (`tools/psxdrv.c`, addresses in `tools/ep_drv.cfg`; see
  `../is/FORMAT.md`). Lengths in `ep/drv_info.tsv`.

## Movie audio (vocal songs)

EP streamed files F0866-F0880 are movies (MDEC video + XA stereo audio
on channel 1, submode 0x64 audio sectors). Their audio is extracted to
`ep/flac/F0866.flac` … `F0880.flac` by `tools/extract_movies.py`
(index: `ep/movies.tsv`), like the other games.
F0865 (207 clips per repo docs) was checked per channel: channels 0-4
are dense dialogue with phrase pauses throughout. Channel 6 is voice
until 130.555 s, where Persona Rock starts (see above) — waveform
alignment holds to 0.5 ms over the first 30 s against the OST track.
