# Persona (PS1) soundtrack rip — Persona 1, Innocent Sin + Eternal Punishment

Work area for ripping the sequenced BGM of the Japanese PS1 games
(Persona 2 IS/EP, and Persona 1 — `p1/`).
The translation repo at `/home/ayla/Projects/persona-2-translation` is
read-only reference; `data/` here is a symlink to its disc images.
Nothing is written to the repo.

## Quick start

    python3 tools/rip_all.py --discs /folder/with/your/dumps [--p1-ost /path/to/P1/OST]

finds the disc images by their boot executable (`tools/find_discs.py`; any
folder layout or file name works, or give `--disc p1=/path/x.bin`, set
`PERSONA_DISC_P1`, or list paths in `discs.json`), builds `tools/psxdrv` and
extracts the Persona 1 soundtrack (FLAC + PSF), the XA music and every
game's movie soundtrack. The Persona 2 BGM sets are produced by the
individual tools below.

## Layout

- `is/` — Innocent Sin (SLPS-02100, Japan Rev 1)
  - `psf/` — `innocent_sin.psflib` + 141 `.minipsf` (one per BGM sid)
  - `samples/` — per-bank decoded sample WAVs + TSVs (108 unique banks)
  - `flac/` — 141 rendered tracks (2 loops + 10 s fade) + 3 XA music clips
    (44.1 kHz FLAC; original XA sector streams in `xa/`)
  - Movie soundtracks: the `Fxxxx.flac` files in `flac/` (index: `movies.tsv`).
  - `songlist.tsv` — sid → dungeon/event/battle hint, OST match, duration, files
  - `effects_flac/` + `effects.tsv` — every non-BGM entry (field_a != 0, plus
    effe_snd sid 0x3f00) rendered once per unique SEQ+bank+group+volume;
    see `tools/extract_effects.py`
  - `FORMAT.md` — container/SEQ/VAB/driver formats and addresses
- `ep/` — Eternal Punishment (SLPS-02785, Japan), same structure
  (197 sids, 125 unique banks). See `ep/FORMAT.md` for EP deltas.
- `p1/` — Megami Ibunroku Persona (SLPS-00500): stock Sony libsnd, so
  `tools/p1_rip.py` builds per-song (SEQ + VAB header + sample body)
  inputs from `ADV/BGM.BIN`+`BVB.BIN`, the dungeon `S.BIN`/`.VB` pairs,
  the map/casino/name-entry/ending containers and renders them with
  `psxdrv --cfg p1_drv.cfg` (libsnd mode). `flac/` (104 unique songs),
  `psf/` (`megami_ibunroku_persona.psflib` + 104 `.minipsf`, each checked
  by playing it through its real PSF stub), `songlist.tsv`, `names.tsv`
  (titles from the official soundtrack; only confident matches are used
  in file names), `FORMAT.md`; movie audio in `flac/` (index `movies.tsv`).
  Both pressings supported (Rev 1 uses `tools/p1_rev1_drv.cfg`).
- `sumaru-tv/` — Sumaru TV Special Preview Disc (SLPS-028.26):
  same BGM set as IS (141 sids, byte-identical seq/bank triples) +
  preview movies. Its only exclusives are 5 SE container bundles.
  See its FORMAT.md.
- `is-demo/` — Innocent Sin Demo (SLPS-019.23; two dumps, same disc):
  125 sids, mostly IS content but with 19 demo-only sequence
  revisions and a placeholder sid range. See its FORMAT.md.

FLACs are deduplicated across discs by identical SEQ+bank
(priority IS > EP > IS Demo > Sumaru TV): each distinct song exists
as audio exactly once, in the highest-priority disc's `flac/`; every
other disc's copy is a same-stem `.txt` pointer to it (so the tree
transfers at the deduplicated size). Alias sids within the canonical
disc are merged into one multi-name file, e.g. `Seven Sisters High
School A (1000_1000 14e0_14e0 5fff_snd_view).flac`; demo-only-sequence
songs in `is-demo/flac/` carry a `(beta variant)` marker
(`tools/dedup_flac.py`). PSF sets and sample banks are kept complete
per disc.
- `duplicates.tsv` — cross-disc duplicate index (file/container/seq/bank
  hashes across IS, EP, Sumaru, both demos; exclusive flags per disc).
  `EXCLUSIVES.md` — readable summary of the same data at BGM level
  (demo-only sequence revisions, placeholder aliases, per-disc counts).
