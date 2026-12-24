/* SPDX-License-Identifier: GPL-3.0-or-later */
/* psxdrv: run a PSF1 sound driver headless and render its SPU output.
 *
 * Executes the game's own libsnd/libseq/libspu code on an R3000 interpreter
 * with a high-level BIOS (events, critical sections, HookEntryInt, the few
 * kernel calls the sound path uses), a register-level SPU (voices, ADSR,
 * reverb; algorithms after DuckStation's GPL-3.0 SPU, commit aa955b8a and
 * psxspx; noise generator after Mednafen 1.32.1, Copyright (C) 2011-2023
 * Mednafen Team, GPL-2.0-or-later) and the libetc interrupt dispatcher driven by a VBlank timer.
 * Nothing about the driver is re-implemented: voice allocation, volume laws,
 * tempo arithmetic and bend handling are whatever the game code computes.
 *
 * Usage: psxdrv <lib.psf> <mini.psf> <out.wav> [options]
 *   --seconds S     fixed render length (default: driver-derived, see below)
 *   --loops N       stop after N loop jumps + tail (default 2)
 *   --fade S        tail/fade seconds after the last loop (default 10)
 *   --max-seconds S safety cap (default 900)
 *   --info FILE     write length/loop info (TSV)
 *   --cfg FILE      per-game function addresses (default: Innocent Sin)
 *   --sid 0xNNNN    entry to play (default: first BGM entry)
 *   --field-a N     require this entry group slot (default: any, when
 *                   --sid is given; BGM group 0 otherwise)
 *   --vbl-hz H      VBlank rate (default 53693175/(3412.5*263) = 59.8261, NTSC)
 *   --seq-vol N     SsSeqSetVol override (default: entry field_b via game code)
 *   --cpi X         CPU cycles per instruction (default 7.0)
 *   --io-cost N     extra cycles per hardware register access (default 24)
 *                   (cpi/io-cost calibrated so note onsets inside a tick line up
 *                   with a DuckStation capture of the real game)
 *   --entry 0xA     override entry PC
 *   --run-stub      execute the PSF stub entry code as-is instead of the
 *                   replicated play path (test of the .psflib stub asm;
 *                   VBlank IRQ delivery interleaved, GPUSTAT bit31 and
 *                   RCnt values derived from emulated cycles)
 *   --log-spu FILE  write SPU register writes (cycle, reg, value)
 *   -v              trace BIOS calls
 * Mode "play": the song is started through the game's own play-by-sid
 * function (0x800253a0 in IS) after registering the container in the slot
 * table, then the per-frame group callback runs once per VBlank.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <math.h>
#include <zlib.h>

#include "gauss_table.h"

typedef uint8_t u8; typedef uint16_t u16; typedef uint32_t u32; typedef uint64_t u64;
typedef int8_t s8; typedef int16_t s16; typedef int32_t s32; typedef int64_t s64;

static int verbose = 0;
static FILE *spulog = NULL;

/* ===================================================================== */
/* SPU                                                                    */
/* ===================================================================== */
static s32 clamp16s(s32 v) { return v < -32768 ? -32768 : (v > 32767 ? 32767 : v); }
static s16 trunc16(s32 v) { return (s16)(u16)v; }
static s32 apply_vol(s32 sample, s32 vol) { return (sample * vol) >> 15; }

typedef struct {
    u32 counter; u16 counter_increment; s16 step; u8 rate;
    int decreasing, exponential, phase_invert;
} VolEnv;

static void env_reset(VolEnv *e, u8 rate_, u8 rate_mask, int decreasing_, int exponential_, int phase_invert_) {
    e->rate = rate_; e->decreasing = decreasing_; e->exponential = exponential_;
    e->phase_invert = phase_invert_ && !(decreasing_ && exponential_);
    e->counter = 0; e->counter_increment = 0x8000;
    int base_step = 7 - (rate_ & 3);
    s16 st = ((decreasing_ ^ e->phase_invert) | (decreasing_ & exponential_)) ? (s16)~base_step : (s16)base_step;
    if (rate_ < 44) st = (s16)(st << (11 - (rate_ >> 2)));
    else if (rate_ >= 48) {
        e->counter_increment >>= ((rate_ >> 2) - 11);
        if ((rate_ & rate_mask) != rate_mask && e->counter_increment == 0) e->counter_increment = 1;
    }
    e->step = st;
}

static int env_tick(VolEnv *e, s16 *level_) {
    u32 inc = e->counter_increment; s32 step = e->step; s32 level = *level_;
    if (e->exponential) {
        if (e->decreasing) step = (s32)(((s64)step * level) >> 15);
        else if (level >= 0x6000) {
            if (e->rate < 40) step >>= 2;
            else if (e->rate >= 44) inc >>= 2;
            else { step >>= 1; inc >>= 1; }
        }
    }
    e->counter += inc;
    if (!(e->counter & 0x8000)) return 1;
    e->counter = 0;
    s32 nl = level + step;
    if (!e->decreasing) {
        if (nl < -32768) nl = -32768;
        if (nl > 32767) nl = 32767;
        *level_ = (s16)nl;
        return nl != (step < 0 ? -32768 : 32767);
    } else {
        if (e->phase_invert) { if (nl < -32768) nl = -32768; if (nl > 0) nl = 0; }
        else if (nl < 0) nl = 0;
        *level_ = (s16)nl;
        return nl == 0;
    }
}

typedef struct { VolEnv env; s16 level; int active; } Sweep;
static void sweep_reset(Sweep *s, u16 reg) {
    if (!(reg & 0x8000)) {
        s32 v = (s32)((reg & 0x7FFF) << 17) >> 17; /* signed 15-bit */
        s->level = (s16)(v * 2); s->active = 0; return;
    }
    env_reset(&s->env, reg & 0x7F, 0x7F, (reg >> 13) & 1, (reg >> 14) & 1, (reg >> 12) & 1);
    s->active = s->env.counter_increment > 0;
}
static void sweep_tick(Sweep *s) { if (s->active) s->active = env_tick(&s->env, &s->level); }

enum { PH_OFF, PH_ATTACK, PH_DECAY, PH_SUSTAIN, PH_RELEASE };

typedef struct {
    u16 vol_l, vol_r, pitch, start, adsr1, adsr2, adsr_vol, repeat;
    u32 cur_addr; u32 counter; s16 cur[31]; s16 last[2]; u8 flags;
    int has_samples, is_first_block, ignore_loop; int phase; VolEnv env; s16 target;
    Sweep sl, sr; s32 last_volume;
} Voice;

#define SPU_RAM_SIZE (512 * 1024)
static u8 spu_ram[SPU_RAM_SIZE];
static Voice vox[24];
static u32 spu_kon, spu_koff, spu_endx, spu_pmon, spu_non, spu_eon;
static u16 spu_cnt, spu_xfer_addr_reg, spu_irq_addr, spu_xfer_ctrl, spu_cdvol_l, spu_cdvol_r;
static u32 spu_xfer_addr;
static u16 spu_mvol_l_reg, spu_mvol_r_reg;
static Sweep spu_mvol_l, spu_mvol_r;
static s16 rev[32]; static s16 vLOUT, vROUT; static u16 mBASE;
static u32 rev_base, rev_cur;
static s16 downbuf[2][128], upbuf[2][64]; static u32 rev_pos;
static u64 spu_samples_done = 0;
static s16 *wav = NULL; static u64 wav_cap = 0;

static const s32 kResampleCoeff[20] = {
    -0x0001, 0x0002, -0x000A, 0x0023, -0x0067, 0x010A, -0x0268, 0x0534, -0x0B90, 0x2806,
    0x2806, -0x0B90, 0x0534, -0x0268, 0x010A, -0x0067, 0x0023, -0x000A, 0x0002, -0x0001};

static u32 rev_mem_addr(u32 address) {
    const u32 MASK = (SPU_RAM_SIZE - 1) / 2;
    u32 offset = rev_cur + (address & MASK);
    offset += rev_base & (u32)((s32)(offset << 13) >> 31);
    return (offset & MASK) * 2u;
}
static s16 rev_read(u32 address, s32 offset) {
    u32 real = rev_mem_addr((address << 2) + (u32)offset); s16 d; memcpy(&d, &spu_ram[real], 2); return d;
}
static void rev_write(u32 address, s16 data) { u32 real = rev_mem_addr(address << 2); memcpy(&spu_ram[real], &data, 2); }
static s32 iiasm_fn(s16 insamp) {
    if (rev[2] == -32768) return insamp == -32768 ? 0 : (s32)insamp * -65536;
    return (s32)insamp * (32768 - rev[2]);
}
static s32 neg_fn(s32 s) { return s == -32768 ? 0x7FFF : -s; }

