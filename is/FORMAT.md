# Innocent Sin (SLPS-02100) sound formats

Reverse-engineered from the disc and the driver in the executable.
All multi-byte integers little-endian unless noted.

## Disc layout recap

- FILEPOS.DAT (ISO LBA 23): 1144 files, 8-byte `(sector, size)` entries;
  file number = index (F0000, F0001, ...). Reader: `tools/disc.py`.
- Most files are entry chains (`kind, method, section, count, size:u32, head, body`).
  **Kind 3 = sound container**, body stored verbatim.
- Exe `SLPS_021.00` at `0x80010000`; RAM = file offset + 0x8000F800.

## Sound container (kind-3 body)

Contains 1-7 SEQ sequences and 1-7 VAB banks in one entry.

```
+0x00 u32  sample_data_offset = header_len + sum(seq_sizes) + sum(vh_sizes)
+0x04 u8   group_id (0xfe = BGM banks, 0xff/0x0c/0x02/0x0d = SE/voice, ...)
+0x05 u8   n_banks (subtype: number of VAB banks)
+0x06 u16  n_entries (definition table count; may exceed nseq: aliases)
+0x08 u32  nseq (number of SEQ blocks)
+0x0c char name[8] (NUL padded, e.g. "bgm00", "3000", "plyse101")
+0x14 u32  seq_sizes[nseq]
+0x.. u32  vh_sizes[n_banks] (VAB header sizes)
+0x.. entry[n_entries] x 6 bytes: u16 sid, u8 seq_index, u8 bank,
           u8 group_slot (field_a: driver group 0 = BGM), u8 field_b (mutable in RAM)
+0x.. u16  0 terminator per bank, pad to 4 bytes
then nseq SEQ blocks (each starting "SEQp"), then n_banks VAB headers
(back to back), then one sample area per bank. Each sample area is:
u32 sample_size prefix (= VAB total_size - header_size = sum of the
bank's sample lengths), then that many bytes of ADPCM. Areas are
back to back; the body ends exactly at the last bank's ADPCM end.
(Parser bug fixed 2026-12: bank>0 offsets must skip previous banks'
4-byte prefixes too, or their samples shift by 4 bytes per bank.)
```

Validated on every kind-3 entry: IS 2931/2932 containers, 5152 sequences;
EP 2533/2534, 5009 sequences (`tools/parse_container.py`).

## SEQ block ("SEQp", Sony libseq format)

```
+0x00 char[4] 70 51 45 53 ("pQES"; u32 LE 0x53455170)
+0x04 u32      00 00 00 01 (byte7 = version, must be 1)
+0x08 u16 BE   resolution (384 or 480 ticks/quarter)
+0x0a u24 BE   tempo (microseconds/quarter)
+0x0d u8, +0x0e u8  first-event bytes (usually 04 02; SsSeqOpen stores
              them at seq+0x22/0x23; the tick reads them as a no-op
              running-status event with status 0)
+0x0f events, each: [status] data... then VLQ delta (postfix),
              running status for status < 0x80.
              VLQ: 7-bit groups, high bit = continue; value in
              resolution ticks (driver scales x10 internally).
  8n note-off (note, vel)        -- never emitted by sndconv (vel-0 9n used)
  9n note-on  (note, velocity)
  Bn control change (controller, value)  (7=vol, 10=pan, 64=sustain, 6/38 data)
  Cn program change (program = VAB program index)
  En pitch bend (lsb, msb)       (driver uses ONLY the MSB byte:
                                    t0 = msb-64, scaled by the tone's
                                    bend range; LSB is read and discarded)
  FF meta: type byte; 2F = end of sequence, otherwise 3 data bytes
           (51 = tempo, BE u24 microseconds/quarter)
Block is zero-padded to 4 bytes after FF 2F delta.
```

All 5152 IS + 5009 EP sequences parse end-to-end (`tools/parse_seq.py`):
statuses present are 90, E0, B0, C0, FF (2F once per seq, 51 occasionally),
plus the leading status-0 no-op event in every sequence.

## VAB bank ("VABp", Sony libsnd format)

Header (`vh_size` bytes), then sample data:

