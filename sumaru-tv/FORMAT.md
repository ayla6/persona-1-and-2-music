# Sumaru TV Special Preview Disc (SLPS-028.26) — sound

Same engine/formats as Innocent Sin — see `../is/FORMAT.md` for the
container/SEQ/VAB format description. This disc (1130 FILEPOS files)
carries the full IS BGM set (141 sids, sequences byte-identical to IS
retail) plus preview movies. Driver entry points (matched from IS by
masked instruction patterns, all full-length matches):

| function | Sumaru address | IS address |
|---|---|---|
| Atlus sound init | 0x80025c9c | 0x80024ef0 |
| SsSeqOpen | 0x80032c74 | 0x80031e84 |
| SsSeqPlay | 0x800350d4 | 0x800342e4 |
| SsVabOpenHeadWT | 0x8003c664 | 0x8003b894 |
| SsVabTransBlock | 0x8003ce34 | 0x8003c064 |
| transfer complete | 0x8003d1a4 | 0x8003c3d4 |
| SsSetTickMode(0) stop | 0x80035a24 | 0x80034c34 |
| libseq tick dispatcher | 0x80035a90 | 0x80034ca0 |
| SsSetReverbDepth | 0x80038014 (args 55,55) | 0x80037224 |
| game gp (crt0) | 0x80078ea4 | 0x800780c0 |
| simple play(sid) / per-frame callback | 0x80026354 / 0x80025db0 | 0x800255a8 / 0x80025004 |
| SsSeqSetVol | 0x80036f74 | 0x80036184 |
| container slots / state / groups / seq table | 0x8006e4cc / 0x800816e0 / 0x800816f0 / 0x80081950 | 0x8006d6d8 / 0x80080970 / 0x80080980 / 0x80080be0 |

Deliverables: `psf/` (141 minipsf + sumaru_tv.psflib, stub from
`tools/stub_sumaru.asm` via `tools/gen_stub.py`; plays through the
game wrapper like the IS stub), `samples/` (109 unique banks),
`flac/` (141 songs, 2 loops + 10 s fade, rendered by running this
disc's driver via `tools/psxdrv.c` + `tools/sumaru_drv.cfg`; lengths
in `drv_info.tsv`). Movie audio is intentionally not
extracted. Voice stream is F0000 (same layout as IS; see
../duplicates.tsv at repo root).

Cross-disc duplicates: see `../duplicates.tsv` (kind/sha1/discs).
Sumaru-exclusive containers: 5 event SE containers
(F0562 e0008sd0, F0565 e000bsd0, F0570 e0010sd0, F0571 e0011sd0,
F0572 e0012sd0) — these are packaging-only differences: every
(sequence, bank) pair they reference is byte-identical to content in
IS retail (F0572 bank1's ADPCM is identical to IS `30a7` bank0; an
earlier "exclusive bank" claim was a parser offset bug for bank>0,
now fixed). All 188 Sumaru BGM entries (141 sids) match IS retail
(sid, seq, bank) triples exactly: Sumaru has no exclusive songs,
sequences, or banks — its exclusives are only those 5 container
bundles and 160 files generally.