static void process_reverb(s32 left_in, s32 right_in, s32 *left_out, s32 *right_out) {
    int master_on = (spu_cnt >> 7) & 1;
    s32 in[2] = {left_in, right_in};
    for (int ch = 0; ch < 2; ch++) { s16 v = trunc16(in[ch]); downbuf[ch][rev_pos] = v; downbuf[ch][rev_pos | 0x40] = v; }
    s32 out[2];
    if (rev_pos & 1u) {
        s32 ds[2];
        for (int ch = 0; ch < 2; ch++) {
            const s16 *src = &downbuf[ch][(rev_pos - 38) & 0x3F];
            s64 acc = 0;
            for (int k = 0; k < 20; k++) acc += (s64)kResampleCoeff[k] * src[2 * k];
            acc += (s64)0x4000 * src[19];
            ds[ch] = clamp16s((s32)(acc >> 15));
        }
        for (int ch = 0; ch < 2; ch++) {
            if (master_on) {
                s32 IIR_INPUT_A = clamp16s((s32)(((((s32)rev_read(rev[16 + (ch ^ 0)], 0) * rev[7]) >> 14) + (((s32)ds[ch] * rev[30 + ch]) >> 14)) >> 1));
                s32 IIR_INPUT_B = clamp16s((s32)(((((s32)rev_read(rev[24 + (ch ^ 1)], 0) * rev[7]) >> 14) + (((s32)ds[ch] * rev[30 + ch]) >> 14)) >> 1));
                s32 IIR_A = clamp16s((s32)(((((s32)IIR_INPUT_A * rev[2]) >> 14) + (iiasm_fn(rev_read(rev[10 + ch], -1)) >> 14)) >> 1));
                s32 IIR_B = clamp16s((s32)(((((s32)IIR_INPUT_B * rev[2]) >> 14) + (iiasm_fn(rev_read(rev[18 + ch], -1)) >> 14)) >> 1));
                rev_write(rev[10 + ch], trunc16(IIR_A));
                rev_write(rev[18 + ch], trunc16(IIR_B));
            }
            s32 ACC = (((s32)rev_read(rev[12 + ch], 0) * rev[3]) >> 14) + (((s32)rev_read(rev[14 + ch], 0) * rev[4]) >> 14) +
                      (((s32)rev_read(rev[20 + ch], 0) * rev[5]) >> 14) + (((s32)rev_read(rev[22 + ch], 0) * rev[6]) >> 14);
            s32 FB_A = rev_read((u32)(rev[26 + ch] - rev[0]), 0);
            s32 FB_B = rev_read((u32)(rev[28 + ch] - rev[1]), 0);
            s32 MDA = clamp16s((ACC + ((FB_A * neg_fn(rev[8])) >> 14)) >> 1);
            s32 MDB = clamp16s(FB_A + ((((MDA * rev[8]) >> 14) + ((FB_B * neg_fn(rev[9])) >> 14)) >> 1));
            s16 upv = trunc16(clamp16s(FB_B + ((MDB * rev[9]) >> 15)));
            upbuf[ch][(rev_pos >> 1) | 0x20] = upv;
            upbuf[ch][rev_pos >> 1] = upv;
            if (master_on) { rev_write(rev[26 + ch], trunc16(MDA)); rev_write(rev[28 + ch], trunc16(MDB)); }
        }
        rev_cur = (rev_cur + 1) & 0x3FFFFu;
        if (rev_cur == 0) rev_cur = rev_base;
        for (int ch = 0; ch < 2; ch++) {
            const s16 *src = &upbuf[ch][((rev_pos >> 1) - 19) & 0x1F];
            s64 acc = 0;
            for (int k = 0; k < 20; k++) acc += (s64)kResampleCoeff[k] * src[k];
            out[ch] = clamp16s((s32)(acc >> 14));
        }
    } else {
        size_t idx = (((rev_pos >> 1) - 19) & 0x1F) + 9;
        out[0] = upbuf[0][idx]; out[1] = upbuf[1][idx];
    }
    rev_pos = (rev_pos + 1) & 0x3F;
    *left_out = apply_vol(out[0], vLOUT);
    *right_out = apply_vol(out[1], vROUT);
}

static void voice_update_env(Voice *v) {
    u32 a1 = v->adsr1, a2 = v->adsr2;
    switch (v->phase) {
        case PH_OFF: v->target = 0; env_reset(&v->env, 0, 0, 0, 0, 0); return;
        case PH_ATTACK: v->target = 32767; env_reset(&v->env, (a1 >> 8) & 0x7F, 0x7F, 0, (a1 >> 15) & 1, 0); break;
        case PH_DECAY: { s32 t = (s32)(((a1 & 0xF) + 1) * 0x800); v->target = (s16)(t > 32767 ? 32767 : t);
            env_reset(&v->env, (u8)(((a1 >> 4) & 0xF) << 2), 0x1F << 2, 1, 1, 0); break; }
        case PH_SUSTAIN: v->target = 0; env_reset(&v->env, (a2 >> 6) & 0x7F, 0x7F, (a2 >> 14) & 1, (a2 >> 15) & 1, 0); break;
        case PH_RELEASE: v->target = 0; env_reset(&v->env, (u8)((a2 & 0x1F) << 2), 0x1F << 2, 1, (a2 >> 5) & 1, 0); break;
    }
}
static int voice_is_on(Voice *v) { return v->phase != PH_OFF; }
static void voice_key_on(Voice *v) {
    v->cur_addr = v->start & ~1u; v->counter = 0; v->adsr_vol = 0; v->last[0] = v->last[1] = 0;
    v->cur[28] = v->cur[29] = v->cur[30] = 0;
    v->has_samples = 0; v->is_first_block = 1; v->ignore_loop = 0; v->phase = PH_ATTACK; voice_update_env(v);
}
static void voice_key_off(Voice *v) {
    if (v->phase == PH_OFF || v->phase == PH_RELEASE) return;
    v->phase = PH_RELEASE; voice_update_env(v);
}
static void voice_force_off(Voice *v) { if (v->phase == PH_OFF) return; v->adsr_vol = 0; v->phase = PH_OFF; }
static void voice_tick_adsr(Voice *v) {
    if (v->env.counter_increment > 0) env_tick(&v->env, (s16 *)&v->adsr_vol);
    if (v->phase != PH_SUSTAIN) {
        s16 lvl = (s16)v->adsr_vol;
        int reached = v->env.decreasing ? (lvl <= v->target) : (lvl >= v->target);
        /* Decay looks at the sustain level only when it steps, so a note with
         * sustain level 15 settles at 0x7FF7, not 0x7FFF (measured on SCPH-1001
         * and SCPH-5501: pcsx-redux PR 2486). env_tick zeroes counter on a step. */
        if (v->phase == PH_DECAY && v->env.counter != 0) reached = 0;
        if (reached) {
            if (v->phase == PH_ATTACK) v->phase = PH_DECAY;
            else if (v->phase == PH_DECAY) v->phase = PH_SUSTAIN;
            else if (v->phase == PH_RELEASE) v->phase = PH_OFF;
            voice_update_env(v);
        }
    }
}
static void voice_decode_block(Voice *v, const u8 *blk) {
    static const int pos_tab[5] = {0, 60, 115, 98, 122};
    static const int neg_tab[5] = {0, 0, -52, -55, -60};
    v->cur[2] = v->cur[30]; v->cur[1] = v->cur[29]; v->cur[0] = v->cur[28];
    u8 shift = blk[0] & 0xF; if (shift > 12) shift = 9;
    u8 filt = (blk[0] >> 4) & 7; if (filt > 4) filt = 4;
    s32 fpos = pos_tab[filt], fneg = neg_tab[filt];
    s16 l0 = v->last[0], l1 = v->last[1];
    for (int i = 0; i < 28; i++) {
        u8 b = blk[2 + i / 2]; int nib = (i & 1) ? (b >> 4) : (b & 0xF);
        if (nib >= 8) nib -= 16;
        s32 s = clamp16s(((nib << 12) >> shift) + ((l0 * fpos) >> 6) + ((l1 * fneg) >> 6));
        l1 = l0; v->cur[3 + i] = (s16)s; l0 = (s16)s;
    }
    v->last[0] = l0; v->last[1] = l1; v->flags = blk[1];
}
static s32 voice_interp(Voice *v) {
    u32 idx = (v->counter >> 4) & 0xFF, sidx = (v->counter >> 12) & 0x1F, s = 3 + sidx;
    s32 out = (s32)kGauss[0xFF - idx] * v->cur[s - 3];
    out += (s32)kGauss[0x1FF - idx] * v->cur[s - 2];
    out += (s32)kGauss[0x100 + idx] * v->cur[s - 1];
    out += (s32)kGauss[idx] * v->cur[s];
    return out >> 15;
}

/* Noise generator: one 16-bit LFSR shared by all voices, clocked once per
 * sample at the rate in SPUCNT bits 8-13 (after Mednafen's RunNoise). */
static u16 noise_lfsr; static u32 noise_div, noise_cnt;
static void noise_tick(void) {
    u32 rf = (spu_cnt >> 8) & 0x3F;
    noise_div += rf >= 0x3C ? 0x8000u : 2u << (rf >> 2);
    if (!(noise_div & 0x8000)) return;
    noise_div = 0;
    noise_cnt += rf >= 0x3C ? 8 : 4 + (rf & 3);
    if (!(noise_cnt & 8)) return;
    noise_cnt &= 7;
    noise_lfsr = (u16)((noise_lfsr << 1) |
        (((noise_lfsr >> 15) ^ (noise_lfsr >> 12) ^ (noise_lfsr >> 11) ^ (noise_lfsr >> 10) ^ 1) & 1));
}

static void sample_voice(int vi, s32 *left, s32 *right) {
    Voice *v = &vox[vi];
    *left = *right = 0;
    if (!voice_is_on(v)) { v->last_volume = 0; return; }
    if (!v->has_samples) {
        u8 blk[16]; u32 ra = ((u32)v->cur_addr * 8) & (SPU_RAM_SIZE - 1);
        for (int i = 0; i < 16; i++) blk[i] = spu_ram[(ra + i) & (SPU_RAM_SIZE - 1)];
        voice_decode_block(v, blk); v->has_samples = 1;
        if ((v->flags & 0x04) && !v->ignore_loop) v->repeat = (u16)v->cur_addr;
    }
    s32 volume;
    if (v->adsr_vol != 0) volume = apply_vol((spu_non >> vi) & 1 ? (s16)noise_lfsr : voice_interp(v), (s16)v->adsr_vol); else volume = 0;
    v->last_volume = volume;
    if (v->phase != PH_OFF) voice_tick_adsr(v);
    u16 step = v->pitch;
    if ((spu_pmon >> vi) & 1 && vi > 0) {
        s32 factor = clamp16s(vox[vi - 1].last_volume) + 0x8000;
        step = (u16)(u32)((((s32)(s16)step) * factor) >> 15);
    }
    if (step > 0x3FFF) step = 0x3FFF;
    v->counter += step;
    if (((v->counter >> 12) & 0x1F) >= 28) {
        v->counter -= (28u << 12);
        v->has_samples = 0; v->is_first_block = 0; v->cur_addr += 2;
        if (v->flags & 0x01) {
            spu_endx |= (1u << vi);
            v->cur_addr = v->repeat & ~1u;
            if (!(v->flags & 0x02)) { if (!((spu_non >> vi) & 1)) voice_force_off(v); }
        }
    }
    *left = apply_vol(volume, v->sl.level);
    *right = apply_vol(volume, v->sr.level);
    sweep_tick(&v->sl); sweep_tick(&v->sr);
}

