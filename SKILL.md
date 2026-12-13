---
name: vidprobe
description: Deterministic video measurement for agents. Finds shot boundaries frame-accurately, separates cuts from flashes, fades and camera motion, and emits contact sheets with burned frame numbers so every claim is verifiable. Use when asked about a video's structure, rhythm, shot count, pacing, or when inspecting specific windows frame by frame.
---

# vidprobe

Measure a video before describing it. This skill exists because a capable
model will happily narrate a video it never measured, and a 0.5-second
insert is invisible to any sampling rate that produces "8-12 frames".

## Hard rule

**Never describe a video from memory, from a thumbnail, or from an
overview sample.** Run `scan`, read the contact sheets, and quote frame
numbers. If you did not open a frame, say you did not.

## What this tool measures

| Signal | Source | Meaning |
|---|---|---|
| `median` | Python, 64 px luma | median \|Δframe\|. **The cut detector.** |
| `YDIF` | ffmpeg signalstats | mean \|Δframe\|. Inflated by motion. reference only |
| `YAVG` | ffmpeg signalstats | mean luma per frame. drives fade detection |
| `scene` | ffmpeg scene filter | histogram distance. cross-check only |

Why the median and not the mean: a hand crossing frame moves ~10% of the
pixels. The mean jumps to 25-31 and screams "cut"; the median stays at
3-6 because the other 90% is unchanged. On the calibration footage that
difference produced 3 false cuts out of 15.

## Workflow

```bash
python vidprobe.py scan VIDEO -o out
```

Produces `out/relatorio.md`, `out/cenas.json`, `out/metrics.tsv`,
`out/manifest.json`, `out/folhas/*.jpg`.

Then, in this order:

1. **Read `cenas.json`.** Note the scene count and each boundary's origin
   (`seco`, `branco`, `fade ±N`).
2. **Open `folhas/`.** Every cell carries its source frame number burned
   into the top-left corner. This is the only anti-hallucination
   mechanism in the skill: you cannot invent a frame number that is
   printed on the image you just looked at.
3. **Dense pass on anything short.** Any scene under 1 second is a
   candidate for a detail you will miss. Run `sheet` on it:
   ```bash
   python vidprobe.py sheet VIDEO 519-534 -o out/detail.jpg
   ```
4. **Text is always a second pass.** The overview never reads small text.
   Request the exact frame at native resolution.
5. **Only then** write the description.

## Reporting format

One line per observation, decimal seconds, never `mm:ss:ff` (it reads as
hours and is wrong by a factor of 30):

```
[17.37 17.93] visual | Cartão manuscrito sobre caixa azul: "Gabriella Felix"
[17.37 17.93] visual | Caixa com inscrição "SARES CLASS" em dourado
```

Frame-to-second is `frame / fps`. Quote frames, not vibes.

## Audio

```bash
python vidprobe.py audio VIDEO 0-300,600-900 -o out/audio
```

Slices **by frame index**, so sound and picture share one clock:
`sample = frame * sample_rate / fps`. At 44.1 kHz and 30 fps that is
exactly 1470 samples per frame. Never resynchronise two timelines when
one index will do.

This tool does not transcribe. If you cannot hear the audio, say so -- do
not describe a soundtrack you did not receive.

## Known limits -- state them, do not paper over them

- **Soft crossfades below the drift threshold are missed.** Two similar
  textures overlapping slowly produce no jump and no luma drift. Detecting
  them needs spatial correlation, not per-frame statistics. If a boundary
  looks wrong, sample densely across it and decide by eye.
- **Boundaries can drift by one frame** between different ffmpeg builds,
  because swscale's downscale rounding is not guaranteed identical.
  Treat ±2 frames as the same boundary.
- **No content understanding.** Zero. This tool knows where shots change
  and nothing about what is in them.
- **No motion analysis.** Rhythm, gesture and continuity are yours to
  judge from the frames.

## Anti-patterns

- Asking a video tool for "8-12 frames" and expecting to catch a 0.5 s
  insert. At 11 samples over 49 s the spacing is 136 frames: a 15-frame
  insert has an 11% chance of landing on a sample. Three of the four
  things missed in the session that produced this skill were brief, not
  small.
- Quoting a time you did not convert from a frame number.
- Trusting a white flash as a shot change. It spikes and returns; a cut
  spikes and stays.
- Reporting a scene count without opening the sheets.
