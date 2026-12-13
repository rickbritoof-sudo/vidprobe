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

## If your footage disagrees

Thresholds are named constants at the top of `vidprobe.py`. The ones that
travel worst:

| Constant | Default | Change it when |
|---|---:|---|
| `MED_CUT` | 11.0 | grain, noise, or heavy compression raises the median floor |
| `FADE_DRIFT` | 28.0 | low-contrast footage fades without moving 28 units |
| `MIN_SCENE` | 12 | cutting faster than 0.4 s per shot |
| `FADE_SMOOTH_MAX` | 45.0 | hard-light transitions legitimately exceed one step |

Change one at a time and re-run `test_vidprobe.py`. If a tune breaks the
synthetic clip, the tune is wrong.