static void spu_gen_one(void) {
    s32 ls = 0, rs = 0, rl = 0, rr = 0;
    u32 eon = spu_eon;
    for (int vi = 0; vi < 24; vi++) {
        s32 l, r; sample_voice(vi, &l, &r);
        ls += l; rs += r;
        if (eon & 1u) { rl += l; rr += r; }
        eon >>= 1;
    }
    if (!((spu_cnt >> 14) & 1)) { ls = rs = rl = rr = 0; }
    noise_tick();
    s32 rol, ror;
    process_reverb(clamp16s(rl), clamp16s(rr), &rol, &ror);
    ls += rol; rs += ror;
    s32 ol = apply_vol(clamp16s(ls), spu_mvol_l.level), or_ = apply_vol(clamp16s(rs), spu_mvol_r.level);
    sweep_tick(&spu_mvol_l); sweep_tick(&spu_mvol_r);
    if (spu_samples_done >= wav_cap) {
        u64 ncap = wav_cap ? wav_cap * 2 : 44100 * 120;
        wav = realloc(wav, ncap * 2 * sizeof(s16)); wav_cap = ncap;
    }
    wav[spu_samples_done * 2] = (s16)ol; wav[spu_samples_done * 2 + 1] = (s16)or_;
    spu_samples_done++;
    if (spu_kon || spu_koff) {
        u32 koff = spu_koff, kon = spu_kon; spu_koff = spu_kon = 0;
        for (int vi = 0; vi < 24; vi++) {
            if (koff & 1u) voice_key_off(&vox[vi]);
            koff >>= 1;
            if (kon & 1u) { spu_endx &= ~(1u << vi); voice_key_on(&vox[vi]); }
            kon >>= 1;
        }
    }
}

static u64 cyc = 0; /* CPU cycles (33.8688 MHz) */
static int g_stub_mode = 0; /* --run-stub: execute PSF entry (stub) code */
static double g_vbl_hz = 53693175.0 / (3412.5 * 263.0);
static u32 io_cost = 24; /* extra cycles per hardware register access (calibrated) */
static void spu_sync(void) {
    u64 target = cyc / 768;
    while (spu_samples_done < target) spu_gen_one();
}

static u16 spu_read(u32 off) { /* off from 0x1f801c00 */
    u32 a = 0x1f801c00 + off;
    spu_sync();
    if (off < 0x180) {
        Voice *v = &vox[off / 16]; u32 r = (off % 16) / 2;
        switch (r) { case 0: return v->vol_l; case 1: return v->vol_r; case 2: return v->pitch; case 3: return v->start;
                     case 4: return v->adsr1; case 5: return v->adsr2; case 6: return v->adsr_vol; case 7: return v->repeat; }
    }
    switch (a) {
        case 0x1f801d80: return spu_mvol_l_reg; case 0x1f801d82: return spu_mvol_r_reg;
        case 0x1f801d84: return (u16)vLOUT; case 0x1f801d86: return (u16)vROUT;
        case 0x1f801d88: return (u16)spu_kon; case 0x1f801d8a: return (u16)(spu_kon >> 16);
        case 0x1f801d8c: return (u16)spu_koff; case 0x1f801d8e: return (u16)(spu_koff >> 16);
        case 0x1f801d90: return (u16)spu_pmon; case 0x1f801d92: return (u16)(spu_pmon >> 16);
        case 0x1f801d94: return (u16)spu_non; case 0x1f801d96: return (u16)(spu_non >> 16);
        case 0x1f801d98: return (u16)spu_eon; case 0x1f801d9a: return (u16)(spu_eon >> 16);
        case 0x1f801d9c: return (u16)spu_endx; case 0x1f801d9e: return (u16)(spu_endx >> 16);
        case 0x1f801da2: return mBASE; case 0x1f801da4: return spu_irq_addr; case 0x1f801da6: return spu_xfer_addr_reg;
        case 0x1f801da8: return 0xFFFF; case 0x1f801daa: return spu_cnt; case 0x1f801dac: return spu_xfer_ctrl;
        case 0x1f801dae: { u16 st = spu_cnt & 0x3F; int mode = (spu_cnt >> 4) & 3;
            if (mode == 2) st |= 0x0280; else if (mode == 3) st |= 0x0180; return st; }
        case 0x1f801db0: return spu_cdvol_l; case 0x1f801db2: return spu_cdvol_r;
        case 0x1f801db8: return (u16)spu_mvol_l.level; case 0x1f801dba: return (u16)spu_mvol_r.level;
    }
    if (a >= 0x1f801dc0 && a < 0x1f801e00) return (u16)rev[(a - 0x1f801dc0) / 2];
    if (a >= 0x1f801e00 && a < 0x1f801e60) { Voice *v = &vox[(a - 0x1f801e00) / 4]; return (u16)((a & 2) ? v->sl.level : v->sr.level); }
    return 0xFFFF;
}

static void spu_write(u32 off, u16 val) {
    u32 a = 0x1f801c00 + off;
    spu_sync();
    if (spulog) fprintf(spulog, "%llu %04x %04x\n", (unsigned long long)cyc, (unsigned)(a & 0xFFFF), val);
    if (off < 0x180) {
        Voice *v = &vox[off / 16]; u32 r = (off % 16) / 2;
        switch (r) {
            case 0: v->vol_l = val; sweep_reset(&v->sl, val); break;
            case 1: v->vol_r = val; sweep_reset(&v->sr, val); break;
            case 2: v->pitch = val; break;
            case 3: v->start = val; break;
            case 4: v->adsr1 = val; if (voice_is_on(v)) voice_update_env(v); break;
            case 5: v->adsr2 = val; if (voice_is_on(v)) voice_update_env(v); break;
            case 6: v->adsr_vol = val; break;
            case 7: { int ign = voice_is_on(v) && !v->is_first_block; v->repeat = val; v->ignore_loop |= ign; break; }
        }
        return;
    }
    switch (a) {
        case 0x1f801d80: spu_mvol_l_reg = val; sweep_reset(&spu_mvol_l, val); return;
        case 0x1f801d82: spu_mvol_r_reg = val; sweep_reset(&spu_mvol_r, val); return;
        case 0x1f801d84: vLOUT = (s16)val; return;
        case 0x1f801d86: vROUT = (s16)val; return;
        case 0x1f801d88: spu_kon = (spu_kon & 0xFFFF0000u) | val; return;
        case 0x1f801d8a: spu_kon = (spu_kon & 0x0000FFFFu) | ((u32)val << 16); return;
        case 0x1f801d8c: spu_koff = (spu_koff & 0xFFFF0000u) | val; return;
        case 0x1f801d8e: spu_koff = (spu_koff & 0x0000FFFFu) | ((u32)val << 16); return;
        case 0x1f801d90: spu_pmon = (spu_pmon & 0xFFFF0000u) | val; return;
        case 0x1f801d92: spu_pmon = (spu_pmon & 0x0000FFFFu) | ((u32)val << 16); return;
        case 0x1f801d94: spu_non = (spu_non & 0xFFFF0000u) | val; return;
        case 0x1f801d96: spu_non = (spu_non & 0x0000FFFFu) | ((u32)val << 16); return;
        case 0x1f801d98: spu_eon = (spu_eon & 0xFFFF0000u) | val; return;
        case 0x1f801d9a: spu_eon = (spu_eon & 0x0000FFFFu) | ((u32)val << 16); return;
        case 0x1f801da2: mBASE = val; rev_base = ((u32)val << 2) & 0x3FFFFu; rev_cur = rev_base; return;
        case 0x1f801da4: spu_irq_addr = val; return;
        case 0x1f801da6: spu_xfer_addr_reg = val; spu_xfer_addr = (u32)val * 8; return;
        case 0x1f801da8: spu_ram[spu_xfer_addr & (SPU_RAM_SIZE - 1)] = (u8)val;
                         spu_ram[(spu_xfer_addr + 1) & (SPU_RAM_SIZE - 1)] = (u8)(val >> 8);
                         spu_xfer_addr = (spu_xfer_addr + 2) & (SPU_RAM_SIZE - 1); return;
        case 0x1f801daa:
            if (!(val & 0x8000) && (spu_cnt & 0x8000)) for (int i = 0; i < 24; i++) voice_force_off(&vox[i]);
            spu_cnt = val; return;
        case 0x1f801dac: spu_xfer_ctrl = val; return;
        case 0x1f801db0: spu_cdvol_l = val; return;
        case 0x1f801db2: spu_cdvol_r = val; return;
        case 0x1f801dae: case 0x1f801db4: case 0x1f801db6: return;
    }
    if (a >= 0x1f801dc0 && a < 0x1f801e00) { rev[(a - 0x1f801dc0) / 2] = (s16)val; return; }
}

/* ===================================================================== */
/* Machine: RAM, IO, DMA, interrupts                                       */
/* ===================================================================== */
static u8 ram[2 * 1024 * 1024];
static u8 scratch[1024];
static u32 I_STAT = 0, I_MASK = 0;
static u32 dma_madr[7], dma_bcr[7], dma_chcr[7], DPCR = 0x07654321, DICR = 0;
static u32 timer_reg[3][3];

static void raise_irq(int n) { I_STAT |= 1u << n; }