```
+0x00 char[4] "pBAV" (70 42 41 56)
+0x04 u16 version (7), u16 id (0)
+0x08 u32 reserved (0)
+0x0c u32 total_size (header + sample data area for this bank)
+0x10 u16 0xeeee (reserved)
+0x12 u16 n_programs
+0x14 u16 n_tones (sum of program tone counts)
+0x16 u16 n_samples
+0x18 u8 seq_volume (127 in virtually all banks; first multiplier of
        the libsnd volume law. 11 EP banks have 159.)
+0x19 u8 0x40 (observed constant)
+0x20 program[n_programs] x 16 bytes (table capacity 128):
        u8 num_tones, u8 volume (0..127), u8 0xff, u8 0xff,
        u8 pan (0x40 = center), u8 0xff,
        u16 reserved, u16 first_tone_block (0xFFFF in file; patched by
        SsVabOpenHead), u32 reserved.
        (Byte roles verified statistically over 5337 IS programs.)
      Programs are at +0x20; SsVabOpenHead assigns each used program a
      tone block index in order.
+0x20+128*16 tone blocks: one 512-byte block (16 tones x 32 B) per program,
  in program order. Tone (32 B):
        u8 priority (signed; voice-stealing priority, usually 0 or 127),
        u8 mode (bit2 = reverb send on for this tone; NOT looping),
        u8 volume, u8 pan,
        u8 root_note, u8 fine (1/128 semitone, unsigned; driver clamps
        values >= 128 to 127),
        u8 key_min, u8 key_max,
        u16 sample_start (0 in file), u16 reserved,
        u8 bend_down, u8 bend_up (pitch-bend ranges in semitones;
        usually equal, e.g. 2/2, 4/4, 12/12; 0 = bend has no effect),
        u8 0xb1, u8 0xb2 (constants in all banks seen),
        u16 adsr1, u16 adsr2 (SPU register format, see below),
        u16 field14 (observed = program index in most banks),
        u8 sample_id, u8 reserved, u8 reserved[8] (0xc0,0,c1,0,c2,0,c3,0)
vh_size-512: u16 sample_lengths[256] (sample 0 unused, length 0;
        sample i byte length = value * 8 for version >= 5)
```

Sample data area for a bank: `u32 total_sample_bytes` header, then
samples 1..n back to back (lengths from the array). Each sample's ADPCM
starts with a silent block (00 00 + zeros). Sample data is this area
verbatim in SPU RAM (verified against a DuckStation SPU RAM dump).

### SPU ADPCM

16-byte blocks, 28 samples: byte0 shift (low nibble) | filter (bits 4-6),
byte1 flags, bytes 2-15 nibbles (low = even sample).
Filters 0:(0,0) 1:(60,0) 2:(115,-52) 3:(98,-55) 4:(122,-60).
Exact decode (DuckStation GPL SPU, hardware-tested):
sample = clamp16( ((nibble<<12)>>shift) + ((old*k0)>>6) + ((older*k1)>>6) )
— separate shifts, no +32 rounding (the psxspx combined form with +32
differs by sub-LSB rounding through the predictor).
Flags (psxspx): bit2 (4) loop start, bit0 (1) loop end/end,
bit1 (2) repeat qualifier (bits0-1: 0 normal, 1 end+mute, 3 end+repeat).
Two sndconv styles occur in the data:
- Style A: flag4 (loop start) at block1, flag1 (end+mute) at the last
  audio block, flag7 on one final dummy block after it. One-shot in
  hardware (envelope forced to zero at the end block).
- Style B: flag2 (ignored) on all blocks, flag6 (loop start) at the
  loop-start block, flag3 (end+repeat) at the last block. Loops in
  hardware.
Looping is therefore decided by the end-flag combination (3 = repeat),
not by the tone mode byte (tone mode bit2 correlates but is not used).
Renderer follows the data flags (`tools/adpcm.py`, `tools/render_flac.py`).

### ADSR (SPU registers, copied verbatim by the driver)

ADSR1: bit15 attack exp, bits14-10 attack shift, bits9-8 attack step
(+7,+6,+5,+4), bits7-4 decay shift, bits3-0 sustain level ((n+1)*0x800).
ADSR2: bit15 sustain exp, bit14 sustain decrease, bits12-8 sustain shift,
bits7-6 sustain step, bit5 release exp, bits4-0 release shift.
Envelope stepping per psxspx ("AdsrCycles/AdsrStep" formulation).

### FLAC renderer (`tools/psxdrv.c`, superseding `tools/spu_render.c`)

