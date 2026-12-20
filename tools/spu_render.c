/* SPDX-License-Identifier: GPL-3.0-or-later */
/* SPU voice renderer v2: faithful DuckStation-style SPU voice processing
 * (algorithms after psxspx / DuckStation GPL-3.0 SPU implementation:
 * Gaussian interpolation, counter-accumulator ADSR envelopes, on-the-fly
 * ADPCM decode with predictor carry-over at loops, full reverb network).
 * Original C implementation for this rip; see FORMAT.md.
 *
 * Input (little-endian), dumped by render_flac.py:
 *   char magic[4] "SPU3", u32 n_voices, u32 pool_bytes,
 *   f64 total_seconds, f64 fade_seconds,
 *   i16 vLOUT, i16 vROUT, u32 reverb_on, u16 revregs[32]
 *   per voice:
 *     f64 start_sec, f64 release_sec, f64 ratio
 *     f32 vol_l, f32 vol_r (signed, -1..1; SPU level = float * 32768)
 *     u16 adsr1, u16 adsr2, u8 reverb_send (tone mode bit2), u8 pad[3]
 *     i32 pcm_off (ADPCM byte offset in pool), i32 pcm_len (ADPCM bytes)
 *     i32 loop_start (unused), i32 loop_end (unused)
 *     u32 n_bend
 *     bend_count x (f64 sec, f64 ratio)
 *     u32 n_vol_events
 *     vol_count x (f64 sec, f32 vol_l, f32 vol_r)
 *   then ADPCM pool bytes.
 * Output: WAV (argv[2]), peak-normalized to 0.95 if above, linear fade
 * over the last fade_seconds.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <math.h>

#include "gauss_table.h"

static int32_t clamp16s(int32_t v) { return v < -32768 ? -32768 : (v > 32767 ? 32767 : v); }
static int16_t trunc16(int32_t v) { return (int16_t)(uint16_t)v; }
static int32_t apply_vol(int32_t sample, int32_t vol) { return (sample * vol) >> 15; }

/* ---------------- Volume envelope (counter accumulator) ---------------- */
typedef struct {
    uint32_t counter;
    uint16_t counter_increment;
    int16_t step;
    uint8_t rate;
    int decreasing, exponential, phase_invert;
} VolEnv;

static void env_reset(VolEnv *e, uint8_t rate_, uint8_t rate_mask, int decreasing_, int exponential_, int phase_invert_) {
    e->rate = rate_;
    e->decreasing = decreasing_;
    e->exponential = exponential_;
    e->phase_invert = phase_invert_ && !(decreasing_ && exponential_);
    e->counter = 0;
    e->counter_increment = 0x8000;
    int base_step = 7 - (rate_ & 3);
    int16_t st = ((decreasing_ ^ e->phase_invert) | (decreasing_ & exponential_)) ? (int16_t)~base_step : (int16_t)base_step;
    if (rate_ < 44) {
        st = (int16_t)(st << (11 - (rate_ >> 2)));
    } else if (rate_ >= 48) {
        e->counter_increment >>= ((rate_ >> 2) - 11);
        if ((rate_ & rate_mask) != rate_mask && e->counter_increment == 0)
            e->counter_increment = 1;
    }
    e->step = st;
}

static int env_tick(VolEnv *e, int16_t *level_) {
    uint32_t this_increment = e->counter_increment;
    int32_t this_step = e->step;
    int32_t level = *level_;
    if (e->exponential) {
        if (e->decreasing) {
            this_step = (int32_t)(((int64_t)this_step * level) >> 15);
        } else if (level >= 0x6000) {
            if (e->rate < 40) this_step >>= 2;
            else if (e->rate >= 44) this_increment >>= 2;
            else { this_step >>= 1; this_increment >>= 1; }
        }
    }
    e->counter += this_increment;
    if (!(e->counter & 0x8000))
        return 1;
    e->counter = 0;
    int32_t new_level = level + this_step;
    if (!e->decreasing) {
        if (new_level < -32768) new_level = -32768;
        if (new_level > 32767) new_level = 32767;
        *level_ = (int16_t)new_level;
        return new_level != (this_step < 0 ? -32768 : 32767);
    } else {
        if (e->phase_invert) {
            if (new_level < -32768) new_level = -32768;
            if (new_level > 0) new_level = 0;
        } else {
            if (new_level < 0) new_level = 0;
        }
        *level_ = (int16_t)new_level;
        return new_level == 0;
    }
}