static void dma_complete(int ch) {
    if ((DICR >> (16 + ch)) & 1) {
        DICR |= 1u << (24 + ch);
    }
    u32 en = (DICR >> 16) & 0x7F, fl = (DICR >> 24) & 0x7F;
    int master = ((DICR >> 15) & 1) || (((DICR >> 23) & 1) && (en & fl));
    if (master) { raise_irq(3); }
}

static void dma_start(int ch) {
    u32 chcr = dma_chcr[ch];
    if (ch == 4) {
        u32 sync = (chcr >> 9) & 3, words;
        u32 bcr = dma_bcr[4];
        words = (sync == 1) ? (bcr & 0xFFFF) * (bcr >> 16) : (bcr & 0xFFFF);
        u32 madr = dma_madr[4] & 0x1FFFFC;
        if (chcr & 1) { /* RAM -> SPU */
            for (u32 i = 0; i < words; i++) {
                u32 w; memcpy(&w, &ram[(madr + i * 4) & 0x1FFFFF], 4);
                spu_ram[spu_xfer_addr & (SPU_RAM_SIZE - 1)] = (u8)w;
                spu_ram[(spu_xfer_addr + 1) & (SPU_RAM_SIZE - 1)] = (u8)(w >> 8);
                spu_ram[(spu_xfer_addr + 2) & (SPU_RAM_SIZE - 1)] = (u8)(w >> 16);
                spu_ram[(spu_xfer_addr + 3) & (SPU_RAM_SIZE - 1)] = (u8)(w >> 24);
                spu_xfer_addr = (spu_xfer_addr + 4) & (SPU_RAM_SIZE - 1);
            }
        } else { /* SPU -> RAM */
            for (u32 i = 0; i < words; i++) {
                u32 w = 0; for (int b = 0; b < 4; b++) w |= (u32)spu_ram[(spu_xfer_addr + b) & (SPU_RAM_SIZE - 1)] << (8 * b);
                memcpy(&ram[(madr + i * 4) & 0x1FFFFF], &w, 4);
                spu_xfer_addr = (spu_xfer_addr + 4) & (SPU_RAM_SIZE - 1);
            }
        }
        if (verbose) fprintf(stderr, "[dma4] %s %u words madr=%x spu=%x\n", (chcr & 1) ? "to" : "from", words, madr, spu_xfer_addr);
    }
    dma_chcr[ch] &= ~(1u << 24);
    dma_chcr[ch] &= ~(1u << 28);
    dma_complete(ch);
}

static u32 io_read(u32 p, int sz) {
    cyc += io_cost;
    if (p >= 0x1f801c00 && p < 0x1f801e80) {
        u16 v = spu_read(p - 0x1f801c00);
        return v; /* sz 4 reads unsupported */
    }
    if (p == 0x1f801070) return I_STAT;
    if (p == 0x1f801074) return I_MASK;
    if (p >= 0x1f8010c0 && p < 0x1f8010f0) { int ch = (p - 0x1f801080) / 16, r = ((p - 0x1f801080) / 4) & 3;
        return r == 0 ? dma_madr[ch] : r == 1 ? dma_bcr[ch] : r == 2 ? dma_chcr[ch] : 0; }
    if (p >= 0x1f801080 && p < 0x1f8010c0) { int ch = (p - 0x1f801080) / 16, r = ((p - 0x1f801080) / 4) & 3;
        return r == 0 ? dma_madr[ch] : r == 1 ? dma_bcr[ch] : r == 2 ? dma_chcr[ch] : 0; }
    if (p == 0x1f8010f0) return DPCR;
    if (p == 0x1f8010f4) { u32 en = (DICR >> 16) & 0x7F, fl = (DICR >> 24) & 0x7F;
        int master = ((DICR >> 15) & 1) || (((DICR >> 23) & 1) && (en & fl)); return (DICR & 0x7FFFFFFF) | ((u32)master << 31); }
    if (p >= 0x1f801100 && p < 0x1f801130) { int t = (p - 0x1f801100) / 16, r = ((p - 0x1f801100) / 4) & 3;
        if (r == 0) return (u32)(cyc / (t == 2 ? 8 : 1)) & 0xFFFF;
        return timer_reg[t][r]; }
    if (p == 0x1f801814) { /* GPUSTAT */
        if (g_stub_mode) { /* stub polls bit31 (VBlank) to pace its tick loop */
            spu_sync();
            u64 fc = (u64)(33868800.0 / g_vbl_hz);
            return 0x1c000000u | ((cyc % fc) < fc / 8 ? 0x80000000u : 0u);
        }
        return 0x1c000000u; /* ready */
    }
    if (p == 0x1f801810) return 0;
    return 0;
}

static void io_write(u32 p, u32 v, int sz) {
    cyc += io_cost;
    if (p >= 0x1f801c00 && p < 0x1f801e80) {
        if (sz == 4) { spu_write(p - 0x1f801c00, (u16)v); spu_write(p + 2 - 0x1f801c00, (u16)(v >> 16)); }
        else spu_write(p - 0x1f801c00, (u16)v);
        return;
    }
    if (p == 0x1f801070) { I_STAT &= v; return; }
    if (p == 0x1f801074) { I_MASK = v & 0x7FF; return; }
    if (p >= 0x1f801080 && p < 0x1f8010f0) {
        int ch = (p - 0x1f801080) / 16, r = ((p - 0x1f801080) / 4) & 3;
        if (r == 0) dma_madr[ch] = v & 0xFFFFFF;
        else if (r == 1) dma_bcr[ch] = v;
        else if (r == 2) { dma_chcr[ch] = v; if (v & (1u << 24)) dma_start(ch); }
        return;
    }
    if (p == 0x1f8010f0) { DPCR = v; return; }
    if (p == 0x1f8010f4) { DICR = (DICR & 0x80000000u & 0) | (v & 0x00FFFFFFu) | (DICR & ~v & 0x7F000000u); return; }
    if (p >= 0x1f801100 && p < 0x1f801130) { int t = (p - 0x1f801100) / 16, r = ((p - 0x1f801100) / 4) & 3; timer_reg[t][r] = v; return; }
}

static u32 rd(u32 a, int sz) {
    u32 p = a & 0x1fffffff;
    if (p < 0x800000) { u32 o = p & 0x1fffff; u32 v = 0; memcpy(&v, &ram[o], sz); return v; }
    if (p >= 0x1f800000 && p < 0x1f800400) { u32 v = 0; memcpy(&v, &scratch[p - 0x1f800000], sz); return v; }
    if (p >= 0x1f801000 && p < 0x1f803000) return io_read(p, sz);
    return 0;
}
static void wr(u32 a, u32 v, int sz) {
    u32 p = a & 0x1fffffff;
    if (p < 0x800000) { memcpy(&ram[p & 0x1fffff], &v, sz); return; }
    if (p >= 0x1f800000 && p < 0x1f800400) { memcpy(&scratch[p - 0x1f800000], &v, sz); return; }
    if (p >= 0x1f801000 && p < 0x1f803000) io_write(p, v, sz);
}

/* ===================================================================== */
/* R3000 interpreter                                                      */
/* ===================================================================== */
static u32 R[32], PC, NPC, HI, LO, C0[32];
static int ld_reg = 0; static u32 ld_val = 0;
static u32 hook_jmpbuf = 0;
static int exc_done = 0;
static int crit = 0;
#define RET_MAGIC 0xDEAD0000u
static u64 instr_count = 0;
static u32 cpi_x16 = 112, cpi_acc = 0; /* cycles per instruction in 1/16 units (default 7.0, calibrated) */

typedef struct { int used, enabled; u32 desc, spec, mode, func; } Event;
static Event events[64];

static u32 run_func(u32 entry, u32 a0, u32 a1, u32 a2, u32 a3, u32 sp, int is_exc);

static u32 pc_ring[16]; static int pc_ri = 0;
static void bios_call(u32 table, u32 fn) {
    u32 a0 = R[4], a1 = R[5], a2 = R[6], a3 = R[7];
    if (verbose) fprintf(stderr, "[bios] %02x:%02x a0=%x a1=%x a2=%x a3=%x ra=%x\n", table, fn, a0, a1, a2, a3, R[31]);
    if (verbose && table == 0xa0 && fn == 0) { fprintf(stderr, "  pcs:"); for (int i = 1; i <= 10; i++) fprintf(stderr, " %08x", pc_ring[(pc_ri - 1 - i) & 15]); fprintf(stderr, "\n"); }
    R[2] = 0;
    if (table == 0xb0) {
        switch (fn) {
            case 0x07: /* DeliverEvent(desc, spec) */
                for (int i = 0; i < 64; i++) if (events[i].used && events[i].enabled && events[i].desc == a0 && events[i].spec == a1) {
                    if (events[i].mode == 0x1000 && events[i].func) {
                        u32 sp = R[29]; run_func(events[i].func, 0, 0, 0, 0, sp - 0x80, 0);
                    }
                }
                break;
            case 0x08: for (int i = 1; i < 64; i++) if (!events[i].used) { events[i] = (Event){1, 0, a0, a1, a2, a3}; R[2] = 0xF1000000u | i; break; } break;
            case 0x09: { u32 i = a0 & 0xFF; if (i < 64) events[i].used = 0; R[2] = 1; break; }
            case 0x0a: R[2] = 1; break;
            case 0x0b: R[2] = 1; break;
            case 0x0c: { u32 i = a0 & 0xFF; if (i < 64) events[i].enabled = 1; R[2] = 1; break; }
            case 0x0d: { u32 i = a0 & 0xFF; if (i < 64) events[i].enabled = 0; R[2] = 1; break; }
            case 0x17: exc_done = 1; break;
            case 0x18: hook_jmpbuf = 0; break;
            case 0x19: hook_jmpbuf = a0; break;
            default: break;
        }
    } else if (table == 0xa0) {
        /* heap init, flush cache, GPU cw, bu_init, 96_remove: no-ops */
        if (fn == 0x13) { /* SetJmp(buf): ra, sp, fp, s0-s7, gp; returns 0 */
            wr(a0 + 0, R[31], 4); wr(a0 + 4, R[29], 4); wr(a0 + 8, R[30], 4);
            for (int i = 0; i < 8; i++) wr(a0 + 0xc + 4 * i, R[16 + i], 4);
            wr(a0 + 0x2c, R[28], 4);
        }
    } else if (table == 0xc0) {
        /* SysEnqIntRP / SysDeqIntRP / ChangeClearRCnt: no-ops */
    }
}