`psxdrv` runs the game's own driver code: an R3000 interpreter executes
the exe's Atlus init, VAB upload, container-slot registration and
play-by-sid wrapper, with a high-level BIOS (events, critical sections,
HookEntryInt) and the libetc VBlank interrupt driving the libseq tick
at NTSC 59.826 Hz (53693175/(3412.5·263) clocks — the games run ~0.3%
slower than a nominal 60 Hz tick). The SPU is register-level, algorithms
ported from DuckStation's GPL-3.0 SPU (commit aa955b8a, the last
dual-licensed commit before the 2024 relicense to CC-BY-NC-ND/PolyForm
— current master must not be copied from for a public project):
Gaussian 4-tap interpolation (512-entry table, `tools/gauss_table.h`),
counter-accumulator volume envelopes, on-the-fly ADPCM decode,
flag-driven looping and the full SPU reverb network. Lengths are
driver-derived: render stops after 2 loop jumps + 10 s fade tail, or
at natural sequence end (plus decay), whichever the sequence does.
Validated against a real-game capture of IS 0x3045 (waveform corr
0.95–0.999 in most windows, level within 0.2 dB); `--cpi 7 --io-cost 24`
(CPU cycles/instruction and per HW access) are fitted to that capture
for sub-ms note-onset timing inside a tick. Per-game driver addresses:
`tools/ep_drv.cfg`, `tools/isdemo_drv.cfg`, `tools/sumaru_drv.cfg`
(IS defaults in the source; tables matched from IS, see ep/FORMAT.md).

Driver laws as executed by the game code (formerly transpiled in
`tools/render_flac.py`, which is kept for reference):
- Volume/pan (note-on 0x80039ac4): effvel = vel*CC7/127 (exact magic
  division), then ×seq_volume (VAB hdr +0x18) ×prog_vol ×tone_vol,
  ×chan L/R (127 defaults), then three pan stages (tone, program,
  channel CC10; each `vol*pan/63`-ish with gain 2 at the far side,
  1 at center 64), then a square-law stage `v = v*v/16384`. Result
  is the signed-15 SPU volume (max observed 16143). CC7/CC10 changes
  recompute sounding voices on the channel (driver matches by
  channel+note+program; renderer uses channel-wide).
- Pitch (0x80039998): total = (note-root)*128 + fine + bend128;
  semitone/fine tables in the exe (0x80070134/0x8007014c) give the
  pitch register directly: reg = table product octave-scaled, with
  saturation at 0x3fff for >= 2 octaves above root. Note-on pitch
  ignores the current bend value (bend128 = 0).
- Bend (0x8003a654): MSB only. t0 = msb-64; up: semitones =
  t0*bend_up/63 (magic division), down: t0*bend_down/64 with
  floor-rounding as in the driver. Applies to sounding voices
  matching channel + last note + current program.
- Voice allocator (0x800394a4): 24 slots. Free = not KON and
  state 0 and envelope level 0 (first such wins). Else steal by
  lowest tone priority (signed byte0), then lowest envelope level,
  then highest idle age (age++ per allocation for non-KON voices).
  If no candidate qualifies the note is dropped (not stolen).
  Retriggering the same pitch allocates a new voice.
- Reverb send per voice = tone mode bit2 (SPU reverb-on register).
- Ignored: CC99/CC98/CC6 (RPN/data-entry; observed values are
  sndconv conventions that do not reach the pitch/volume paths
  above), CC64 (absent from BGM seqs), chanwork L/R volume API
  (stays 127/127 in SEQ playback), mono-equalize flag (0 = stereo).

## Pitch

`reg = pitch_reg(note, root, fine, bend128)` as above; voice ratio =
reg/0x1000 (0x1000 = sample at 44100 Hz). Renderer applies bend128 = 0
at note-on and the 0x8003a654 conversion on bend events.

## Driver entry points (IS, SLPS_021.00)

Sony libsnd/libseq statically linked; Atlus wrappers in exe RAM
0x80024xxx-0x800262xx. Container slots: 14 slots at 0x8007d6d8 (24 B each),
state bytes at 0x80080970, group slots (12) at 0x80080980 (20 B each).

| function | IS address |
|---|---|
| Atlus sound init | 0x80024ef0 |
| SsInit (Sony) | 0x80031b04 |
| SsSeqOpen | 0x80031e84 |
| SEQ init (magic/res/tempo parse) | 0x80033f94 |
| SsSeqPlay(seq,mode,arg) | 0x800342e4 (core 0x80034324) |
| play-by-sid wrapper | 0x800253a0 |
| simple play(sid) | 0x800255a8 |
| sid lookup | 0x800252d8 |
| container load (battle, desc-based) | 0x80025d64 |
| SsVabOpenHeadWT wrapper | 0x8003b894 (core 0x8003b904) |
| SsVabTransBlock | 0x8003c064 |
| transfer complete wait | 0x8003c3d4 |
| SsSetTickMode(1) start / (0) stop | 0x80034c14 / 0x80034c34 |
| libseq tick dispatcher | 0x80034ca0 (real tick 0x80034cf4) |
| note-on (libsnd) | 0x80038d04 |
| find tone for note | 0x8003b014 |
| game gp (crt0) | 0x800780c0 |
| SPU base literal | 0x8006f7f4 -> 0x1f801c00 |