/* ---------------- Reverb ---------------- */
static const int32_t kResampleCoeff[20] = {
    -0x0001, 0x0002, -0x000A, 0x0023, -0x0067, 0x010A, -0x0268, 0x0534, -0x0B90, 0x2806,
    0x2806, -0x0B90, 0x0534, -0x0268, 0x010A, -0x0067, 0x0023, -0x000A, 0x0002, -0x0001};

typedef struct {
    int16_t rev[32];
    int16_t vLOUT, vROUT;
    int master_on;
    uint32_t base, current;
    int16_t ram[512 * 1024 / 2];
    int16_t downbuf[2][128];
    int16_t upbuf[2][64];
    uint32_t pos;
} Reverb;

static uint32_t reverb_mem_addr(Reverb *r, uint32_t address) {
    const uint32_t MASK = (512 * 1024 - 1) / 2;
    uint32_t offset = r->current + (address & MASK);
    offset += r->base & (uint32_t)((int32_t)(offset << 13) >> 31);
    return (offset & MASK) * 2u;
}
static int16_t reverb_read(Reverb *r, uint32_t address, int32_t offset) {
    uint32_t real = reverb_mem_addr(r, (address << 2) + (uint32_t)offset);
    return r->ram[real / 2];
}
static void reverb_write(Reverb *r, uint32_t address, int16_t data) {
    uint32_t real = reverb_mem_addr(r, address << 2);
    r->ram[real / 2] = data;
}
static int32_t iiasm_fn(Reverb *r, int16_t insamp) {
    if (r->rev[2] == -32768)
        return insamp == -32768 ? 0 : (int32_t)insamp * -65536;
    return (int32_t)insamp * (32768 - r->rev[2]);
}
static int32_t neg_fn(int32_t samp) { return samp == -32768 ? 0x7FFF : -samp; }