static void do_syscall(void) {
    u32 n = R[4];
    if (n == 1) { R[2] = crit == 0; crit++; }
    else if (n == 2) { if (crit > 0) crit--; }
    else if (verbose) fprintf(stderr, "[syscall] %u\n", n);
}

static void cpu_step(void) {
    u32 p = PC & 0x1fffffff;
    pc_ring[pc_ri++ & 15] = PC;
    if (p == 0xa0 || p == 0xb0 || p == 0xc0) {
        bios_call(p, R[9]);
        PC = R[31]; NPC = PC + 4; ld_reg = 0; cyc += 20; return;
    }
    u32 ins = rd(PC, 4);
    int old_lr = ld_reg; u32 old_lv = ld_val; ld_reg = 0;
    PC = NPC; NPC = PC + 4; /* PC now = delay slot / next */
    cpi_acc += cpi_x16; cyc += cpi_acc >> 4; cpi_acc &= 15; instr_count++;
    u32 op = ins >> 26, rs = (ins >> 21) & 31, rt = (ins >> 16) & 31, rd_ = (ins >> 11) & 31, sh = (ins >> 6) & 31;
    u32 imm = ins & 0xFFFF; s32 simm = (s16)imm; u32 fn = ins & 63;
    u32 *Rr = R;
    int wrote = -1;
#define SETR(r, v) do { u32 _r = (r); if (_r) { Rr[_r] = (v); wrote = _r; } } while (0)
#define BR(cond, target) do { if (cond) { NPC = (target); } } while (0)
    u32 branch_base = PC; /* address of delay slot */
    switch (op) {
    case 0:
        switch (fn) {
        case 0x00: SETR(rd_, Rr[rt] << sh); break;
        case 0x02: SETR(rd_, Rr[rt] >> sh); break;
        case 0x03: SETR(rd_, (u32)((s32)Rr[rt] >> sh)); break;
        case 0x04: SETR(rd_, Rr[rt] << (Rr[rs] & 31)); break;
        case 0x06: SETR(rd_, Rr[rt] >> (Rr[rs] & 31)); break;
        case 0x07: SETR(rd_, (u32)((s32)Rr[rt] >> (Rr[rs] & 31))); break;
        case 0x08: NPC = Rr[rs]; break;
        case 0x09: { u32 t = Rr[rs]; SETR(rd_, branch_base + 4); NPC = t; break; }
        case 0x0c: do_syscall(); break;
        case 0x0d: break;
        case 0x10: SETR(rd_, HI); break;
        case 0x11: HI = Rr[rs]; break;
        case 0x12: SETR(rd_, LO); break;
        case 0x13: LO = Rr[rs]; break;
        case 0x18: { s64 r = (s64)(s32)Rr[rs] * (s64)(s32)Rr[rt]; LO = (u32)r; HI = (u32)(r >> 32); break; }
        case 0x19: { u64 r = (u64)Rr[rs] * (u64)Rr[rt]; LO = (u32)r; HI = (u32)(r >> 32); break; }
        case 0x1a: { s32 a = Rr[rs], b = Rr[rt];
            if (b == 0) { LO = a < 0 ? 1 : 0xFFFFFFFFu; HI = a; }
            else if (a == (s32)0x80000000 && b == -1) { LO = 0x80000000u; HI = 0; }
            else { LO = (u32)(a / b); HI = (u32)(a % b); } break; }
        case 0x1b: { u32 a = Rr[rs], b = Rr[rt];
            if (b == 0) { LO = 0xFFFFFFFFu; HI = a; } else { LO = a / b; HI = a % b; } break; }
        case 0x20: case 0x21: SETR(rd_, Rr[rs] + Rr[rt]); break;
        case 0x22: case 0x23: SETR(rd_, Rr[rs] - Rr[rt]); break;
        case 0x24: SETR(rd_, Rr[rs] & Rr[rt]); break;
        case 0x25: SETR(rd_, Rr[rs] | Rr[rt]); break;
        case 0x26: SETR(rd_, Rr[rs] ^ Rr[rt]); break;
        case 0x27: SETR(rd_, ~(Rr[rs] | Rr[rt])); break;
        case 0x2a: SETR(rd_, (s32)Rr[rs] < (s32)Rr[rt]); break;
        case 0x2b: SETR(rd_, Rr[rs] < Rr[rt]); break;
        default: fprintf(stderr, "unimpl special %02x at %08x\n", fn, branch_base - 4); exit(2);
        } break;
    case 1: {
        int link = (rt & 0x10) != 0; int ge = rt & 1; int cond = ge ? ((s32)Rr[rs] >= 0) : ((s32)Rr[rs] < 0);
        if (link) { Rr[31] = branch_base + 4; wrote = 31; }
        BR(cond, branch_base + (simm << 2)); break; }
    case 2: NPC = (branch_base & 0xF0000000u) | ((ins & 0x3FFFFFF) << 2); break;
    case 3: Rr[31] = branch_base + 4; wrote = 31; NPC = (branch_base & 0xF0000000u) | ((ins & 0x3FFFFFF) << 2); break;
    case 4: BR(Rr[rs] == Rr[rt], branch_base + (simm << 2)); break;
    case 5: BR(Rr[rs] != Rr[rt], branch_base + (simm << 2)); break;
    case 6: BR((s32)Rr[rs] <= 0, branch_base + (simm << 2)); break;
    case 7: BR((s32)Rr[rs] > 0, branch_base + (simm << 2)); break;
    case 8: case 9: SETR(rt, Rr[rs] + simm); break;
    case 10: SETR(rt, (s32)Rr[rs] < simm); break;
    case 11: SETR(rt, Rr[rs] < (u32)simm); break;
    case 12: SETR(rt, Rr[rs] & imm); break;
    case 13: SETR(rt, Rr[rs] | imm); break;
    case 14: SETR(rt, Rr[rs] ^ imm); break;
    case 15: SETR(rt, imm << 16); break;
    case 16:
        if (rs == 0) SETR(rt, C0[rd_]);
        else if (rs == 4) C0[rd_] = Rr[rt];
        break;
    case 18: break; /* COP2 */
    case 0x20: { u32 v = rd(Rr[rs] + simm, 1); if (rt) { ld_reg = rt; ld_val = (u32)(s32)(s8)v; } break; }
    case 0x21: { u32 v = rd(Rr[rs] + simm, 2); if (rt) { ld_reg = rt; ld_val = (u32)(s32)(s16)v; } break; }
    case 0x22: { u32 a = Rr[rs] + simm; u32 w = rd(a & ~3u, 4); u32 cur = (old_lr == (int)rt) ? old_lv : Rr[rt]; u32 sft = (a & 3) * 8; (void)sft;
        u32 v; switch (a & 3) { case 0: v = (cur & 0x00FFFFFF) | (w << 24); break; case 1: v = (cur & 0x0000FFFF) | (w << 16); break;
            case 2: v = (cur & 0x000000FF) | (w << 8); break; default: v = w; }
        if (rt) { ld_reg = rt; ld_val = v; } break; }
    case 0x23: { u32 v = rd(Rr[rs] + simm, 4); if (rt) { ld_reg = rt; ld_val = v; } break; }
    case 0x24: { u32 v = rd(Rr[rs] + simm, 1); if (rt) { ld_reg = rt; ld_val = v; } break; }
    case 0x25: { u32 v = rd(Rr[rs] + simm, 2); if (rt) { ld_reg = rt; ld_val = v; } break; }
    case 0x26: { u32 a = Rr[rs] + simm; u32 w = rd(a & ~3u, 4); u32 cur = (old_lr == (int)rt) ? old_lv : Rr[rt];
        u32 v; switch (a & 3) { case 0: v = w; break; case 1: v = (cur & 0xFF000000) | (w >> 8); break;
            case 2: v = (cur & 0xFFFF0000) | (w >> 16); break; default: v = (cur & 0xFFFFFF00) | (w >> 24); }
        if (rt) { ld_reg = rt; ld_val = v; } break; }
    case 0x28: wr(Rr[rs] + simm, Rr[rt], 1); break;
    case 0x29: wr(Rr[rs] + simm, Rr[rt], 2); break;
    case 0x2a: { u32 a = Rr[rs] + simm; u32 w = rd(a & ~3u, 4); u32 r = Rr[rt]; u32 v;
        switch (a & 3) { case 0: v = (w & 0xFFFFFF00) | (r >> 24); break; case 1: v = (w & 0xFFFF0000) | (r >> 16); break;
            case 2: v = (w & 0xFF000000) | (r >> 8); break; default: v = r; }
        wr(a & ~3u, v, 4); break; }
    case 0x2b: wr(Rr[rs] + simm, Rr[rt], 4); break;
    case 0x2e: { u32 a = Rr[rs] + simm; u32 w = rd(a & ~3u, 4); u32 r = Rr[rt]; u32 v;
        switch (a & 3) { case 0: v = r; break; case 1: v = (w & 0x000000FF) | (r << 8); break;
            case 2: v = (w & 0x0000FFFF) | (r << 16); break; default: v = (w & 0x00FFFFFF) | (r << 24); }
        wr(a & ~3u, v, 4); break; }
    case 0x32: case 0x3a: break;
    default: fprintf(stderr, "unimpl op %02x at %08x ins=%08x\n", op, branch_base - 4, ins); exit(2);
    }
    /* apply the load issued by the previous instruction (unless overwritten) */
    if (old_lr && wrote != old_lr) Rr[old_lr] = old_lv;
    R[0] = 0;
}