- `tools/` — extractor/builder/renderer scripts (paths as arguments):
  - `disc.py` — MODE2/2352 + FILEPOS reader (vendored, standalone)
  - `inventory.py`, `probe_sound.py` — disc/file inventory
  - `parse_container.py`, `parse_seq.py`, `parse_vab.py`, `adpcm.py` — formats
  - `list_bgm.py` — BGM sid list (field_a==0 rule)
  - `extract_effects.py` — all non-BGM entries as FLACs (driver groups via
    `psxdrv --field-a`), deduped by SEQ+bank+field_a+field_b, to
    `<game>/effects_flac/` with index `<game>/effects.tsv`
  - `build_psf.py` + `stub_*.asm` (assemble with `asm_stub.py`) — PSF sets
  - `extract_samples.py` — sample WAVs + TSVs
  - `rename_ost.py` — renames song files to `<OST name> (<sid>_<name>)`
    (OST names propagated across discs by SEQ hash; writes
    `<game>/names.tsv` used for PSF title tags/filenames)
  - `dedup_flac.py` — removes duplicate FLACs (identical SEQ+bank),
    keeping IS > EP > IS Demo > Sumaru TV; non-canonical copies become
    same-stem `.txt` pointers, intra-disc aliases merge into one
    multi-name file, demo-only sequences get a `(beta variant)` marker
  - `tag_files.py` — metadata of every FLAC and PSF (title, composer from
    `p1/credits.tsv`, album, year, track, source on the disc). Every ripper runs
    it when it finishes. PSF times are seconds with one decimal
  - `p1_rip.py` + `p1_drv.cfg` — Persona 1 song finder, renderer and PSF
    builder (libsnd mode of `psxdrv`; see `p1/FORMAT.md`);
    `identify_p1.py` (OST titles), `verify_p1_psf.py` (plays every PSF)
  - `find_discs.py`, `rip_all.py` — disc discovery and the one-command run
  - `psxdrv.c` + `render_drv.py` — FLAC renderer: runs the game's own
    driver code headless (R3000 interpreter + SPU core) and renders
    2 loops + 10 s fade (or to natural end); per-game addresses in
    `*_drv.cfg`, measured lengths in `<game>/drv_info.tsv`
  - `render_flac.py` + `spu_render.c` — earlier Python-resolver renderer
    (superseded by psxdrv; kept for reference)
  - `songlist.py`, `check_psf.py`, `find_driver.py`, `word_scan.py`,
    `disasm_range.py`, `match_funcs.py`, `xa_decode.py`, `extract_xa.py`, `jal_scan.py`,
    `extract_movies.py` (movie soundtrack extractor)

## Song definition

BGM = container entries whose driver group slot (`field_a`) is 0,
excluding `effe_snd` (sid 0x3f00), deduplicated by sid.
IS: 141 sids. EP: 197 sids. See `songlist.tsv` per game for hints
(dungeon names for IS from the translation repo's PSP place tables;
EP dungeon indices and first event-file hints from the disc data).

## Notes / limitations

- FLACs are rendered by `tools/psxdrv.c`, which executes the game's own
  libsnd/libseq driver code on an R3000 interpreter with a register-level
  SPU (algorithms after DuckStation's GPL-3.0 SPU, commit aa955b8a), so
  voice allocation, volume/pan law, pitch bend and tempo arithmetic are
  whatever the game computes. The driver tick is the game's VBlank
  interrupt at NTSC 59.826 Hz (the games run ~0.3% slower than nominal
  tempo). Validated against a real-game capture of IS 0x3045: waveform
  correlation 0.87 over 60 s (0.95–0.999 in most 1 s windows), level
  within 0.2 dB; residual is sub-ms note-onset timing inside a tick
  (CPU-cost constants `--cpi 7 --io-cost 24` fitted to that capture).
- PSF stub registers the container in the game's slot table, starts the
  song through the game play-by-sid wrapper (sequence volume from the
  entry's `field_b`, as in the game), then ticks libseq manually once
  per GPU VBlank plus the per-frame group callback (the timer IRQ from
  the game sound init does not fire in the stub environment). PSF
  length/fade tags are measured from the driver render
  (`<game>/drv_info.tsv`).
- XA music clips: Innocent Sin (F0000 channels 5/6/7 long clips) and
  Eternal Punishment (F0865 channels 5 and 7, each one continuous
  stereo stream; the other six channels are voice). Original XA audio
  (raw sector stream, `.xa`) is kept in `<game>/xa/` alongside the
  44.1 kHz FLAC renders in `<game>/flac/` (`tools/extract_xa.py is|ep`;
  its `--inspect` mode decodes every channel of a stream for checking).
  Movie audio of every game is extracted to `<game>/flac/` by
  `tools/extract_movies.py <disc.bin> <game>/flac` (FLAC per movie plus
  `<game>/movies.tsv`; Persona 1 reads the `.STR` files, the Persona 2 discs
  every streamed FILEPOS file except the XA voice/music banks).
- Proof against the real games: boot a disc in DuckStation to the
  title screen (BGM playing) and capture media — that recording can
  be correlated (onset alignment, spectrum) against the matching
  FLAC/PSF render. (Capture fails on bare EXE tests with no video
  output, which is why earlier verification used SPU voice-state
  reads instead.)

## License

Code in `tools/` is licensed under the GNU General Public License
v3.0 or later (see `LICENSE`). The SPU renderer (`tools/spu_render.c`,
`tools/gauss_table.h`) follows DuckStation's GPL-3.0 SPU algorithms
(commit aa955b8a, dual-licensed) and psxspx hardware documentation;
`psxdrv.c`'s noise generator follows Mednafen's (GPL-2.0-or-later).
Generated data (PSF sets, samples, FLACs) is not covered by the GPL,
but is copyrighted game data — distribute only where lawful.