static void process_reverb(Reverb *r, int32_t left_in, int32_t right_in, int32_t *left_out, int32_t *right_out) {
    int32_t in[2] = {left_in, right_in};
    for (int ch = 0; ch < 2; ch++) {
        int16_t v = trunc16(in[ch]);
        r->downbuf[ch][r->pos] = v;
        r->downbuf[ch][r->pos | 0x40] = v;
    }
    int32_t out[2];
    if (r->pos & 1u) {
        int32_t downsampled[2];
        for (int ch = 0; ch < 2; ch++) {
            const int16_t *src = &r->downbuf[ch][(r->pos - 38) & 0x3F];
            int64_t acc = 0;
            for (int k = 0; k < 20; k++)
                acc += (int64_t)kResampleCoeff[k] * src[2 * k];
            acc += (int64_t)0x4000 * src[19];
            downsampled[ch] = clamp16s((int32_t)(acc >> 15));
        }
        for (int ch = 0; ch < 2; ch++) {
            if (r->master_on) {
                int32_t IIR_INPUT_A = clamp16s((int32_t)(((((int32_t)reverb_read(r, r->rev[16 + (ch ^ 0)], 0) * r->rev[7]) >> 14) +
                                                        (((int32_t)downsampled[ch] * r->rev[30 + ch]) >> 14)) >> 1));
                int32_t IIR_INPUT_B = clamp16s((int32_t)(((((int32_t)reverb_read(r, r->rev[24 + (ch ^ 1)], 0) * r->rev[7]) >> 14) +
                                                        (((int32_t)downsampled[ch] * r->rev[30 + ch]) >> 14)) >> 1));
                int32_t IIR_A = clamp16s((int32_t)(((((int32_t)IIR_INPUT_A * r->rev[2]) >> 14) +
                                                    (iiasm_fn(r, reverb_read(r, r->rev[10 + ch], -1)) >> 14)) >> 1));
                int32_t IIR_B = clamp16s((int32_t)(((((int32_t)IIR_INPUT_B * r->rev[2]) >> 14) +
                                                    (iiasm_fn(r, reverb_read(r, r->rev[18 + ch], -1)) >> 14)) >> 1));
                reverb_write(r, r->rev[10 + ch], trunc16(IIR_A));
                reverb_write(r, r->rev[18 + ch], trunc16(IIR_B));
            }
            int32_t ACC = (((int32_t)reverb_read(r, r->rev[12 + ch], 0) * r->rev[3]) >> 14) +
                          (((int32_t)reverb_read(r, r->rev[14 + ch], 0) * r->rev[4]) >> 14) +
                          (((int32_t)reverb_read(r, r->rev[20 + ch], 0) * r->rev[5]) >> 14) +
                          (((int32_t)reverb_read(r, r->rev[22 + ch], 0) * r->rev[6]) >> 14);
            int32_t FB_A = reverb_read(r, (uint32_t)(r->rev[26 + ch] - r->rev[0]), 0);
            int32_t FB_B = reverb_read(r, (uint32_t)(r->rev[28 + ch] - r->rev[1]), 0);
            int32_t MDA = clamp16s((ACC + ((FB_A * neg_fn(r->rev[8])) >> 14)) >> 1);
            int32_t MDB = clamp16s(FB_A + ((((MDA * r->rev[8]) >> 14) + ((FB_B * neg_fn(r->rev[9])) >> 14)) >> 1));
            int16_t upv = trunc16(clamp16s(FB_B + ((MDB * r->rev[9]) >> 15)));
            r->upbuf[ch][(r->pos >> 1) | 0x20] = upv;
            r->upbuf[ch][r->pos >> 1] = upv;
            if (r->master_on) {
                reverb_write(r, r->rev[26 + ch], trunc16(MDA));
                reverb_write(r, r->rev[28 + ch], trunc16(MDB));
            }
        }
        r->current = (r->current + 1) & 0x3FFFFu;
        if (r->current == 0)
            r->current = r->base;
        for (int ch = 0; ch < 2; ch++) {
            const int16_t *src = &r->upbuf[ch][((r->pos >> 1) - 19) & 0x1F];
            int64_t acc = 0;
            for (int k = 0; k < 20; k++)
                acc += (int64_t)kResampleCoeff[k] * src[k];
            out[ch] = clamp16s((int32_t)(acc >> 14));
        }
    } else {
        size_t idx = (((r->pos >> 1) - 19) & 0x1F) + 9;
        out[0] = r->upbuf[0][idx];
        out[1] = r->upbuf[1][idx];
    }
    r->pos = (r->pos + 1) & 0x3F;
    *left_out = apply_vol(out[0], r->vLOUT);
    *right_out = apply_vol(out[1], r->vROUT);
}

/* ---------------- Voice ---------------- */
enum { PH_OFF, PH_ATTACK, PH_DECAY, PH_SUSTAIN, PH_RELEASE };

typedef struct {
    double start, release, ratio;
    float vol_l_f, vol_r_f;
    uint16_t adsr1, adsr2;
    const uint8_t *pcm;
    int32_t pcm_len;
    int32_t pool_off;
    uint32_t n_bend;
    double *bend_sec, *bend_ratio;
    uint32_t n_vol;
    double *vol_sec;
    float *vol_l_e, *vol_r_e;
    int reverb_send;
    /* runtime */
    uint32_t addr; /* 8-byte units */
    uint32_t repeat_addr;
    uint32_t counter_bits;
    int16_t cur_samples[31];
    int16_t last_samples[2];
    uint8_t flags;
    int has_samples;
    int phase;
    int16_t adsr_level;
    VolEnv env;
    int16_t left_level, right_level;
    int started, released;
} Voice;

