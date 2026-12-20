# SPDX-License-Identifier: GPL-3.0-or-later
"""Identify rip tracks against OST tracks.

Usage: identify_tracks.py <ost-dir> <flac-dir> <songlist.tsv> <bgm.tsv> <out.tsv>

Two stages, because several sids share one sequence (different banks):
1. Envelope stage, per distinct sequence (bgm.tsv seq hash): tile the
   candidate's first-loop 50 Hz envelope to the OST length and take the
   full-length locally normalized correlation (best offset within the
   first loop). Duration is not used as a filter.
2. Spectral tie-break within the winning sequence group: log-band
   spectra (24 bands, 100 ms frames) of the OST track vs each group
   member's render at the envelope alignment offset.

Output columns: ost_file, ost_dur_s, best_flac, env_corr, offset_s,
loop_dur_s, group_sids, spectral_corr, second_flac, second_env_corr
"""
from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import numpy as np

RATE = 22050
HOP = RATE // 50  # 20 ms envelope frames
CACHE = Path("work_extract/ost_cache")


def decode_mono(path: Path) -> np.ndarray:
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(RATE),
         "-f", "f32le", "-"],
        capture_output=True, check=True)
    return np.frombuffer(p.stdout, dtype=np.float32).astype(np.float64)


def envelope(path: Path) -> np.ndarray:
    CACHE.mkdir(parents=True, exist_ok=True)
    st = path.stat()
    key = hashlib.sha1(f"{path.resolve()}:{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()[:16] + ".env.npy"
    cache_file = CACHE / key
    if cache_file.exists():
        return np.load(cache_file)
    x = decode_mono(path)
    n = (len(x) // HOP) * HOP
    env = np.abs(x[:n].reshape(-1, HOP)).mean(axis=1) if n else np.zeros(0)
    np.save(cache_file, env)
    return env


def _local_corr(a: np.ndarray, b: np.ndarray) -> float:
    a = a - a.mean()
    b = b - b.mean()
    d = np.linalg.norm(a) * np.linalg.norm(b)
    return float(np.dot(a, b) / d) if d else 0.0


def tile_corr(ost_env: np.ndarray, loop_env: np.ndarray) -> tuple[float, int]:
    if len(loop_env) < 25 or len(ost_env) < 25:
        return 0.0, 0
    reps = len(ost_env) // len(loop_env) + 2
    tiled = np.tile(loop_env, reps)
    a = ost_env - ost_env.mean()
    b = tiled - tiled.mean()
    n = 1 << int(np.ceil(np.log2(len(a) + len(b))))
    corr = np.fft.irfft(np.fft.rfft(b, n) * np.fft.rfft(a[::-1], n), n)
    seg = corr[len(a) - 1: len(a) - 1 + len(loop_env)]
    k = int(np.argmax(seg))
    return _local_corr(ost_env, tiled[k:k + len(ost_env)]), k


# ---- spectral tie-break ----

_SPEC_CACHE = {}


def spectral(path: Path) -> np.ndarray:
    if path in _SPEC_CACHE:
        return _SPEC_CACHE[path]
    x = decode_mono(path)
    win, hop = 4096, 2205
    nframes = max(0, (len(x) - win) // hop + 1)
    if nframes == 0:
        out = np.zeros((0, 24))
        _SPEC_CACHE[path] = out
        return out
    from numpy.lib.stride_tricks import as_strided
    frames = as_strided(x, shape=(nframes, win), strides=(hop * 8, 8)).copy()
    frames *= np.hanning(win)
    mag = np.abs(np.fft.rfft(frames, axis=1)) ** 2
    freqs = np.fft.rfftfreq(win, 1 / RATE)
    edges = np.logspace(np.log10(50), np.log10(8000), 25)
    bands = np.zeros((nframes, 24))
    for i in range(24):
        sel = (freqs >= edges[i]) & (freqs < edges[i + 1])
        if sel.any():
            bands[:, i] = mag[:, sel].mean(axis=1)
    bands = np.log10(bands + 1e-12)
    bands -= bands.mean(axis=1, keepdims=True)
    _SPEC_CACHE[path] = bands
    return bands


def spectral_corr(ost_spec: np.ndarray, cand_spec: np.ndarray, offset_s: float) -> float:
    """Correlate OST spectra with candidate spectra tiled from offset_s."""
    if len(ost_spec) < 10 or len(cand_spec) < 10:
        return 0.0
    off = int(offset_s * RATE // 2205)
    cand = cand_spec[off:] if off < len(cand_spec) else cand_spec
    if len(cand) == 0:
        return 0.0
    reps = len(ost_spec) // len(cand) + 2
    tiled = np.tile(cand, (reps, 1))[:len(ost_spec)]
    a = ost_spec - ost_spec.mean(axis=0)
    b = tiled - tiled.mean(axis=0)
    d = np.linalg.norm(a) * np.linalg.norm(b)
    return float(np.sum(a * b) / d) if d else 0.0


def main() -> None:
    ost_dir, flac_dir, songlist_path, bgm_path, out_path = map(Path, sys.argv[1:6])

    # sid -> (flac name, loop dur) from songlist; sid -> seq hash from bgm.tsv
    flac_by_sid: dict[str, str] = {}
    loop_by_flac: dict[str, float] = {}
    for ln in songlist_path.read_text(encoding="utf-8").splitlines()[1:]:
        p = ln.split("\t")
        if len(p) >= 7:
            flac_by_sid[p[0]] = Path(p[6]).name
            loop_by_flac[Path(p[6]).name] = float(p[3])
    seq_by_sid: dict[str, str] = {}
    for ln in bgm_path.read_text(encoding="utf-8").splitlines()[1:]:
        p = ln.split("\t")
        if len(p) >= 12:
            seq_by_sid[p[0]] = p[11]

    # candidates grouped by sequence hash (singleton for non-sid files)
    groups: dict[str, list[str]] = {}
    for f in sorted(flac_dir.glob("*.flac")):
        sid = next((s for s, n in flac_by_sid.items() if n == f.name), None)
        key = seq_by_sid.get(sid, f.name) if sid else f.name
        groups.setdefault(key, []).append(f.name)
    reps: dict[str, str] = {k: sorted(v)[0] for k, v in groups.items()}

    rep_env: dict[str, np.ndarray] = {}
    for key, name in reps.items():
        env = envelope(flac_dir / name)
        ldur = loop_by_flac.get(name)
        rep_env[key] = env[: int(ldur * RATE / HOP)] if ldur else env[: 300 * RATE // HOP]

    ost_files = sorted(p for p in ost_dir.rglob("*")
                       if p.suffix.lower() in (".opus", ".flac", ".mp3", ".wav", ".ogg"))
    rows = ["ost_file\tost_dur_s\tbest_flac\tenv_corr\toffset_s\tloop_dur_s\tgroup_flacs\tspectral_corr\tsecond_flac\tsecond_env_corr"]
    for ost in ost_files:
        env = envelope(ost)
        ost_dur = len(env) * HOP / RATE
        scored = []
        for key, renv in rep_env.items():
            c, off = tile_corr(env, renv)
            scored.append((c, key, off))
        scored.sort(reverse=True)
        (c, key, off), (c2, key2, _) = scored[0], scored[1]
        members = sorted(groups[key])
        offset_s = off * HOP / RATE
        if len(members) > 1:
            ost_spec = spectral(ost)
            ld = loop_by_flac.get(members[0], 0.0)
            offsets = {offset_s, offset_s % ld if ld else offset_s, 0.0}
            spec_scores = []
            for m in members:
                mspec = spectral(flac_dir / m)
                spec_scores.append((max(spectral_corr(ost_spec, mspec, o) for o in offsets), m))
            top = max(s for s, _ in spec_scores)
            # ties (identical seq+bank renders) go to the smallest sid
            def sid_key(m: str):
                try:
                    return (0, int(m[:4], 16))
                except ValueError:
                    return (1, m)
            tied = sorted((m for s, m in spec_scores if s >= top - 0.005), key=sid_key)
            best_name = tied[0]
            spec_c = top
        else:
            best_name, spec_c = members[0], c
        ldur = loop_by_flac.get(best_name, 0.0)
        rows.append(f"{ost.relative_to(ost_dir)}\t{ost_dur:.2f}\t{best_name}\t{c:.3f}\t{offset_s:.2f}\t"
                    f"{ldur:.2f}\t{','.join(members)}\t{spec_c:.3f}\t{reps[key2]}\t{c2:.3f}")
        print(f"{ost.name}: best={best_name} env={c:.3f} spec={spec_c:.3f} group={members}", file=sys.stderr)
    out_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    print(f"wrote {out_path}")


if __name__ == "__main__":
    main()