/* Run a function to completion on a nested stack (state saved/restored).
 * is_exc: ReturnFromException terminates it (libetc custom exit). */
static u32 run_func(u32 entry, u32 a0, u32 a1, u32 a2, u32 a3, u32 sp, int is_exc) {
    u32 sR[32], sPC = PC, sNPC = NPC, sHI = HI, sLO = LO; int sld = ld_reg; u32 slv = ld_val; int sdone = exc_done;
    memcpy(sR, R, sizeof(R));
    R[4] = a0; R[5] = a1; R[6] = a2; R[7] = a3; R[29] = sp; R[31] = RET_MAGIC;
    PC = entry; NPC = entry + 4; ld_reg = 0; exc_done = 0;
    u64 guard = 0;
    while (PC != RET_MAGIC && !(is_exc && exc_done)) {
        cpu_step();
        if (++guard > 400000000ull) { fprintf(stderr, "runaway at %08x\n", PC); exit(3); }
    }
    u32 ret = R[2];
    memcpy(R, sR, sizeof(R)); PC = sPC; NPC = sNPC; HI = sHI; LO = sLO; ld_reg = sld; ld_val = slv; exc_done = sdone;
    return ret;
}

/* Deliver a pending, enabled IRQ through libetc's HookEntryInt jmp_buf. */
static void deliver_irqs(void) {
    if (!hook_jmpbuf) return;
    int guard = 0;
    while ((I_STAT & I_MASK) && crit == 0 && guard++ < 8) {
        u32 jb = hook_jmpbuf;
        u32 pc = rd(jb, 4), sp = rd(jb + 4, 4), fp = rd(jb + 8, 4), gp = rd(jb + 0x2c, 4);
        u32 sR[32], sPC = PC, sNPC = NPC, sHI = HI, sLO = LO; int sld = ld_reg; u32 slv = ld_val;
        memcpy(sR, R, sizeof(R));
        R[28] = gp; R[30] = fp; R[29] = sp; R[31] = RET_MAGIC; R[2] = 1;
        for (int i = 0; i < 8; i++) R[16 + i] = rd(jb + 0xc + 4 * i, 4);
        PC = pc; NPC = pc + 4; ld_reg = 0; exc_done = 0;
        u64 g = 0;
        while (!exc_done && PC != RET_MAGIC) { cpu_step(); if (++g > 50000000ull) { fprintf(stderr, "irq runaway at %08x\n", PC); exit(3); } }
        memcpy(R, sR, sizeof(R)); PC = sPC; NPC = sNPC; HI = sHI; LO = sLO; ld_reg = sld; ld_val = slv;
    }
}

/* ===================================================================== */
/* PSF loading                                                            */
/* ===================================================================== */
static int load_psf_exe(const char *path, u32 *pc0, u32 *gp0, u32 *sp0, int first) {
    FILE *f = fopen(path, "rb"); if (!f) { perror(path); return -1; }
    fseek(f, 0, SEEK_END); long sz = ftell(f); fseek(f, 0, SEEK_SET);
    u8 *buf = malloc(sz); if (fread(buf, 1, sz, f) != (size_t)sz) return -1; fclose(f);
    if (memcmp(buf, "PSF\x01", 4)) { fprintf(stderr, "%s: not a PSF1\n", path); return -1; }
    u32 rsz, csz; memcpy(&rsz, buf + 4, 4); memcpy(&csz, buf + 8, 4);
    uLongf dlen = 0x400000 + 0x800; u8 *exe = malloc(dlen);
    if (uncompress(exe, &dlen, buf + 16 + rsz, csz) != Z_OK) {
        /* layout: header(16) + reserved(rsz) + compressed(csz) */
        fprintf(stderr, "%s: bad zlib\n", path); return -1;
    }
    if (memcmp(exe, "PS-X EXE", 8)) { fprintf(stderr, "%s: bad exe\n", path); return -1; }
    u32 pc, gp, taddr, tsize, sp;
    memcpy(&pc, exe + 0x10, 4); memcpy(&gp, exe + 0x14, 4); memcpy(&taddr, exe + 0x18, 4); memcpy(&tsize, exe + 0x1c, 4);
    memcpy(&sp, exe + 0x30, 4);
    for (u32 i = 0; i < tsize; i++) ram[(taddr + i) & 0x1fffff] = exe[0x800 + i];
    if (first) { *pc0 = pc; *gp0 = gp; *sp0 = sp; }
    free(exe); free(buf);
    return 0;
}

static void write_wav(const char *path, u64 nsamp, double fade_s) {
    FILE *o = fopen(path, "wb"); if (!o) { perror(path); exit(1); }
    u32 data_bytes = (u32)(nsamp * 4);
    fwrite("RIFF", 1, 4, o); u32 riff = 36 + data_bytes; fwrite(&riff, 4, 1, o);
    fwrite("WAVEfmt ", 1, 8, o); u32 fmtsz = 16; fwrite(&fmtsz, 4, 1, o);
    u16 fmt = 1, ch = 2; fwrite(&fmt, 2, 1, o); fwrite(&ch, 2, 1, o);
    u32 rate = 44100; fwrite(&rate, 4, 1, o); u32 br = 176400; fwrite(&br, 4, 1, o);
    u16 ba = 4, bits = 16; fwrite(&ba, 2, 1, o); fwrite(&bits, 2, 1, o);
    fwrite("data", 1, 4, o); fwrite(&data_bytes, 4, 1, o);
    u64 fade_n = (u64)(fade_s * 44100.0); if (fade_n > nsamp) fade_n = nsamp;
    for (u64 i = 0; i < nsamp; i++) {
        double g = 1.0;
        if (fade_n && i >= nsamp - fade_n) g = 1.0 - (double)(i - (nsamp - fade_n)) / (double)fade_n;
        for (int c = 0; c < 2; c++) { s16 v = (s16)lrint(wav[i * 2 + c] * g); fwrite(&v, 2, 1, o); }
    }
    fclose(o);
}

/* ===================================================================== */
/* Song driver: IS addresses                                              */
/* ===================================================================== */
#define STUB_BASE 0x801bc000u
typedef struct {
    u32 init;        /* Atlus sound init */
    u32 vab_open;    /* SsVabOpenHeadWT(vh, id, spuaddr) */
    u32 vab_trans;   /* SsVabTransBlock(data, id) */
    u32 xfer_wait;   /* wait for SPU transfer complete */
    u32 play;        /* play-by-sid(sid) (a1=-1, a2=0x80, a3=1 wrapper) */
    u32 frame_cb;    /* per-frame group-volume callback */
    u32 slot_tbl;    /* container slots (24 B each) */
    u32 slot_state;  /* slot state bytes (== index when valid) */
    u32 group_tbl;   /* BGM group slots (20 B each) */
    u32 seq_tbl;     /* libseq seq pointer table */
    u32 seq_setvol;  /* SsSeqSetVol (only for --seq-vol overrides) */
    u32 nslots;      /* container slots (IS 14, EP 21) */
} Cfg;
/* Innocent Sin (SLPS-02100 Rev 1) */
static Cfg cfg = {0x80024ef0u, 0x8003b894u, 0x8003c064u, 0x8003c3d4u, 0x800255a8u, 0x80025004u,
                  0x8006D6D8u, 0x80080970u, 0x80080980u, 0x80080be0u, 0x80036184u, 14u};
/* Plain-libsnd games (Persona 1): the song is started by calling the Sony
 * libsnd API in the game exe directly, in the order the game itself uses. */
typedef struct {
    int on;
    u32 pre[4]; int npre;      /* optional calls before SsInit (no args) */
    u32 init;                  /* SsInit */
    u32 mvol;                  /* SsSetMVol(l, r) */
    u32 settable, table_addr;  /* SsSetTableSize(table, s_max, t_max) */
    u32 tickmode;              /* SsSetTickMode(mode) */
    u32 flag_on;               /* tiny setter the game calls before SsStart */
    u32 start;                 /* SsStart */
    u32 rev_type, rev_depth, rev_on;
    u32 vab_open, vab_trans, vab_wait;
    u32 seq_open, seq_vol, seq_play, seq_tbl;
    u32 smax, tmax, tick_mode_val, rtype_val, rdepth_val;
} SsCfg;
static SsCfg ss = {0};
static void load_cfg(const char *path) {
    FILE *f = fopen(path, "r"); if (!f) { perror(path); exit(1); }
    char line[256]; char k[64]; unsigned long v;
    while (fgets(line, sizeof line, f)) {
        if (sscanf(line, "%63s %lx", k, &v) != 2 || k[0] == '#') continue; /* blank/comment lines */
        if (!strcmp(k, "init")) cfg.init = v; else if (!strcmp(k, "vab_open")) cfg.vab_open = v;
        else if (!strcmp(k, "vab_trans")) cfg.vab_trans = v; else if (!strcmp(k, "xfer_wait")) cfg.xfer_wait = v;
        else if (!strcmp(k, "play")) cfg.play = v; else if (!strcmp(k, "frame_cb")) cfg.frame_cb = v;
        else if (!strcmp(k, "slot_tbl")) cfg.slot_tbl = v; else if (!strcmp(k, "slot_state")) cfg.slot_state = v;
        else if (!strcmp(k, "group_tbl")) cfg.group_tbl = v; else if (!strcmp(k, "seq_tbl")) cfg.seq_tbl = v;
        else if (!strcmp(k, "seq_setvol")) cfg.seq_setvol = v; else if (!strcmp(k, "nslots")) cfg.nslots = v;
        else if (!strcmp(k, "libsnd")) ss.on = (int)v;
        else if (!strcmp(k, "ss_pre")) { if (ss.npre < 4) ss.pre[ss.npre++] = v; }
        else if (!strcmp(k, "ss_init")) ss.init = v; else if (!strcmp(k, "ss_mvol")) ss.mvol = v;
        else if (!strcmp(k, "ss_settable")) ss.settable = v; else if (!strcmp(k, "ss_table_addr")) ss.table_addr = v;
        else if (!strcmp(k, "ss_tickmode")) ss.tickmode = v; else if (!strcmp(k, "ss_flag_on")) ss.flag_on = v;
        else if (!strcmp(k, "ss_start")) ss.start = v;
        else if (!strcmp(k, "ss_rev_type")) ss.rev_type = v; else if (!strcmp(k, "ss_rev_depth")) ss.rev_depth = v;
        else if (!strcmp(k, "ss_rev_on")) ss.rev_on = v;
        else if (!strcmp(k, "ss_vab_open")) ss.vab_open = v; else if (!strcmp(k, "ss_vab_trans")) ss.vab_trans = v;
        else if (!strcmp(k, "ss_vab_wait")) ss.vab_wait = v;
        else if (!strcmp(k, "ss_seq_open")) ss.seq_open = v; else if (!strcmp(k, "ss_seq_vol")) ss.seq_vol = v;
        else if (!strcmp(k, "ss_seq_play")) ss.seq_play = v; else if (!strcmp(k, "ss_seq_tbl")) ss.seq_tbl = v;
        else if (!strcmp(k, "ss_smax")) ss.smax = v; else if (!strcmp(k, "ss_tmax")) ss.tmax = v;
        else if (!strcmp(k, "ss_tick_mode")) ss.tick_mode_val = v;
        else if (!strcmp(k, "ss_rev_type_val")) ss.rtype_val = v; else if (!strcmp(k, "ss_rev_depth_val")) ss.rdepth_val = v;
        else fprintf(stderr, "cfg: unknown key %s\n", k);
    }
    fclose(f);
}
static u32 cget(u32 a) { return rd(a, 4); }


