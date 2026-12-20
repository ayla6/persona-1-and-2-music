# SPDX-License-Identifier: GPL-3.0-or-later
"""Render BGM songs to FLAC using a Python voice resolver + C SPU renderer.

Python: parses container/SEQ/VAB, resolves note-ons to voices (tone
matching per libseq, pitch from root/fine/bend, vol/pan from tone/program/
channel state at note-on), dumps voices + decoded sample PCM to a binary
file. C (spu_render.c): per-sample ADSR envelopes, pitch, looping, mixing.

Usage: render_flac.py <disc.bin> <bgm.tsv> <outdir> [--only-sid 0xXXXX]
       [--loops 2] [--fade-s 10] [--max-seconds N] [--keep-wav]
"""
from __future__ import annotations

import argparse
import math
import struct
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from adpcm import decode  # noqa: E402
from disc import Image  # noqa: E402
from inventory import positions  # noqa: E402
from parse_container import parse  # noqa: E402
from parse_seq import parse_seq  # noqa: E402
from parse_vab import parse_vab  # noqa: E402

C_RENDERER = Path(__file__).parent / "spu_render"
RATE = 44100

# Reverb mode 4 register values (rev[0..31] for IO regs 0x1f801dc0..0x1f801dff),
# extracted from the games' libsnd reverb tables (identical in IS and EP exes).
MODE4_REV = [0x00e3,0x00a9,0x6f60,0x4fa8,0xbce0,0x4510,0xbef0,0xa680,0x5680,0x52c0,
             0x0dfb,0x0b58,0x0d09,0x0a3c,0x0bd9,0x0973,0x0b59,0x08da,0x08d9,0x05e9,
             0x07ec,0x04b0,0x06ef,0x03d2,0x05ea,0x031d,0x031c,0x0238,0x0154,0x00aa,
             0x8000,0x8000]


def _s32(x):
    x &= 0xFFFFFFFF
    return x - 0x100000000 if x & 0x80000000 else x


def reverb_out_vol(depth: int) -> int:
    # SsSetReverbDepth (IS 0x80037224) fixed-point: value stored to vLOUT/vROUT.
    c = _s32(0x81020409)
    v = _s32((depth << 15) - depth)
    hi = _s32((v * c) >> 32)
    r = _s32(((hi + v) >> 6) - (v >> 31))
    return r & 0xFFFF


