# CALIBRATION

Every threshold in `vidprobe.py` came from one file, measured once,
corrected three times. This document exists so the numbers are auditable
instead of magical — and so the next person can tell whether their footage
is close enough to these assumptions.

## The footage

```
dragabriella.felix_1793984999_4024558424145662625_76271788266.mp4
15 443 404 B   720x1280   30 fps   1479 frames   49.30 s
```

Vertical short-form video: talking head, clinic inserts, a handwritten
card, white flashes between shots.

## The three corrections

The same file, the same model, the same session, four segmenters:

| Version | Signal | Threshold | Scenes |
|---|---|---|---:|
| 1 | `mae` (mean abs diff) | > 16 | **17** |
| 2 | `mae`, recalibrated | > 24 | **11** |
| 3 | `median` abs diff | > 11 | **14** |
| 4 | `median` + fade gates + flash rejection | shipped | **16** |

Nothing changed but the statistic and the gates around it. That spread is
why the skill ships the median and keeps the mean as a reference column.

Version 4 adds two boundaries that version 3 merged away (a 0.77 s and a
0.57 s transition around two white passages). Both survive visual check.
The shipped number is **16**, and `CALIBRATION.md` records the whole path
rather than only the last value -- a single final number with no trail is
indistinguishable from a guess.

## Why the median

Raw measurements from the same file:

```
frame   mae    median   what it is
  397   25.8     3.0     camera pan
  398   31.0     5.0     camera pan
  399   31.2     6.0     camera pan
  400   28.8     6.0     camera pan
 1339   38.3    27.0     real cut
 1340   42.2    32.0     real cut
 1418  123.6   121.0     fade to black, end of file
```

The pan scores higher on the mean than the real cut at 1339, and a third
of the median. If a threshold can only look at one column, it must be the
median.

## Why scene_score is only a cross-check

`scene_score > 0.10` was the first gate tried. It produced 19 boundaries,
and three were false:

| Frame | Score | Verified by eye |
|---:|---:|---|
| 140 | 0.118 | continuous. hand gesture. **not a cut** |
| 180 | 0.101 | continuous. hand gesture. **not a cut** |
| 347 | 0.122 | continuous. pointing. **not a cut** |

ffmpeg's score is a histogram distance, and a hand covering a large share
of a close-up changes the histogram. It stays in the report because
agreement between two independent detectors is evidence, and disagreement
is a reason to open the frames.

## Flash vs cut

The single rule that matters:

```
a cut  spikes and stays
a flash spikes and returns
```

Implementation: sample luma 10 frames before and 8 frames after the peak.
If it comes back within 12 units while the peak itself is 30+ above, it is
a flash.

Measured on the calibration file: 6 activations from one white passage,
all correctly rejected as a single flash event.

## Fades

A fade is **monotone drift in small steps**. Two failure modes drove the
final form:

- A 15-frame window ending exactly on a white frame looks like +156 drift.
  Fix: no single step inside the window may exceed 45 luma units.
- A flash inside the window breaks monotonicity. Fix: every value must
  sit between the two endpoints, ±22.

Fade detection is the least reliable part. It finds 8 of the ~10
transitions on this file and misses soft crossfades between similar
textures entirely. That limit is documented in `SKILL.md` rather than
hidden behind a confidence number.

## Interpretation floor

The detector was also cross-checked against ffmpeg's own scene filter,
run independently. Eight boundaries appeared in both. The ones that only
one found were all soft transitions, where the two methods measure
different things:

```
 3.37 s   both      white passage
19.93 s   both
22.77 s   both
27.67 s   both
31.20 s   both
32.03 s   both
44.67 s   both
47.27 s   both
```

Eight of fourteen confirmed by two algorithms that share no code. That is
the level of confidence this skill claims, and no more.

## Version 1.0.1: the field caught the same defect again

A downstream agent installed the skill, ran it honestly, and wrote "não sei"
for the whole stretch between frames 310 and 515. It was right to abstain.
The tool had given it two overview cells for a 419-frame scene:

```
1.0.0:  16 scenes -> 32 cells -> 46 frames of blind space between
        neighbours; the 419-frame scene had two samples 7 s apart
1.0.1:  55 cells -> 1 cell every 0.90 s (27 frames)
        14 s scene: 12 cells, one every 1.16 s
```

The old rule was `cells += [a + 1, mid]` -- two cells per scene, regardless
of length. That is the same mistake as the "8-12 frames" prompt: a count
chosen for the whole file instead of a rate applied to time.

The fix samples by duration: one cell per 1.2 s of footage, minimum two per
scene. The only cap is on the whole file (240 cells); if a file exceeds it,
the step is raised for the whole file and the raised step is written into
`cenas.json` and `relatorio.md`. Per-scene caps were tried and rejected:
capping a 29 s scene at 16 cells left 1.82 s between samples, which my own
regression test caught.