static u32 g_sid = 0; static int g_sid_set = 0;
static u32 g_field_a = 0; static int g_field_a_set = 0;
static u64 g_song_start_sample = 0;
/* run-length control */
static int opt_loops = 2; static double opt_tail = 10.0, opt_max = 900.0, opt_fixed = 0.0;
static double res_len = 0, res_fade = 0; static int res_ended = 0; static double res_jump[16]; static int res_njump = 0;
static const char *info_path = NULL;

static int play_song(u32 gp, double vbl_hz, int seq_vol_override) {
    u32 sp = 0x801ffe00u;
    u32 base = STUB_BASE + 0x200;
    u32 cont = cget(base + 0x00), vab0_off = cget(base + 0x04), sample0_off = cget(base + 0x08);
    u32 vab1_off = cget(base + 0x0c), seq_off = cget(base + 0x10), sample1_off = cget(base + 0x14);
    u32 sample0_size = cget(base + 0x20);
    R[28] = gp;
    run_func(cfg.init, 0, 0, 0, 0, sp, 0);
    if (verbose) fprintf(stderr, "init done: hook=%x I_MASK=%x cyc=%llu\n", hook_jmpbuf, I_MASK, (unsigned long long)cyc);
    s32 id0 = (s32)run_func(cfg.vab_open, cont + vab0_off, (u32)-1, 0x1010, 0, sp, 0);
    run_func(cfg.vab_trans, cont + sample0_off, (u32)id0, 0, 0, sp, 0);
    run_func(cfg.xfer_wait, 1, 0, 0, 0, sp, 0);
    s32 id1 = -1;
    if (vab1_off) {
        id1 = (s32)run_func(cfg.vab_open, cont + vab1_off, (u32)-1, 0x1010 + sample0_size, 0, sp, 0);
        run_func(cfg.vab_trans, cont + sample1_off, (u32)id1, 0, 0, sp, 0);
        run_func(cfg.xfer_wait, 1, 0, 0, 0, sp, 0);
    }
    if (verbose) fprintf(stderr, "vab ids %d %d\n", id0, id1);
    /* Register the container in the game's slot table (slot 1) like the
     * game's loader: state byte == index marks it valid, +0xc = base, and
     * the container's seq-size table becomes absolute seq pointers. */
    u32 nseq = cget(cont + 8), nbanks = rd(cont + 5, 1), nent = rd(cont + 6, 2);
    u32 ent_tbl = cont + 0x14 + (nseq + nbanks) * 4;
    u32 sid = 0, seq_idx = 0, fa = 0; int found = 0;
    for (u32 i = 0; i < nent; i++) {
        u32 e = ent_tbl + i * 6;
        u32 esid = rd(e, 2), eseq = rd(e + 2, 1), efa = rd(e + 4, 1);
        /* With --sid, match that entry in any group (SE groups pass
         * --field-a to disambiguate); without one, keep the BGM rule. */
        int want = g_sid_set ? (esid == g_sid && (!g_field_a_set || efa == g_field_a))
                             : (efa == (g_field_a_set ? g_field_a : 0));
        if (want) { sid = esid; seq_idx = eseq; fa = efa; found = 1; break; }
    }
    if (!found) { fprintf(stderr, "no matching entry in container\n"); return 4; }
    wr(cont + 0x14 + seq_idx * 4, cont + seq_off, 4);
    for (u32 i = 0; i < cfg.nslots; i++) wr(cfg.slot_state + i, 0xFF, 1);
    wr(cfg.slot_state + 1, 1, 1);
    wr(cfg.slot_tbl + 1 * 24 + 0xc, cont, 4);
    if (verbose) fprintf(stderr, "sid=%04x seq_idx=%u fa=%u nent=%u\n", sid, seq_idx, fa, nent);
    /* game passes sid sign-extended (lh); matters for sids >= 0x8000 */
    run_func(cfg.play, (u32)(s32)(s16)sid, 0, 0, 0, sp, 0);
    /* The game's play-by-sid stores the new seq id in the entry's own
     * group slot (20 bytes each), not always group 0. */
    int seq_id = (s8)rd(cfg.group_tbl + fa * 20, 1);
    if (seq_vol_override >= 0)
        run_func(cfg.seq_setvol, seq_id, (u32)seq_vol_override, (u32)seq_vol_override, 0, sp, 0);
    double cyc_per_frame = 33868800.0 / vbl_hz;
    u64 start = cyc; u64 k = 0;
    g_song_start_sample = start / 768;
    u64 max_cyc = start + (u64)(opt_max * 33868800.0);
    u64 end_cyc = opt_fixed > 0 ? start + (u64)(opt_fixed * 33868800.0) + 768 * 2 : 0;
    run_func(cfg.frame_cb, 0, 0, 0, 0, sp, 0);
    u32 prev_ptr = 0; int armed = 0; u64 quiet_since = 0; int ended = 0;
    while (cyc < (end_cyc ? end_cyc : max_cyc)) {
        k++;
        u64 t = start + (u64)((double)k * cyc_per_frame);
        if (t > cyc) cyc = t;
        raise_irq(0);
        deliver_irqs();
        run_func(cfg.frame_cb, 0, 0, 0, 0, sp, 0);
        if (end_cyc) continue;
        u32 sq = rd(cfg.seq_tbl + 4 * seq_id, 4);
        u32 ptr = rd(sq, 4), fl = rd(sq + 0x98, 4);
        if (verbose && k % 60 == 0) fprintf(stderr, "t=%.1f seq_id=%d sq=%x ptr=%x fl=%x armed=%d\n",
            (double)(cyc - start) / 33868800.0, seq_id, sq, ptr, fl, armed);
        double now = (double)(cyc - start) / 33868800.0;
        if (fl & 1) armed = 1;
        if (armed && !ended && !(fl & 1)) {
            ended = 1; res_ended = 1; res_len = now; quiet_since = 0;
            if (verbose) fprintf(stderr, "sequence ended at %.3fs\n", now);
        }
        if (!ended && armed && prev_ptr && ptr < prev_ptr && (fl & 1)) {
            if (res_njump < 16) res_jump[res_njump++] = now;
            if (verbose) fprintf(stderr, "loop jump %d at %.3fs\n", res_njump, now);
            if (res_njump >= opt_loops) { res_len = now; res_fade = opt_tail; end_cyc = cyc + (u64)(opt_tail * 33868800.0) + 768 * 2; }
        }
        prev_ptr = ptr;
        if (ended) { /* wait for the output to decay */
            u64 si = cyc / 768; double peak = 0;
            for (u64 q = si > 4410 ? si - 4410 : 0; q + 1 < spu_samples_done && q < si; q++) {
                double a = fabs((double)wav[q * 2]); if (a > peak) peak = a;
            }
            if (peak < 16) { if (!quiet_since) quiet_since = cyc; if (cyc - quiet_since > 33868800ull / 2) { end_cyc = cyc; break; } }
            else quiet_since = 0;
            if (now > res_len + 12.0) { end_cyc = cyc; break; }
        }
    }
    if (!end_cyc) end_cyc = cyc;
    double total = (double)(end_cyc - start) / 33868800.0;
    /* res_len = full output length (the fade tail is part of it) */
    res_len = total;
    if (opt_fixed > 0 || res_ended) res_fade = 0;
    return 0;
}

/* ---- libsnd mode ------------------------------------------------------
 * Parameter block at SS_BASE+0x200 (written by the minipsf):
 *   +0x00 VAB header address   +0x04 VAB body address
 *   +0x08 SEQ address          +0x0c SsSeqPlay play_mode
 *   +0x10 SsSeqPlay l_count    +0x14 SsSeqSetVol volume (l=r)
 */