def _s16(u: int) -> int:
    u &= 0xFFFF
    return u - 0x10000 if u & 0x8000 else u


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("disc")
    ap.add_argument("bgm_tsv")
    ap.add_argument("outdir")
    ap.add_argument("--only-sid", default="")
    ap.add_argument("--loops", type=int, default=2)
    ap.add_argument("--fade-s", type=float, default=10.0)
    ap.add_argument("--max-seconds", type=float, default=0.0)
    ap.add_argument("--keep-wav", action="store_true")
    ap.add_argument("--seq-lr", type=int, default=-1,
                    help="SsSeqSetVol L=R (-1 = container entry field_b, as the game does)")
    ap.add_argument("--rev-depth-l", type=int, default=55)
    ap.add_argument("--rev-depth-r", type=int, default=55)
    ap.add_argument("--tick-hz", type=float, default=0.0,
                    help="quantize event times to this driver tick rate (0=exact)")
    args = ap.parse_args()
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    im = Image(args.disc)
    by_index = {f.index: f for f in im.files()}
    rows = [ln.split("\t") for ln in Path(args.bgm_tsv).read_text(encoding="utf-8").splitlines()[1:] if ln]
    only = int(args.only_sid, 0) if args.only_sid else None
    cont_cache: dict[tuple[int, int], bytes] = {}
    for r in rows:
        sid = int(r[1])
        if only is not None and sid != only:
            continue
        fidx = int(r[2][1:])
        entry_n = int(r[3])
        key = (fidx, entry_n)
        if key not in cont_cache:
            data = im.file_data(by_index[fidx])
            pos = positions(data)
            p = pos[entry_n]
            size = struct.unpack_from("<I", data, p + 4)[0]
            cont_cache[key] = data[p + 8 : p + size]
        body = cont_cache[key]
        c = parse(body)
        ent = next(e for e in c.entries if e.sid == sid and e.field_a == 0)
        SEQ_LR[0] = SEQ_LR[1] = args.seq_lr if args.seq_lr >= 0 else ent.field_b
        vinfo = c.vabs[ent.bank]
        vh = body[vinfo.offset : vinfo.offset + vinfo.header_size]
        vab = parse_vab(vh, vinfo.sample_size)
        blk = body[c.seq_offsets[ent.seq_index] : c.seq_offsets[ent.seq_index] + c.seq_sizes[ent.seq_index]]
        seq = parse_seq(blk)

        # ADPCM pool: raw sample bytes (bank header 4 bytes skipped), 64-byte
        # zero gap after each sample for safe fetch past the end block.
        pool_parts = []
        pool_index: dict[int, tuple[int, int, int | None, int | None, int]] = {}
        off = 4
        for sample_id in range(1, vab.n_samples + 1):
            ln = vab.sample_lengths[sample_id]
            raw = body[vinfo.sample_offset + off : vinfo.sample_offset + off + ln]
            dec = decode(raw)
            off += ln
            start = sum(len(p) for p in pool_parts)
            pool_parts.append(raw + bytes(64))
            pool_index[sample_id] = (start, ln, dec.loop_start, dec.loop_end, dec.end_flag, len(dec.samples))
        pool = b"".join(pool_parts)

        voices, total_sec = resolve_voices(seq, vab, args.loops, args.max_seconds or None, pool_index, pool, args.tick_hz)

        render_sec = total_sec * args.loops
        bin_path = outdir / f".{sid:04x}.bin"
        wav_path = outdir / f"{sid:04x}_{c.name}.wav"
        with open(bin_path, "wb") as f:
            f.write(struct.pack("<4sII", b"SPU3", len(voices), len(pool)))
            f.write(struct.pack("<ddhhI", render_sec, args.fade_s,
                                _s16(reverb_out_vol(args.rev_depth_l)),
                                _s16(reverb_out_vol(args.rev_depth_r)), 1))
            f.write(struct.pack("<32H", *MODE4_REV))
            for v in voices:
                pcm_off, pcm_len, ls, le, end_flag, _ns = pool_index[v["sample_id"]]
                f.write(struct.pack("<dddffHHB3siiiiI",
                                    v["start"], v["release"] if v["release"] is not None else render_sec,
                                    v["ratio"], v["vol_l"], v["vol_r"], v["adsr1"], v["adsr2"],
                                    1 if v["reverb"] else 0, b"\0\0\0",
                                    pcm_off, pcm_len,
                                    ls if ls is not None else -1, le if le is not None else -1,
                                    len(v["bend"])))
                for bt, br in v["bend"]:
                    f.write(struct.pack("<dd", bt, br))
                f.write(struct.pack("<I", len(v["vol_events"])))
                for vt, vl, vr in v["vol_events"]:
                    f.write(struct.pack("<dff", vt, vl, vr))
            f.write(pool)
        subprocess.run([str(C_RENDERER), str(bin_path), str(wav_path)], check=True)
        bin_path.unlink()
        flac_path = outdir / f"{sid:04x}_{c.name}.flac"
        if flac_path.exists() and only is None:
            wav_path.unlink(missing_ok=True)
            print(f"{sid:#06x} {c.name}: skip (exists)", flush=True)
            continue
        subprocess.run(["flac", "-f", "-s", str(wav_path), "-o", str(flac_path)], check=True)
        if not args.keep_wav:
            wav_path.unlink()
        print(f"{sid:#06x} {c.name}: {render_sec:.1f}s voices={len(voices)}", flush=True)


# ---- Exact libsnd/libseq driver math (transpiled from SLPS_021.00) ----
# Volume/pan note-on path: 0x80039ac4 (duplicate 0x8003a184); pitch core:
# 0x80039998 with semitone/fine tables in the exe at 0x80070134/0x8007014c
# (= trunc(32768*2**(i/12)) / trunc(32768*2**(i/1536))); pitch bend:
# 0x8003a654 (uses bend-event MSB only, per-tone ranges); voice allocator:
# 0x800394a4; reverb send = tone mode bit2 -> SPU reverb-on register bit,
# set in the 0x80039ac4 tail. Channel L/R volumes (chanwork +0x58/+0x5a)
# stay at their 127 defaults during SEQ playback (only the SsSetVolPan
# API changes them), as does the mono-equalize flag ([0x80081c88] = 0).

