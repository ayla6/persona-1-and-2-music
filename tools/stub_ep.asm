; SPDX-License-Identifier: GPL-3.0-or-later
; Persona 2 EP PSF stub: init Sony/Atlus sound, open VAB bank(s) from the
; container appended after the params, register the container in the
; game's slot table and start the song through the game play-by-sid
; wrapper (which sets the sequence volume from the entry's field_b,
; as in the game), then tick libseq manually once per VBlank, running
; the per-frame group callback each frame (mirrors tools/psxdrv.c).
; Assemble with tools/asm_stub.py (MIPS subset) or armips (.create
; origin = load address).
; Params block at +0x200 from stub base, patched by build_psf.py:
;   +0x00 container_base (absolute)
;   +0x04 vab0_off        +0x08 sample0_off
;   +0x0c vab1_off (0=none) +0x14 sample1_off
;   +0x10 seq_off         +0x18 bank_to_use   +0x1c play_a2   +0x20 sample0_size
;   +0x24 sid             +0x28 seq_idx       +0x2c nslots
.psx
.create "stub_ep.bin", 0x801bc000

entry:
    lui   sp, 0x8020
    lui   gp, 0x8008
    addiu gp, gp, -0x3690     ; gp = 0x8007c970 (game crt0 value)
    move  fp, sp
    jal   0x800278e0          ; Atlus sound init (SsInit + volumes + tick cb)
    nop
    jal   0x8003b050          ; SsSetTickMode(0): stop libseq timer IRQ tick
    nop                       ; (stub ticks manually, paced by VBlank)
    lui   s7, 0x801c
    addiu s7, s7, -0x4000     ; s7 = stub base 0x801bc000
    lw    s0, 0x200(s7)       ; container base
    nop
    ; --- VAB bank 0
    lw    t0, 0x204(s7)
    nop
    addu  a0, s0, t0          ; vh0
    addiu a1, zero, -1        ; any vab id
    ori   a2, zero, 0x1010    ; SPU address
    jal   0x80041f90          ; SsVabOpenHeadWT
    nop
    move  s1, v0              ; vab_id0
    lw    t0, 0x208(s7)
    nop
    addu  a0, s0, t0          ; sample data 0
    move  a1, s1
    jal   0x800423f0          ; SsVabTransBlock
    nop
    addiu a0, zero, 1
    jal   0x80042760          ; wait transfer complete
    nop
    ; --- VAB bank 1 (if present)
    lw    t1, 0x20c(s7)
    nop
    beqz  t1, no_bank1
    nop
    addu  a0, s0, t1          ; vh1
    addiu a1, zero, -1
    lw    t0, 0x220(s7)       ; sample0_size
    nop
    addiu a2, zero, 0x1010
    addu  a2, a2, t0          ; spu addr after bank0 samples
    jal   0x80041f90
    nop
    move  s2, v0              ; vab_id1
    lw    t0, 0x214(s7)
    nop
    addu  a0, s0, t0          ; sample data 1
    move  a1, s2
    jal   0x800423f0
    nop
    addiu a0, zero, 1
    jal   0x80042760
    nop
no_bank1:
    ; --- register container in game slot 1 (state byte == index marks it
    ; valid, +0xc = container base, seq-size table becomes absolute)
    lui   t0, 0x8008
    addiu t0, t0, 0x5d40      ; slot_state 0x80085d40
    addiu t1, zero, -1
    lw    t2, 0x22c(s7)       ; nslots
    nop
reg_loop:
    sb    t1, 0(t0)
    addiu t0, t0, 1
    addiu t2, t2, -1
    bnez  t2, reg_loop
    nop
    lui   t0, 0x8008
    addiu t0, t0, 0x5d40
    addiu t1, zero, 1
    sb    t1, 1(t0)           ; slot 1 valid
    lui   t0, 0x8007
    addiu t0, t0, 0x2a54      ; slot_tbl 0x80072a54
    sw    s0, 0x24(t0)        ; slot_tbl[1] + 0xc = container
    lw    t0, 0x210(s7)       ; seq_off
    nop
    addu  t0, s0, t0
    lw    t1, 0x228(s7)       ; seq_idx
    nop
    sll   t1, t1, 2
    addu  t1, s0, t1
    sw    t0, 0x14(t1)        ; absolute seq pointer
    lw    a0, 0x224(s7)       ; sid
    nop
    sll   a0, a0, 0x10        ; game passes sid s16 (lh); matters >= 0x8000
    sra   a0, a0, 0x10
    jal   0x80027fa4          ; game simple play(sid) (vol from field_b)
    nop
    jal   0x80027a00          ; per-frame group callback (once)
    nop
    ; Manual libseq tick, paced by GPU VBlank (timer IRQ from the game's
    ; sound init does not fire in our stub environment).
    lui   t5, 0x1f80
frame_loop:
wait_active:
    lw    t6, 0x1814(t5)      ; GPUSTAT
    nop
    bgez  t6, wait_active
    nop
wait_inactive:
    lw    t6, 0x1814(t5)
    nop
    bltz  t6, wait_inactive
    nop
    jal   0x8003b0bc          ; libseq tick dispatcher
    nop
    jal   0x80027a00          ; per-frame group callback
    nop
    j     frame_loop
    nop

.close