Any scene over 6 s also gets `denso_NN.jpg` at 1 cell per 0.4 s, generated
by `scan` whether or not the agent asks. The hole closes in the tool, not
in the prompt.

### What the dense sheet found

The agent's blind stretch was real. With 35 dense cells the transition is
visible:

```
frames 377-389   picture-in-picture of the box over the talking head
frame  401       room with the box, full frame
median 397-401   3.0 / 5.0 / 8.0 / 6.0 / 5.0   -- below MED_CUT = 11
```

No cut mark, no luma drift, no scene-score spike. The mean does jump there
(22.9 / 27.5 / 28.2 / 27.2 / 22.1) -- the same motion that made the mean
useless elsewhere. This is the documented crossfade limit, now visible
instead of merely admitted.

## 1.0.2: three things taken from a frame-accurate rebuild workflow

The reverse-engineering workflow for video contributed three rules that
turned out to be measurable here.

**1. Time is truncated, not rounded.** The old code wrote `round(a / fps,
2)`. Frame 83 at 30 fps became `2.767`, which is frame 84. All scene times
are now `floor(frame / fps × 10⁶) / 10⁶`: `2.766666`, `17.333333`,
`13.966666` on the calibration file. `fps` keeps its source fraction
(`30/1`; NTSC would stay `30000/1001`) and duration is `frames / fps`
(49.300000 s), not the container's audio-driven 49.4324 s.

**2. Read consecutive frames at every mark.** The overview, however dense,
cannot show which way a thing enters, a blur at a cut, or a one-frame flash.
`scan` now emits ±3 frames around every cut, fade and suspect in `probes/`
(23 windows, 6 pages on this file). This is where the 582-597 white passage
and the 543 cut become legible.

**3. A local change is worth naming even when the global median is quiet.**
The 64 px frame is split into 4×4 tiles. The hottest tile per frame is
reported as `local` / `tile`; six consecutive frames on the same tile above
11 become a `suspect`, never a cut. (Since 1.0.4 that run length is
`SUSPECT_MIN_SEC = 0.2` s — the same six frames at this file's 30 fps,
scaled by time at other rates.) Four suspects on the calibration file:

```
frames 233-239   tile 8   local 30   median 1
frames 399-407   tile 12  local 48   median 3   <- the 401 join
frames 448-458   tile 12  local 24   median 3
frames 810-818   tile 1   local 53   median 1
```

The PiP at 377-389 is still not flagged: it covers too little of any single
tile. It is caught by the dense sheet and the probe sheets instead. Two
imperfect signals with different biases beat one trusted signal.

**Cost.** Ten sheets used to mean ten full ffmpeg decodes: 161.6 s. All
sheets are now planned first and decoded in one pass through
`contact_sheets_batch`; the same run takes **44.5 s**. The tool got three new
outputs without getting slower than the thing it replaced by an order of
magnitude.

## If your footage disagrees

Thresholds are named constants at the top of `vidprobe.py`. The ones that
travel worst:

| Constant | Default | Change it when |
|---|---:|---|
| `MED_CUT` | 11.0 | grain, noise, or heavy compression raises the median floor |
| `FADE_DRIFT` | 28.0 | low-contrast footage fades without moving 28 units |
| `MIN_SCENE_SEC` | 0.4 | cutting faster than 0.4 s per shot |
| `FADE_SMOOTH_MAX` | 45.0 | hard-light transitions legitimately exceed one step |
| `SHEET_STEP_SEC` | 1.2 | you need denser overviews, and accept more pages |
| `LOCAL_SUSPECT` | 11.0 | insets and punch-ins stop registering, or hands start |

Change one at a time and re-run `test_vidprobe.py`. If a tune breaks the
synthetic clip, the tune is wrong.

**Time thresholds (1.0.4).** `MIN_SCENE`, `MERGE_GAP`, `FADE_WINDOW` and
`SUSPECT_MIN` were born as frame counts on this 30 fps file
(12 / 15 / 15 / 6 frames). Left as counts, they silently halved at
60 fps and stretched at 24. They are now seconds — `MIN_SCENE_SEC`
0.4, `MERGE_GAP_SEC` 0.5, `FADE_WINDOW_SEC` 0.5, `SUSPECT_MIN_SEC` 0.2 —
converted per video with round-half-up (`frames_for`). At 30 fps, and
at NTSC 30000/1001, the effective counts are the calibrated integers
exactly, so every number in this file still reproduces. At 24 fps they
are 10 / 12 / 12 / 5 frames; at 60 fps, 24 / 30 / 30 / 12. The CLI
flags kept their names and changed unit: `--min-scene 0.4`, not `12`.