_SEMI_TAB = tuple(int(32768 * 2 ** (i / 12)) for i in range(12))
_FINE_TAB = tuple(int(32768 * 2 ** (i / 1536)) for i in range(128))


def _mullo(a, b):
    return _s32(_s32(a) * _s32(b))


def _mulhi_s(a, b):
    return _s32((_s32(a) * _s32(b)) >> 32)


def _mulhi_u(a, b):
    return ((_s32(a) & 0xFFFFFFFF) * (_s32(b) & 0xFFFFFFFF)) >> 32


def _div_magic(p, const, shift):
    hi = _mulhi_u(p, const)
    v0 = (_s32(p - hi) & 0xFFFFFFFF) >> 1
    tot = _s32(hi + v0)
    return (tot & 0xFFFFFFFF) >> shift


def _eff_velocity(vel, chan_vol):
    p = _mullo(vel, chan_vol)
    hi = _mulhi_s(p, 0x81020409)
    v = _s32(hi + p)
    return _s32((v >> 6) - (p >> 31))


def _vol_stage1(effvel, seqvol):
    v1 = _mullo(effvel, (seqvol << 14) - seqvol)
    hi = _mulhi_s(v1, 0x82061029)
    v0 = _s32(hi + v1)
    return _s32((v0 >> 13) - (v0 >> 31))


def _pan_stage(vol, pan):
    return _div_magic(_mullo(vol, pan), 0x04104105, 5)


def _square_stage(s):
    return _div_magic(_mullo(s, s), 0x00040011, 13)


def _pan_apply(left, right, pan):
    # one pan stage of 0x80039ac4: pan is a signed byte; the <64 test is
    # unsigned on the sign-extended value, so negative pans take the else
    if 0 <= pan < 64:
        return left, _pan_stage(right, pan)
    return _pan_stage(left, 127 - pan), right


SEQ_LR = [127, 127]  # seq volume L/R (+0x58/+0x5a); the game sets field_b


def driver_volumes(effvel, seqvol, progvol, tonevol, tonepan, progpan, chanpan):
    """0x80039ac4 volume/pan law. Returns (volL, volR) as signed-15 SPU values."""
    a3 = _vol_stage1(effvel, seqvol)
    a2 = _div_magic(_mullo(_mullo(a3, progvol), tonevol), 0x040C2051, 13)
    a3 = _div_magic(_mullo(a2, SEQ_LR[0]), 0x00204811, 6)  # seq vol +0x58 (left)
    a2 = _div_magic(_mullo(a2, SEQ_LR[1]), 0x00204811, 6)  # seq vol +0x5a (right)
    left, right = _pan_apply(a3, a2, tonepan)
    left, right = _pan_apply(left, right, progpan)
    left, right = _pan_apply(left, right, chanpan)
    return _square_stage(left), _square_stage(right)


def _vol15_float(v):
    v &= 0x7FFF
    if v >= 16384:
        v -= 32768
    return v * 2 / 32768.0


def pitch_reg(note, root, fine, bend128):
    """0x80039998 pitch core. Returns the 14-bit SPU pitch register value."""
    fine = min(fine & 0xFF, 127)
    total = (note - root) * 128 + fine + bend128
    semi = total // 128
    frac = total - semi * 128
    octave = semi // 12
    rem = semi - octave * 12
    if octave >= 2:
        return 0x3FFF
    base = (_SEMI_TAB[rem] * _FINE_TAB[frac]) >> 16
    k = 2 - octave
    return (base + (1 << (k - 1))) >> k


def bend_pitch_reg(note, root, fine, msb, down, up):
    """0x8003a654 bend conversion (MSB only; LSB ignored by the driver)."""
    t0 = (msb & 0xFF) - 64
    if t0 > 0:
        a0 = t0 * up
        hi = _mulhi_s(a0, 0x82082083)
        v0 = _s32((_s32(hi + a0) >> 5) - (a0 >> 31))
        return pitch_reg(note + v0, root, fine, (a0 - v0 * 63) << 1)
    if t0 < 0:
        a0 = t0 * down
        v0 = (a0 + 0x3F) >> 6
        return pitch_reg(note + v0 - 1, root, fine, ((a0 - (v0 << 6)) << 1) + 0x7F)
    return pitch_reg(note, root, fine, 0)


# ---- ADSR envelope simulation (port of the C renderer's env math) ----
# Used only to obtain hardware envelope levels for the voice allocator.