#define SS_BASE 0x80100000u
static int play_song_ss(u32 gp, double vbl_hz) {
    u32 sp = 0x801ffe00u;
    u32 base = SS_BASE + 0x200;
    u32 vab_hdr = cget(base + 0x00), vab_body = cget(base + 0x04), seq_addr = cget(base + 0x08);
    u32 play_mode = cget(base + 0x0c), l_count = cget(base + 0x10), seq_volume = cget(base + 0x14);
    R[28] = gp;
    for (int i = 0; i < ss.npre; i++) run_func(ss.pre[i], 0, 0, 0, 0, sp, 0);
    run_func(ss.init, 0, 0, 0, 0, sp, 0);
    run_func(ss.settable, ss.table_addr, ss.smax, ss.tmax, 0, sp, 0);
    run_func(ss.tickmode, ss.tick_mode_val, 0, 0, 0, sp, 0);
    if (ss.flag_on) run_func(ss.flag_on, 0, 0, 0, 0, sp, 0);
    run_func(ss.start, 0, 0, 0, 0, sp, 0);
    if (ss.mvol) run_func(ss.mvol, 0x7f, 0x7f, 0, 0, sp, 0);
    if (ss.rev_type) run_func(ss.rev_type, ss.rtype_val, 0, 0, 0, sp, 0);
    if (ss.rev_depth) run_func(ss.rev_depth, ss.rdepth_val, ss.rdepth_val, 0, 0, sp, 0);
    if (ss.rev_on) run_func(ss.rev_on, 0, 0, 0, 0, sp, 0);
    if (verbose) fprintf(stderr, "ss init done: hook=%x I_MASK=%x cyc=%llu\n", hook_jmpbuf, I_MASK, (unsigned long long)cyc);
    s32 vid = (s32)(s16)run_func(ss.vab_open, vab_hdr, (u32)-1, 0, 0, sp, 0);
    run_func(ss.vab_trans, vab_body, (u32)vid, 0, 0, sp, 0);
    run_func(ss.vab_wait, 1, 0, 0, 0, sp, 0);
    s32 sid = (s32)(s16)run_func(ss.seq_open, seq_addr, (u32)vid, 0, 0, sp, 0);
    if (verbose) fprintf(stderr, "vab id %d seq id %d\n", vid, sid);
    if (vid < 0 || sid < 0) { fprintf(stderr, "libsnd: vab/seq open failed (%d,%d)\n", vid, sid); return 4; }
    run_func(ss.seq_vol, (u32)sid, seq_volume, seq_volume, 0, sp, 0);
    run_func(ss.seq_play, (u32)sid, play_mode, l_count, 0, sp, 0);
    double cyc_per_frame = 33868800.0 / vbl_hz;
    u64 start = cyc; u64 k = 0;
    g_song_start_sample = start / 768;
    u64 max_cyc = start + (u64)(opt_max * 33868800.0);
    u64 end_cyc = opt_fixed > 0 ? start + (u64)(opt_fixed * 33868800.0) + 768 * 2 : 0;
    u32 prev_ptr = 0; int armed = 0; u64 quiet_since = 0; int ended = 0;
    while (cyc < (end_cyc ? end_cyc : max_cyc)) {
        k++;
        u64 t = start + (u64)((double)k * cyc_per_frame);
        if (t > cyc) cyc = t;
        raise_irq(0);
        deliver_irqs();
        if (end_cyc) continue;
        u32 sq = rd(ss.seq_tbl + 4 * (u32)sid, 4);
        u32 ptr = rd(sq + 4, 4), fl = rd(sq + 0x90, 4);
        if (verbose && k % 60 == 0) fprintf(stderr, "t=%.1f seq=%d sq=%x ptr=%x fl=%x armed=%d\n",
            (double)(cyc - start) / 33868800.0, sid, sq, ptr, fl, armed);
        double now = (double)(cyc - start) / 33868800.0;
        if (fl & 1) armed = 1;
        if (armed && !ended && !(fl & 1)) { ended = 1; res_ended = 1; res_len = now; quiet_since = 0; }
        if (!ended && armed && prev_ptr && ptr < prev_ptr && (fl & 1)) {
            if (res_njump < 16) res_jump[res_njump++] = now;
            if (verbose) fprintf(stderr, "loop jump %d at %.3fs\n", res_njump, now);
            if (res_njump >= opt_loops) { res_len = now; res_fade = opt_tail; end_cyc = cyc + (u64)(opt_tail * 33868800.0) + 768 * 2; }
        }
        prev_ptr = ptr;
        if (ended) {
            u64 si = cyc / 768; double peak = 0;
            for (u64 q = si > 4410 ? si - 4410 : 0; q + 1 < spu_samples_done && q < si; q++) {
                double a = fabs((double)wav[q * 2]); if (a > peak) peak = a;
            }
            if (peak < 16) { if (!quiet_since) quiet_since = cyc; if (cyc - quiet_since > 33868800ull / 2) { end_cyc = cyc; break; } }
            else quiet_since = 0;
            if (now > res_len + 12.0) { end_cyc = cyc; break; }
        }
    }
    if (!end_cyc) end_cyc = cyc;
    res_len = (double)(end_cyc - start) / 33868800.0;
    if (opt_fixed > 0 || res_ended) res_fade = 0;
    return 0;
}

int main(int argc, char **argv) {
    if (argc < 4) { fprintf(stderr, "usage: psxdrv lib.psf mini.psf out.wav [options]\n"); return 1; }
    double vbl_hz = 53693175.0 / (3412.5 * 263.0);
    int seq_vol_override = -1; u32 entry_override = 0; const char *logpath = NULL;
    for (int i = 4; i < argc; i++) {
        if (!strcmp(argv[i], "--seconds")) opt_fixed = atof(argv[++i]);
        else if (!strcmp(argv[i], "--loops")) opt_loops = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--fade")) opt_tail = atof(argv[++i]);
        else if (!strcmp(argv[i], "--max-seconds")) opt_max = atof(argv[++i]);
        else if (!strcmp(argv[i], "--info")) info_path = argv[++i];
        else if (!strcmp(argv[i], "--cfg")) load_cfg(argv[++i]);
        else if (!strcmp(argv[i], "--sid")) { g_sid = (u32)strtoul(argv[++i], 0, 0); g_sid_set = 1; }
        else if (!strcmp(argv[i], "--field-a")) { g_field_a = (u32)strtoul(argv[++i], 0, 0); g_field_a_set = 1; }
        else if (!strcmp(argv[i], "--vbl-hz")) vbl_hz = atof(argv[++i]);
        else if (!strcmp(argv[i], "--seq-vol")) seq_vol_override = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--cpi")) cpi_x16 = (u32)(atof(argv[++i]) * 16.0 + 0.5);
        else if (!strcmp(argv[i], "--io-cost")) io_cost = (u32)atoi(argv[++i]);
        else if (!strcmp(argv[i], "--entry")) entry_override = (u32)strtoul(argv[++i], 0, 0);
        else if (!strcmp(argv[i], "--log-spu")) logpath = argv[++i];
        else if (!strcmp(argv[i], "--run-stub")) g_stub_mode = 1;
        else if (!strcmp(argv[i], "-v")) verbose = 1;
    }
    g_vbl_hz = vbl_hz;
    if (logpath) spulog = fopen(logpath, "w");
    u32 pc0 = 0, gp0 = 0, sp0 = 0;
    if (load_psf_exe(argv[1], &pc0, &gp0, &sp0, 1)) return 1;
    if (load_psf_exe(argv[2], &pc0, &gp0, &sp0, 0)) return 1;
    (void)entry_override;
    for (int i = 0; i < 24; i++) { vox[i].phase = PH_OFF; sweep_reset(&vox[i].sl, 0); sweep_reset(&vox[i].sr, 0); }
    sweep_reset(&spu_mvol_l, 0); sweep_reset(&spu_mvol_r, 0);
    R[28] = gp0; R[30] = R[29] = 0x801fff00u;
    if (g_stub_mode) {
        /* Execute the PSF stub entry code as-is (init, VAB upload, slot
         * registration, play wrapper, manual VBlank tick loop). The stub
         * paces itself by polling GPUSTAT bit31; no IRQ delivery. */
        double secs = opt_fixed > 0 ? opt_fixed : 30.0;
        u64 budget = (u64)(secs * 33868800.0), guard = 0;
        R[28] = gp0; R[30] = R[29] = 0x80200000u; R[31] = RET_MAGIC;
        PC = pc0; NPC = pc0 + 4; ld_reg = 0;
        u64 frame_cyc = (u64)(33868800.0 / g_vbl_hz), next_irq = frame_cyc;
        while (cyc < budget) {
            cpu_step();
            if (cyc >= next_irq) { raise_irq(0); deliver_irqs(); next_irq += frame_cyc; }
            if (++guard > 4000000000ull) { fprintf(stderr, "stub runaway at %08x\n", PC); break; }
        }
        spu_sync();
        write_wav(argv[3], spu_samples_done, 0);
        fprintf(stderr, "wrote %s (stub mode, %.2fs, %llu instr)\n", argv[3],
                (double)spu_samples_done / 44100.0, (unsigned long long)instr_count);
        return 0;
    }
    int rc = ss.on ? play_song_ss(gp0, vbl_hz) : play_song(gp0, vbl_hz, seq_vol_override);
    if (rc) return rc;
    u64 n = (u64)(res_len * 44100.0);
    cyc = (g_song_start_sample + n + 2) * 768; spu_sync();
    if (g_song_start_sample + n > spu_samples_done) n = spu_samples_done - g_song_start_sample;
    memmove(wav, wav + g_song_start_sample * 2, n * 4);
    write_wav(argv[3], n, res_fade);
    fprintf(stderr, "wrote %s (%.2fs, fade %.1fs, %s, %llu instr)\n", argv[3], (double)n / 44100.0, res_fade,
            res_ended ? "ends" : (res_njump ? "loops" : "fixed"), (unsigned long long)instr_count);
    if (info_path) {
        FILE *f = fopen(info_path, "w");
        if (f) {
            fprintf(f, "length_s\t%.3f\nfade_s\t%.1f\nended\t%d\nloop_jumps\t%d\n", (double)n / 44100.0, res_fade, res_ended, res_njump);
            for (int i = 0; i < res_njump; i++) fprintf(f, "jump%d_s\t%.3f\n", i + 1, res_jump[i]);
            fclose(f);
        }
    }
    if (spulog) fclose(spulog);
    return 0;
}