static void adsr_reset_env(Voice *v) {
    uint32_t a1 = v->adsr1, a2 = v->adsr2;
    switch (v->phase) {
        case PH_OFF: env_reset(&v->env, 0, 0, 0, 0, 0); break;
        case PH_ATTACK: env_reset(&v->env, (uint8_t)((a1 >> 8) & 0x7F), 0x7F, 0, (a1 >> 15) & 1, 0); break;
        case PH_DECAY: env_reset(&v->env, (uint8_t)(((a1 >> 4) & 0xF) << 2), 0x1F << 2, 1, 1, 0); break;
        case PH_SUSTAIN: env_reset(&v->env, (uint8_t)((a2 >> 6) & 0x7F), 0x7F, (a2 >> 14) & 1, (a2 >> 15) & 1, 0); break;
        case PH_RELEASE: env_reset(&v->env, (uint8_t)((a2 & 0x1F) << 2), 0x1F << 2, 1, (a2 >> 5) & 1, 0); break;
    }
}
static int adsr_target(Voice *v) {
    if (v->phase == PH_ATTACK) return 32767;
    if (v->phase == PH_DECAY) {
        int t = (((v->adsr1 & 0xF) + 1) * 0x800);
        return t > 32767 ? 32767 : t;
    }
    return 0;
}
static void tick_adsr(Voice *v) {
    if (v->env.counter_increment > 0)
        env_tick(&v->env, &v->adsr_level);
    if (v->phase != PH_SUSTAIN && v->phase != PH_OFF) {
        int target = adsr_target(v);
        int reached = v->env.decreasing ? (v->adsr_level <= target) : (v->adsr_level >= target);
        if (reached) {
            if (v->phase == PH_ATTACK) v->phase = PH_DECAY;
            else if (v->phase == PH_DECAY) v->phase = PH_SUSTAIN;
            else if (v->phase == PH_RELEASE) v->phase = PH_OFF;
            adsr_reset_env(v);
        }
    }
}
static void key_on(Voice *v) {
    v->addr = 0;
    v->counter_bits = 0;
    v->adsr_level = 0;
    v->last_samples[0] = v->last_samples[1] = 0;
    v->cur_samples[28] = v->cur_samples[29] = v->cur_samples[30] = 0;
    v->has_samples = 0;
    v->flags = 0;
    v->phase = PH_ATTACK;
    adsr_reset_env(v);
}
static void key_off(Voice *v) {
    if (v->phase == PH_OFF || v->phase == PH_RELEASE) return;
    v->phase = PH_RELEASE;
    adsr_reset_env(v);
}
static void force_off(Voice *v) {
    if (v->phase == PH_OFF) return;
    v->adsr_level = 0;
    v->phase = PH_OFF;
}
static void decode_block(Voice *v, const uint8_t *blk) {
    static const int pos_tab[5] = {0, 60, 115, 98, 122};
    static const int neg_tab[5] = {0, 0, -52, -55, -60};
    v->cur_samples[2] = v->cur_samples[30];
    v->cur_samples[1] = v->cur_samples[29];
    v->cur_samples[0] = v->cur_samples[28];
    uint8_t shift = blk[0] & 0xF;
    if (shift > 12) shift = 9;
    uint8_t filt = (blk[0] >> 4) & 7;
    if (filt > 4) filt = 4;
    int32_t fpos = pos_tab[filt], fneg = neg_tab[filt];
    int16_t last0 = v->last_samples[0], last1 = v->last_samples[1];
    for (int i = 0; i < 28; i++) {
        uint8_t byte = blk[2 + i / 2];
        int nib = (i & 1) ? (byte >> 4) : (byte & 0xF);
        if (nib >= 8) nib -= 16;
        int32_t s = ((nib << 12) >> shift) + ((last0 * fpos) >> 6) + ((last1 * fneg) >> 6);
        s = clamp16s(s);
        last1 = last0;
        v->cur_samples[3 + i] = (int16_t)s;
        last0 = (int16_t)s;
    }
    v->last_samples[0] = last0;
    v->last_samples[1] = last1;
    v->flags = blk[1];
}
static int32_t interpolate_voice(Voice *v) {
    uint32_t idx = (v->counter_bits >> 4) & 0xFF;
    uint32_t sidx = (v->counter_bits >> 12) & 0x1F;
    uint32_t s = 3 + sidx;
    int32_t out = (int32_t)kGauss[0xFF - idx] * v->cur_samples[s - 3];
    out += (int32_t)kGauss[0x1FF - idx] * v->cur_samples[s - 2];
    out += (int32_t)kGauss[0x100 + idx] * v->cur_samples[s - 1];
    out += (int32_t)kGauss[idx] * v->cur_samples[s];
    return out >> 15;
}