class _VolEnv:
    __slots__ = ("counter", "counter_increment", "step", "rate",
                 "decreasing", "exponential", "phase_invert")

    def __init__(self):
        self.counter = 0
        self.counter_increment = 0
        self.step = 0
        self.rate = 0
        self.decreasing = 0
        self.exponential = 0
        self.phase_invert = 0


def _env_reset(e, rate, rate_mask, decreasing, exponential, phase_invert):
    e.rate = rate
    e.decreasing = decreasing
    e.exponential = exponential
    e.phase_invert = phase_invert and not (decreasing and exponential)
    e.counter = 0
    e.counter_increment = 0x8000
    base_step = 7 - (rate & 3)
    st = ~base_step if ((decreasing ^ e.phase_invert) | (decreasing & exponential)) else base_step
    st = _s16(st)
    if rate < 44:
        st = _s16(st << (11 - (rate >> 2)))
    elif rate >= 48:
        e.counter_increment >>= ((rate >> 2) - 11)
        if (rate & rate_mask) != rate_mask and e.counter_increment == 0:
            e.counter_increment = 1
    e.step = st


def _env_tick(e, level):
    this_increment = e.counter_increment
    this_step = e.step
    if e.exponential:
        if e.decreasing:
            this_step = (this_step * level) >> 15
        elif level >= 0x6000:
            if e.rate < 40:
                this_step >>= 2
            elif e.rate >= 44:
                this_increment >>= 2
            else:
                this_step >>= 1
                this_increment >>= 1
    e.counter = (e.counter + this_increment) & 0xFFFFFFFF
    if not (e.counter & 0x8000):
        return level
    e.counter = 0
    # note: only the low 16 bits of the counter are significant in C (u32
    # counter, bit15 test); increments are <= 0x8000 so masking is safe
    new_level = level + this_step
    if not e.decreasing:
        new_level = -32768 if new_level < -32768 else 32767 if new_level > 32767 else new_level
        return new_level
    if e.phase_invert:
        new_level = -32768 if new_level < -32768 else 0 if new_level > 0 else new_level
    else:
        new_level = 0 if new_level < 0 else new_level
    return new_level


_PH_OFF, _PH_ATTACK, _PH_DECAY, _PH_SUSTAIN, _PH_RELEASE = range(5)


class _AdsrSim:
    def __init__(self, adsr1, adsr2):
        self.a1 = adsr1
        self.a2 = adsr2
        self.level = 0
        self.phase = _PH_ATTACK
        self.env = _VolEnv()
        self._reset_env()

    def _reset_env(self):
        a1, a2, e = self.a1, self.a2, self.env
        if self.phase == _PH_OFF:
            _env_reset(e, 0, 0, 0, 0, 0)
        elif self.phase == _PH_ATTACK:
            _env_reset(e, (a1 >> 8) & 0x7F, 0x7F, 0, (a1 >> 15) & 1, 0)
        elif self.phase == _PH_DECAY:
            _env_reset(e, ((a1 >> 4) & 0xF) << 2, 0x1F << 2, 1, 1, 0)
        elif self.phase == _PH_SUSTAIN:
            _env_reset(e, (a2 >> 6) & 0x7F, 0x7F, (a2 >> 14) & 1, (a2 >> 15) & 1, 0)
        else:
            _env_reset(e, (a2 & 0x1F) << 2, 0x1F << 2, 1, (a2 >> 5) & 1, 0)

    def _target(self):
        if self.phase == _PH_ATTACK:
            return 32767
        if self.phase == _PH_DECAY:
            t = ((self.a1 & 0xF) + 1) * 0x800
            return 32767 if t > 32767 else t
        return 0

    def key_off(self):
        if self.phase in (_PH_OFF, _PH_RELEASE):
            return
        self.phase = _PH_RELEASE
        self._reset_env()

    def tick(self):
        if self.env.counter_increment > 0:
            self.level = _env_tick(self.env, self.level)
        self._check_phase()

    def _check_phase(self):
        if self.phase not in (_PH_SUSTAIN, _PH_OFF):
            target = self._target()
            reached = self.level <= target if self.env.decreasing else self.level >= target
            if reached:
                if self.phase == _PH_ATTACK:
                    self.phase = _PH_DECAY
                elif self.phase == _PH_DECAY:
                    self.phase = _PH_SUSTAIN
                elif self.phase == _PH_RELEASE:
                    self.phase = _PH_OFF
                self._reset_env()