The game's CD-loader state machine for field/event containers is around
0x80026720-0x80027500 (async, slot index for BGM at gp+0x158, lookup start
slot toggles 1/8 at gp+0x140). The PSF stub bypasses it, registering the
container directly (see `tools/stub_is.asm`).

## PSF stub design (this rip)

- psflib = game exe image extended with the stub at 0x801bc000; lib pc0 =
  stub. The stub sets sp/gp, calls Atlus sound init, stops the libseq
  timer tick (0x80034c34), opens the VAB bank(s) at SPU 0x1010
  (SsVabOpenHeadWT + SsVabTransBlock), registers the container in game
  slot 1 exactly like the game loader (slot_state bytes, slot_tbl[1]+0xc
  = container, seq-size table entry patched to an absolute pointer),
  then starts the song through the game simple-play wrapper
  (0x800255a8 IS / 0x80027fa4 EP / …), which sets the sequence volume
  from the entry's `field_b` — the old stub's SsSeqOpen+SsSeqPlay left
  it at 127 (≈3.6 dB loud on 0x3045). The sid argument is sign-extended
  (`sll/sra 16`): the game lookup compares `lh`-loaded (signed) sids,
  so sids ≥ 0x8000 (IS/Sumaru battle bgm90 0x9000/0x9001) otherwise
  never match. The stub then ticks libseq manually once per GPU VBlank
  (polling GPUSTAT bit31) and runs the per-frame group-volume callback
  (0x80025004 IS) each frame, because the timer IRQ registered by the
  game init does not fire in the stub environment (verified in
  DuckStation: handler at 0x80034ca0 never hits from IRQ). This mirrors
  `tools/psxdrv.c`'s play path, which is capture-validated.
- minipsf EXE superimposed at 0x801bc200 carries params (36 + 12 bytes:
  …0x24 sid, 0x28 seq_idx, 0x2c nslots) + container body (container at
  0x801bd000). Length/fade tags come from the driver render
  (`<game>/drv_info.tsv`, via `build_psf.py --lengths-tsv`): pre-fade
  length = intro + 2 loop bodies (or to natural end, fade 0).
- Stub assembly: `tools/asm_stub.py` (MIPS subset; byte-identical to
  the armips-built originals). Verified by executing the stub entry
  code in `tools/psxdrv.c --run-stub` for all four discs: audio matches
  the FLACs at wave_corr 0.977–0.997, levels within 0.02 dB (incl.
  sid 0x9000). This test caught missing `nop` load-delay slots after
  the new `lw`s — every load in the stub is followed by a `nop` before
  first use. (In the harness, stub mode also gets VBlank IRQ delivery;
  the manual-tick registration done by `SsSetTickMode(0)` depends on a
  libapi return value our BIOS HLE does not reproduce, so ticking is
  IRQ-driven there. On hardware/HE the manual path is the same one
  the previous stub used, verified in DuckStation.)

## Song definition

BGM entries = container entries with `group_slot (field_a) == 0`,
excluding effe_snd (sid 0x3f00), deduplicated by sid (canonical copy in
F0010/F0171/F0172/map files F0097-F0136). IS: 141 sids
(0x1000 dungeon range incl. 0x1800 snd2 variants, 0x2000/0x9000 battle
bgm00-02/90 + short variants 0x2001/03/05/9001, 0x3000 main bank,
0x4000/0x4800/0x5fff misc). Full list: `tools/list_bgm.py` output
`work_extract/is_bgm.tsv` during the rip; delivered lists are in
`is/psf/` filenames and `is/samples/` bank TSVs.

## XA long clips (F0000.EXT)

Clip table at exe 0x800572a0: per-channel sector-offset lists
(0-terminated). Long music-like clips (continuous stereo, no speech
pauses, 37800 Hz):
- channel 5 clip 15: sectors 932-3330 (2398 sectors, 127.9 s)
- channel 6 clip 32: sectors 1553-3391 (1838 sectors, 98.0 s)
- channel 7: whole channel 3347 sectors (178.5 s; table parse for this
  channel is truncated in the exe data read here, decoded as one clip)
Delivered as `is/flac/xa_ch5_clip15.flac`, `xa_ch6_clip32.flac`,
`xa_ch7_channel.flac` (resampled to 44100). All other XA clips are
voice lines.