/* ---------------- file IO helpers ---------------- */
static uint32_t rd32(FILE *f) { uint32_t v; if (fread(&v, 4, 1, f) != 1) v = 0; return v; }
static uint16_t rd16(FILE *f) { uint16_t v; if (fread(&v, 2, 1, f) != 1) v = 0; return v; }
static double rd64(FILE *f) { double v; if (fread(&v, 8, 1, f) != 1) v = 0; return v; }
static float rd32f(FILE *f) { float v; if (fread(&v, 4, 1, f) != 1) v = 0; return v; }

int main(int argc, char **argv) {
    if (argc < 3) { fprintf(stderr, "usage: spu_render in.bin out.wav\n"); return 1; }
    FILE *f = fopen(argv[1], "rb");
    if (!f) { perror("open in"); return 1; }
    uint32_t magic = rd32(f);
    if (magic != 0x33555053u) { fprintf(stderr, "bad magic (want SPU3)\n"); return 1; }
    uint32_t n_voices = rd32(f);
    uint32_t pool_bytes = rd32(f);
    double total_sec = rd64(f);
    double fade_sec = rd64(f);
    int16_t vLOUT = (int16_t)rd16(f);
    int16_t vROUT = (int16_t)rd16(f);
    uint32_t reverb_on = rd32(f);
    Reverb rev;
    memset(&rev, 0, sizeof(rev));
    for (int i = 0; i < 32; i++) rev.rev[i] = (int16_t)rd16(f);
    rev.vLOUT = vLOUT; rev.vROUT = vROUT; rev.master_on = reverb_on != 0;
    Voice *voices = calloc(n_voices, sizeof(Voice));
    for (uint32_t i = 0; i < n_voices; i++) {
        Voice *v = &voices[i];
        v->start = rd64(f); v->release = rd64(f); v->ratio = rd64(f);
        v->vol_l_f = rd32f(f); v->vol_r_f = rd32f(f);
        v->adsr1 = rd16(f); v->adsr2 = rd16(f);
        v->reverb_send = fgetc(f) != 0; fseek(f, 3, SEEK_CUR);
        int32_t pcm_off = (int32_t)rd32(f);
        v->pcm_len = (int32_t)rd32(f);
        (void)rd32(f); (void)rd32(f); /* loop_start/loop_end unused (flag-driven) */
        v->n_bend = rd32(f);
        v->bend_sec = malloc(sizeof(double) * (v->n_bend + 1));
        v->bend_ratio = malloc(sizeof(double) * (v->n_bend + 1));
        for (uint32_t b = 0; b < v->n_bend; b++) {
            v->bend_sec[b] = rd64(f);
            v->bend_ratio[b] = rd64(f);
        }
        v->n_vol = rd32(f);
        v->vol_sec = malloc(sizeof(double) * (v->n_vol + 1));
        v->vol_l_e = malloc(sizeof(float) * (v->n_vol + 1));
        v->vol_r_e = malloc(sizeof(float) * (v->n_vol + 1));
        for (uint32_t b = 0; b < v->n_vol; b++) {
            v->vol_sec[b] = rd64(f);
            v->vol_l_e[b] = rd32f(f);
            v->vol_r_e[b] = rd32f(f);
        }
        v->pool_off = pcm_off;
    }
    uint8_t *pool = malloc(pool_bytes + 256);
    memset(pool + pool_bytes, 0, 256);
    if (fread(pool, 1, pool_bytes, f) != pool_bytes) { fprintf(stderr, "short pool\n"); return 1; }
    fclose(f);
    for (uint32_t i = 0; i < n_voices; i++) {
        voices[i].pcm = pool + voices[i].pool_off;
        float vl = voices[i].vol_l_f, vr = voices[i].vol_r_f;
        if (vl < -1) vl = -1; if (vl > 1) vl = 1;
        if (vr < -1) vr = -1; if (vr > 1) vr = 1;
        voices[i].left_level = (int16_t)(int32_t)(vl * 32766.0f) & ~1;
        voices[i].right_level = (int16_t)(int32_t)(vr * 32766.0f) & ~1;
    }

    long n_total = (long)(total_sec * 44100.0);
    int32_t *mix = calloc((size_t)n_total * 2, sizeof(int32_t));
    int32_t *revin = calloc((size_t)n_total * 2, sizeof(int32_t));
    /* Precompute per-voice start/release sample indices and bend step changes */
    for (uint32_t vi = 0; vi < n_voices; vi++) {
        Voice *v = &voices[vi];
        long start = (long)(v->start * 44100.0);
        long rel = (long)(v->release * 44100.0);
        if (start < 0) start = 0;
        if (start >= n_total) continue;
        key_on(v);
        uint32_t bend_idx = 0;
        uint32_t vol_idx = 0;
        double ratio = v->ratio;
        int released = 0;
        for (long s = start; s < n_total; s++) {
            double t = s / 44100.0;
            while (bend_idx < v->n_bend && t >= v->bend_sec[bend_idx]) {
                ratio = v->bend_ratio[bend_idx++];
            }
            while (vol_idx < v->n_vol && t >= v->vol_sec[vol_idx]) {
                float vl = v->vol_l_e[vol_idx], vr = v->vol_r_e[vol_idx];
                if (vl < -1) vl = -1; if (vl > 1) vl = 1;
                if (vr < -1) vr = -1; if (vr > 1) vr = 1;
                v->left_level = (int16_t)(int32_t)(vl * 32766.0f) & ~1;
                v->right_level = (int16_t)(int32_t)(vr * 32766.0f) & ~1;
                vol_idx++;
            }
            if (!released && s >= rel) { key_off(v); released = 1; }
            if (v->phase == PH_OFF) break;
            if (!v->has_samples) {
                uint32_t byte_off = v->addr * 8;
                static const uint8_t zero_block[16] = {0};
                const uint8_t *blk = (byte_off + 16 <= (uint32_t)v->pcm_len) ? v->pcm + byte_off : zero_block;
                decode_block(v, blk);
                v->has_samples = 1;
                if (v->flags & 0x04) v->repeat_addr = v->addr;
            }
            int32_t sample = interpolate_voice(v);
            int32_t vol = apply_vol(sample, v->adsr_level);
            if (v->phase != PH_OFF) tick_adsr(v);
            /* pitch advance */
            uint32_t step = (uint32_t)(ratio * 4096.0);
            if (step > 0x3FFF) step = 0x3FFF;
            v->counter_bits += step;
            uint32_t sidx = (v->counter_bits >> 12) & 0x1F;
            int stop_after = 0;
            if (sidx >= 28) {
                v->counter_bits -= (28u << 12);
                v->has_samples = 0;
                v->addr += 2;
                if (v->flags & 0x01) {
                    if (v->flags & 0x02) {
                        v->addr = v->repeat_addr & ~1u;
                    } else {
                        /* DS SampleVoice: ForceOff happens after the
                         * current sample's volume was computed, and the
                         * sample is still mixed. Emit then stop. */
                        force_off(v);
                        v->addr = v->repeat_addr & ~1u;
                        stop_after = 1;
                    }
                }
            }
            if (vol != 0) {
                int32_t left = apply_vol(vol, v->left_level);
                int32_t right = apply_vol(vol, v->right_level);
                mix[s * 2] += left;
                mix[s * 2 + 1] += right;
                if (v->reverb_send) {
                    revin[s * 2] += left;
                    revin[s * 2 + 1] += right;
                }
            }
            if (stop_after) break;
        }
    }
    /* output with reverb + main volume + fade + normalize */
    int32_t *fin = calloc((size_t)n_total * 2, sizeof(int32_t));
    long fade_n = (long)(fade_sec * 44100.0);
    if (fade_n > n_total) fade_n = n_total;
    double peak = 0;
    for (long s = 0; s < n_total; s++) {
        int32_t rev_l = 0, rev_r = 0;
        int32_t rl = clamp16s(revin[s * 2]);
        int32_t rr = clamp16s(revin[s * 2 + 1]);
        if (rev.master_on || vLOUT || vROUT)
            process_reverb(&rev, rl, rr, &rev_l, &rev_r);
        int32_t lsum = clamp16s(mix[s * 2] + rev_l);
        int32_t rsum = clamp16s(mix[s * 2 + 1] + rev_r);
        /* SsSetMasterVol(127,127) writes 16383 to the SPU main volume
         * registers: fixed-volume level = 16383*2 = 32766 (unity). */
        int32_t lo = apply_vol(lsum, 32766);
        int32_t ro = apply_vol(rsum, 32766);
        double fade = 1.0;
        if (fade_n > 0 && s >= n_total - fade_n)
            fade = 1.0 - (double)(s - (n_total - fade_n)) / (double)fade_n;
        fin[s * 2] = (int32_t)(lo * fade);
        fin[s * 2 + 1] = (int32_t)(ro * fade);
        double a = fabs((double)fin[s * 2]), b = fabs((double)fin[s * 2 + 1]);
        if (a > peak) peak = a;
        if (b > peak) peak = b;
    }
    /* No peak normalization: the hardware saturates the voice sum at
     * 16 bits (handled above) and writes int16 output directly. */
    double scale = 1.0;
    (void)peak;
    FILE *o = fopen(argv[2], "wb");
    if (!o) { perror("open out"); return 1; }
    uint32_t data_bytes = (uint32_t)(n_total * 2 * 2);
    fwrite("RIFF", 1, 4, o);
    uint32_t riff = 36 + data_bytes; fwrite(&riff, 4, 1, o);
    fwrite("WAVEfmt ", 1, 8, o);
    uint32_t fmtsz = 16; fwrite(&fmtsz, 4, 1, o);
    uint16_t fmt = 1, ch = 2; fwrite(&fmt, 2, 1, o); fwrite(&ch, 2, 1, o);
    uint32_t rate = 44100; fwrite(&rate, 4, 1, o);
    uint32_t brate = 176400; fwrite(&brate, 4, 1, o);
    uint16_t balign = 4, bits = 16; fwrite(&balign, 2, 1, o); fwrite(&bits, 2, 1, o);
    fwrite("data", 1, 4, o); fwrite(&data_bytes, 4, 1, o);
    for (long i = 0; i < n_total * 2; i++) {
        double x = fin[i] * scale;
        if (x > 32767) x = 32767;
        if (x < -32768) x = -32768;
        int16_t val = (int16_t)lrint(x);
        fwrite(&val, 2, 1, o);
    }
    fclose(o);
    fprintf(stderr, "peak=%.1f scale=%.4f samples=%ld\n", peak, scale, n_total);
    return 0;
}