def _env_eff(e, level):
    """Effective (increment, step) for the current level, as in _env_tick."""
    inc = e.counter_increment
    step = e.step
    if e.exponential:
        if e.decreasing:
            step = (step * level) >> 15
        elif level >= 0x6000:
            if e.rate < 40:
                step >>= 2
            elif e.rate >= 44:
                inc >>= 2
            else:
                step >>= 1
                inc >>= 1
    return inc, step


def _env_apply(e, level, step):
    new_level = level + step
    if not e.decreasing:
        return -32768 if new_level < -32768 else 32767 if new_level > 32767 else new_level
    if e.phase_invert:
        return -32768 if new_level < -32768 else 0 if new_level > 0 else new_level
    return 0 if new_level < 0 else new_level


def _sim_advance(sim, rel, until_sample):
    """Advance sim (event-driven over envelope ticks) to until_sample.

    Returns (level_at_sample, off_sample): level at until_sample, and
    the sample at which the phase reached OFF (None if not by then).
    rel is the release sample index or None. Event-driven twin of the
    per-sample loop: envelope ticks are the only samples where
    level/phase can change, and the effective increment is
    level-dependent but level is constant between ticks.
    """
    i = 0
    off = None
    while True:
        if sim.phase == _PH_OFF:
            return sim.level, off
        if rel is not None and i == rel:
            sim.key_off()
            rel = None
            if sim.phase == _PH_OFF:
                return sim.level, off
        inc, step = _env_eff(sim.env, sim.level) if sim.env.counter_increment > 0 else (0, 0)
        if inc <= 0:
            # no ticks in this phase; the per-sample phase check may
            # still advance the phase if the target is already met
            before = sim.phase
            sim._check_phase()
            if sim.phase == _PH_OFF:
                off = i
            if sim.phase != before:
                continue
            if rel is not None and rel < until_sample:
                i = rel
                continue
            return sim.level, off
        k = (0x8000 - sim.env.counter + inc - 1) // inc
        if k < 1:
            k = 1
        tick_sample = i + k - 1
        if rel is not None and rel <= tick_sample and rel < until_sample:
            i = rel
            continue
        if tick_sample >= until_sample:
            return sim.level, off
        # apply the tick at tick_sample
        sim.env.counter = 0
        sim.level = _env_apply(sim.env, sim.level, step)
        i = tick_sample + 1
        sim._check_phase()
        # the C loop checks the phase target every sample, so a phase
        # entered with its target already met transitions again at the
        # very next sample, before any tick of the new phase applies
        for _ in range(3):
            if sim.phase in (_PH_SUSTAIN, _PH_OFF):
                break
            before = sim.phase
            sim._check_phase()
            if sim.phase == before:
                break
        if sim.phase == _PH_OFF:
            off = tick_sample


def _adsr_level_at(adsr1, adsr2, start_s, release_s, at_s):
    n = int((at_s - start_s) * 44100)
    if n <= 0:
        return 0
    rel = None if release_s is None else int((release_s - start_s) * 44100)
    sim = _AdsrSim(adsr1, adsr2)
    lv, _off = _sim_advance(sim, rel, n)
    return lv


def _adsr_end_offset(adsr1, adsr2, start_s, release_s):
    """Seconds from start_s until the envelope reaches OFF (release must be set)."""
    if release_s is None:
        return math.inf
    rel = int((release_s - start_s) * 44100)
    sim = _AdsrSim(adsr1, adsr2)
    _lv, off = _sim_advance(sim, rel, rel + 44100 * 30)
    if off is None:
        return 30.0 + (release_s - start_s)
    return off / 44100.0


def resolve_voices(seq, vab, loops, max_seconds, pool_index, pool, tick_hz=0.0):
    tempos = [(0, seq.tempo)]
    for e in seq.events:
        if e.status == 0xFF and e.data[0] == 0x51:
            tempos.append((e.tick, int.from_bytes(bytes(e.data[1:4]), "big")))

    def tick_to_sec(tick: int) -> float:
        sec = 0.0
        prev_t, prev_tempo = 0, tempos[0][1]
        for tt, tempo in tempos:
            if tick <= tt:
                break
            sec += (tt - prev_t) * prev_tempo / seq.resolution / 1e6
            prev_t, prev_tempo = tt, tempo
        sec += (tick - prev_t) * prev_tempo / seq.resolution / 1e6
        return sec

    total_sec = tick_to_sec(seq.end_tick)
    if max_seconds:
        total_sec = min(total_sec, max_seconds)
    if tick_hz:
        import math as _m
        total_sec = _m.ceil(total_sec * tick_hz - 1e-9) / tick_hz
    render_sec = total_sec * loops
    seqvol = vab.seq_volume
    # driver channel defaults (35a94 channel reset): program = channel
    # index, pan = 64, volume = 127
    chan_program = list(range(16))
    chan_vol = [127] * 16
    chan_pan = [64] * 16
    chan_last_note = [-1] * 16
    voices = []
    # 24 hardware voice slots (0x800394a4 allocator state)
    slots = [dict(state=0, prio=0, age=24, voice=None) for _ in range(24)]

    def sample_end_time(v):
        if v["end_flag"] != 1:
            return None
        return v["start"] + v["nsamples"] / 44100.0 / v["ratio"]

    def kon_end_time(v):
        if v["_kon_end"] is not None:
            return v["_kon_end"]
        end = sample_end_time(v)
        if v["release"] is not None:
            env_end = v["start"] + _adsr_end_offset(v["adsr1"], v["adsr2"], v["start"], v["release"])
            end = env_end if end is None else min(end, env_end)
        v["_kon_end"] = math.inf if end is None else end
        return v["_kon_end"]

    def kon_active(slot, t):
        v = slot["voice"]
        return v is not None and t < kon_end_time(v)

    def level_of(v, t):
        if v is None or t < v["start"]:
            return 0
        se = sample_end_time(v)
        if se is not None and t >= se:
            return 0
        key = int(t * 44100)
        if v["_lvl_key"] == key:
            return v["_lvl_val"]
        lv = _adsr_level_at(v["adsr1"], v["adsr2"], v["start"], v["release"], t)
        v["_lvl_key"] = key
        v["_lvl_val"] = lv
        return lv

    def allocate(new_prio, t):
        # 0x800394a4: first free (state 0, level 0, not KON) wins; else the
        # best contestant by priority, then level, then age; else drop.
        best_slot = -1
        best_prio = new_prio
        best_level = 0xFFFF
        best_age = 0
        found = False
        chosen = -1
        for i, slot in enumerate(slots):
            if kon_active(slot, t):
                continue
            lv = level_of(slot["voice"], t)
            if slot["state"] == 0 and lv == 0:
                chosen = i
                break
            prio = slot["prio"]
            if prio < best_prio:
                best_slot, best_prio, best_level, best_age, found = i, prio, lv, slot["age"], True
            elif prio == best_prio:
                if lv < best_level or (lv == best_level and slot["age"] > best_age):
                    best_slot, best_level, best_age, found = i, lv, slot["age"], True
        if chosen < 0:
            if not found:
                return None
            chosen = best_slot
        for slot in slots:
            if not kon_active(slot, t):
                slot["age"] += 1
        slots[chosen]["age"] = 0
        slots[chosen]["state"] = 1
        slots[chosen]["prio"] = new_prio
        return chosen

    def compute_vol_floats(v):
        vl, vr = driver_volumes(_eff_velocity(v["vel"], chan_vol[v["chan"]]),
                                seqvol, v["progvol"], v["tonevol"],
                                v["tonepan"], v["progpan"], chan_pan[v["chan"]])
        return _vol15_float(vl), _vol15_float(vr)

    def recompute_vol(v, t):
        fl, fr = compute_vol_floats(v)
        if fl != v["vol_l"] or fr != v["vol_r"]:
            v["vol_l"], v["vol_r"] = fl, fr
            v["vol_events"].append((t, fl, fr))

    def qt(t):
        if not tick_hz:
            return t
        return math.ceil(t * tick_hz - 1e-9) / tick_hz

    timeline = []
    for li in range(loops):
        base = li * total_sec
        for ei, e in enumerate(seq.events):
            t = qt(base + tick_to_sec(e.tick))
            if t < render_sec:
                timeline.append((t, li, ei, e))
        timeline.append((base + total_sec, li, len(seq.events), None))
    timeline.sort(key=lambda x: (x[0], x[1], x[2]))
    idx = 0
    while idx < len(timeline):
        t_now = timeline[idx][0]
        evs = []
        while idx < len(timeline) and timeline[idx][0] == t_now:
            evs.append(timeline[idx][3])
            idx += 1
        for e in evs:
            if e is None:
                for slot in slots:
                    v = slot["voice"]
                    if v is not None and v["release"] is None:
                        v["release"] = t_now
                        v["_kon_end"] = None
                # driver channel reset at loop restart (0x80035a94):
                # program = channel index, volume = 127, pan = 64
                for ch_i in range(16):
                    chan_program[ch_i] = ch_i
                    chan_vol[ch_i] = 127
                    chan_pan[ch_i] = 64
                    chan_last_note[ch_i] = -1
                continue
            if e.status == 0xFF or e.status == 0:
                continue
            ch = e.status & 0xF
            hi = e.status & 0xF0
            if hi == 0xC0:
                chan_program[ch] = e.data[0]
            elif hi == 0xB0:
                cc, val = e.data
                if cc == 7:
                    chan_vol[ch] = val
                elif cc == 10:
                    chan_pan[ch] = val
                else:
                    continue
                # 3b0e4: refresh sounding voices on this channel
                for slot in slots:
                    v = slot["voice"]
                    if v is not None and v["chan"] == ch and v["start"] <= t_now:
                        recompute_vol(v, t_now)
            elif hi == 0xE0:
                # pitch bend: driver uses the MSB byte only and applies it
                # to sounding voices matching (seq, last note, program)
                msb = e.data[1]
                for slot in slots:
                    v = slot["voice"]
                    if (v is not None and v["chan"] == ch
                            and v["note"] == chan_last_note[ch]
                            and v["prog_idx"] == chan_program[ch] and v["start"] <= t_now):
                        tone = v["tone"]
                        reg = bend_pitch_reg(v["note"], tone.root, tone.fine, msb,
                                             tone.bend_down, tone.bend_up)
                        v["bend"].append((t_now, reg / 4096.0))
            elif hi == 0x90:
                note, vel = e.data
                if vel == 0:
                    for slot in slots:
                        v = slot["voice"]
                        if v is not None and v["chan"] == ch and v["note"] == note and v["release"] is None:
                            v["release"] = t_now
                            v["_kon_end"] = None
                            slot["state"] = 0
                    continue
                chan_last_note[ch] = note
                prog_idx = chan_program[ch]
                if prog_idx >= len(vab.programs):
                    continue
                prog = vab.programs[prog_idx]
                for tone in vab.tones:
                    if tone.program != prog_idx or not (tone.key_min <= note <= tone.key_max):
                        continue
                    new_prio = _s8(tone.priority)
                    slot_i = allocate(new_prio, t_now)
                    if slot_i is None:
                        continue
                    # note-on pitch ignores the channel bend value (bend=0)
                    reg = pitch_reg(note, tone.root, tone.fine, 0)
                    _off, _ln, _ls, _le, end_flag, nsamples = pool_index.get(tone.sample_id, (0, 0, None, None, 0, 0))
                    v = dict(
                        chan=ch, note=note, prog_idx=prog_idx, tone=tone,
                        start=t_now, release=None, ratio=reg / 4096.0,
                        vol_l=0.0, vol_r=0.0, vol_events=[],
                        adsr1=tone.adsr1, adsr2=tone.adsr2,
                        sample_id=tone.sample_id, reverb=bool(tone.mode & 4),
                        bend=[], vel=vel, seqvol=seqvol,
                        progvol=prog.volume, tonevol=tone.volume,
                        tonepan=_s8(tone.pan), progpan=_s8(prog.pan),
                        end_flag=end_flag, nsamples=nsamples,
                        slot=slot_i, _kon_end=None, _lvl_key=-1, _lvl_val=0,
                    )
                    v["vol_l"], v["vol_r"] = compute_vol_floats(v)
                    slots[slot_i]["voice"] = v
                    voices.append(v)
            elif hi == 0x80:
                for slot in slots:
                    v = slot["voice"]
                    if v is not None and v["chan"] == ch and v["note"] == e.data[0] and v["release"] is None:
                        v["release"] = t_now
                        v["_kon_end"] = None
                        slot["state"] = 0
    for v in voices:
        if v["release"] is None:
            v["release"] = render_sec
    return voices, total_sec


def _s8(x):
    x &= 0xFF
    return x - 256 if x >= 128 else x


if __name__ == "__main__":
    main()
