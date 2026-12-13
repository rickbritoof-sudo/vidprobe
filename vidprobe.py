#!/usr/bin/env python3
"""vidprobe -- deterministic video measurement.

Layer A: ffmpeg decodes, Python measures.
No numpy. No OpenCV. No PyAV. No network.

Every number this tool prints is derived from the pixels of the input file
plus integer arithmetic. Two machines with the same ffmpeg build produce
the same report. Different ffmpeg builds may drift by one frame on a soft
transition -- that is documented, not hidden.

Calibration (see CALIBRATION.md) comes from a 1479-frame / 49.3 s vertical
clip at 30 fps. Thresholds are named constants at the top of this file.
Override them on the command line when your footage disagrees.
"""

from __future__ import annotations

import argparse
import array
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"

# --- thresholds (calibrated, see CALIBRATION.md) -------------------------
SCENE_CUT = 0.10      # ffmpeg scene_score: reported as cross-check only
MED_CUT = 11.0        # median |delta frame| in luma units: the cut detector
MIN_SCENE = 12        # frames: anything shorter is not a scene
MERGE_GAP = 15        # frames: two marks closer than this are one event
FADE_WINDOW = 15      # frames: drift window for fades
FADE_DRIFT = 28.0     # luma units of accumulated change
FADE_MAX_SCENE = 0.10 # a fade cannot contain a cut
FADE_FLOOR = 1.5      # mean |dY| inside the window: must be alive, not frozen
FADE_TOLERANCE = 22.0 # luma units a fade may wander off the straight line
FADE_SMOOTH_MAX = 45.0 # largest single-frame luma step allowed inside a fade

# The original frame decides time. Rounding a frame-to-second conversion
# lands the mark a frame late (83/30 = 2.766666, but 2.767 is frame 84).
TIME_DECIMALS = 6        # truncate to this many places, never round

# A local change can be real content even when the global median stays low:
# a picture-in-picture, a punch-in, an inset. Reported as SUSPECT, never as a
# cut -- the point is to make the agent open those frames.
LOCAL_TILE = 11.0        # median of one 4x4 tile must exceed this
LOCAL_SUSPECT = 11.0     # per-frame local signal to enter a suspect run
SUSPECT_MIN = 6          # frames: same tile must stay hot before it is named
PROBE_RADIUS = 3         # frames either side of every mark, read consecutively

# --- contact sheet geometry ---------------------------------------------
GRID_COLS = 7
GRID_W = 162
GRID_H = 288
LABEL = 2             # digit scale factor for burned frame numbers

# Sampling is by TIME, never by count per scene. Two cells per scene sounds
# fair until one scene is 14 s long: those two cells then stand 7 s apart and
# a 0.4 s transition hides between them. A 49 s file sampled this way gives
# 32 cells, one every 46 frames -- the same blindness the tool exists to fix.
SHEET_STEP_SEC = 1.2      # one overview cell per this many seconds
SHEET_MIN_PER_SCENE = 2   # a 0.5 s insert still gets both ends
SHEET_CELLS_PER_PAGE = 28 # 7 cols x 4 rows
SHEET_TOTAL_MAX = 240     # cells for the whole file; past it the step is raised
LONG_SCENE_WARN = 6.0     # seconds: overview alone is not enough, go dense
DENSE_STEP_SEC = 0.4      # one cell per this many seconds in a dense pass

# 5x7 bitmap digits, so labels never depend on installed fonts.
DIGITS = {
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00010", "00100", "01000", "11111"),
    "3": ("11111", "00010", "00100", "00010", "00001", "10001", "01110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("00110", "01000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
}


class ToolError(RuntimeError):
    pass


def run(cmd: list[str], cwd: Path | None = None) -> bytes:
    r = subprocess.run(cmd, cwd=str(cwd) if cwd else None,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode != 0:
        tail = r.stderr.decode("utf-8", "replace").strip().splitlines()[-8:]
        raise ToolError("\n".join(tail) or f"exit {r.returncode}: {cmd[0]}")
    return r.stdout


def frame_time(frame: int, fps: float, decimals: int = TIME_DECIMALS) -> float:
    """Seconds of a frame, truncated toward zero.

    Rounding is wrong here: at 30 fps, frame 83 is 2.766666 s. Writing
    2.767 places the mark on frame 84. An editable project or an observation
    quoted to another agent must not drift a frame.
    """
    scale = 10 ** decimals
    return math.floor(frame / fps * scale) / scale


def require_tools() -> None:
    missing = [t for t in (FFMPEG, FFPROBE) if shutil.which(t) is None]
    if missing:
        raise ToolError(
            f"missing: {', '.join(missing)}. Install ffmpeg and put it on PATH."
        )


def write_text(path: Path, text: str) -> None:
    """Write UTF-8 with LF, on 3.9 too.

    Path.write_text gained the newline argument in 3.10. Ubuntu 22.04's
    python3.9 is still in the support matrix, so the file object does it.
    """
    with path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(text)


_FFMPEG_MAJOR: int | None = None


def ffmpeg_major() -> int:
    """Major version of the ffmpeg on PATH.

    `-vsync` was removed in ffmpeg 8; `-fps_mode` was added in 5.0. Neither
    flag works across the whole range, so the version decides which one is
    emitted. Ubuntu 22.04 still ships 4.4, which needs the old flag.
    """
    global _FFMPEG_MAJOR
    if _FFMPEG_MAJOR is None:
        out = run([FFMPEG, "-version"]).decode("utf-8", "replace")
        m = re.search(r"ffmpeg version [nN]?(\d+)\.", out)
        # git builds ("N-118848-...") carry no release number and are always
        # newer than any tagged release, so they take the modern branch.
        _FFMPEG_MAJOR = int(m.group(1)) if m else 99
    return _FFMPEG_MAJOR


def fps_mode_args() -> list[str]:
    return (["-fps_mode", "passthrough"] if ffmpeg_major() >= 5
            else ["-vsync", "0"])


# --- 1. metadata ---------------------------------------------------------

def probe(path: Path) -> dict:
    raw = run([FFPROBE, "-v", "error", "-show_streams", "-show_format",
               "-of", "json", str(path)])
    j = json.loads(raw)
    video = next((s for s in j["streams"] if s["codec_type"] == "video"), None)
    if video is None:
        raise ToolError("no video stream")
    audio = next((s for s in j["streams"] if s["codec_type"] == "audio"), None)

    num, den = video["r_frame_rate"].split("/")
    fps = float(num) / float(den)
    # NTSC stays a fraction. 29.97 is a rounded label and accumulates a
    # one-frame error over a long film; 30000/1001 does not.
    fps_fraction = f"{int(num)}/{int(den)}" if "/" in video["r_frame_rate"] \
        else str(int(fps))
    duration = float(j["format"].get("duration") or 0.0)
    frames = int(video.get("nb_frames") or 0)
    if frames <= 0:
        frames = int(round(duration * fps))

    return {
        "path": str(path),
        "sha256": sha256(path),
        "bytes": path.stat().st_size,
        "fps": fps,
        "fps_fraction": fps_fraction,
        "frames": frames,
        "duration": duration,
        "duration_from_frames": frame_time(frames, fps),
        "width": int(video["width"]),
        "height": int(video["height"]),
        "codec": video.get("codec_name"),
        "audio": None if audio is None else {
            "codec": audio.get("codec_name"),
            "sample_rate": int(audio["sample_rate"]),
            "channels": int(audio["channels"]),
        },
    }


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --- 2. per-frame signals ------------------------------------------------

def _parse_meta(blob: str) -> list[dict]:
    """Turn ffmpeg `metadata=print` output into one dict per frame."""
    out: list[dict] = []
    cur: dict = {}
    for line in blob.splitlines():
        m = re.match(r"frame:\s*(\d+).*pts_time:([0-9.]+)", line)
        if m:
            if cur:
                out.append(cur)
            cur = {"n": int(m.group(1)), "t": float(m.group(2))}
            continue
        # keys come as lavfi.signalstats.YAVG and as bare lavfi.scene_score
        m = re.match(r"lavfi\.(?:[a-z]+\.)?([A-Za-z_]+)=(-?[0-9.]+)", line)
        if m and cur:
            cur[m.group(1)] = float(m.group(2))
    if cur:
        out.append(cur)
    return out


def scene_scores(path: Path, work: Path) -> list[tuple[int, float]]:
    """Scene-change score per frame, computed by ffmpeg's scene filter."""
    meta = work / "_scene.txt"
    if meta.exists():
        meta.unlink()
    # Relative filename + cwd: avoids escaping Windows drive letters into a
    # filtergraph, which breaks on the colon.
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(path),
         "-vf", "scale=160:-1,select='gt(scene,0)',metadata=print:file=_scene.txt",
         "-f", "null", "-"], cwd=work)
    rows = _parse_meta(meta.read_text(encoding="utf-8", errors="replace"))
    return [(r["n"], r.get("scene_score", 0.0)) for r in rows if "t" in r]


def frame_stats(path: Path, work: Path) -> list[dict]:
    """Luma mean and mean abs difference per frame, via signalstats."""
    meta = work / "_stats.txt"
    if meta.exists():
        meta.unlink()
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(path),
         "-vf", "scale=160:-1,signalstats,metadata=print:file=_stats.txt",
         "-f", "null", "-"], cwd=work)
    return _parse_meta(meta.read_text(encoding="utf-8", errors="replace"))


def median_diffs(path: Path, meta: dict) -> tuple[list[float], list[float], list[int]]:
    """Median absolute frame difference, per frame, plus a local signal.

    The global median is the cut detector: a hand moving across a close-up
    changes a small share of the pixels and leaves it unmoved. That same
    property hides a real change -- a picture-in-picture, a punch-in, an
    inset -- which alters one tile without moving the global median. So the
    64 px frame is also split into 4x4 tiles; the hottest tile is reported
    separately as `local` and must never be promoted to a cut on its own.

    Returns (median, local, tile_id). No numpy; swscale does the downscale.
    """
    tw = 64
    th = max(2, int(round(tw * meta["height"] / meta["width"] / 2)) * 2)
    raw = run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(path),
               "-vf", f"scale={tw}:{th},format=gray", *fps_mode_args(),
               "-f", "rawvideo", "-pix_fmt", "gray", "-"])
    cell = tw * th
    n = len(raw) // cell
    tx = [i * tw // 4 for i in range(5)]
    ty = [i * th // 4 for i in range(5)]
    tiles = [(tx[x], ty[y], tx[x + 1], ty[y + 1])
             for y in range(4) for x in range(4)]

    median: list[float] = [0.0]
    local: list[float] = [0.0]
    tile_id: list[int] = [-1]
    prev = raw[0:cell]
    from operator import sub
    for i in range(1, n):
        cur = raw[i * cell:(i + 1) * cell]
        if len(cur) < cell:
            break
        d = list(map(abs, map(sub, cur, prev)))
        s = sorted(d)
        median.append(float(s[len(s) // 2]))

        best, best_tile = 0.0, -1
        for ti, (x0, y0, x1, y1) in enumerate(tiles):
            vals: list[int] = []
            for yy in range(y0, y1):
                off = yy * tw
                vals.extend(d[off + x0:off + x1])
            vals.sort()
            m = float(vals[len(vals) // 2])
            if m > best:
                best, best_tile = m, ti
        local.append(best)
        tile_id.append(best_tile)
        prev = cur
    return median, local, tile_id


# --- 3. segmentation -----------------------------------------------------

def _median(v: list[float], a: int, b: int) -> float:
    s = sorted(v[max(0, a):min(len(v), b)])
    return s[len(s) // 2] if s else 0.0


def segment(fps: float, n_frames: int,
            scenes: list[tuple[int, float]],
            stats: list[dict],
            medians: list[float],
            local: list[float] | None = None,
            tile_ids: list[int] | None = None) -> dict:
    """Cut + fade detection.

    A cut is decided by the MEDIAN frame difference, not the mean and not
    ffmpeg's scene score. Both of those fire on local motion: a hand or a
    pan moves enough pixels to cross a mean-based threshold while the bulk
    of the image is unchanged. The median ignores the moving part.

    ffmpeg's scene score is still computed and reported per mark, because
    agreement between two independent detectors is evidence and
    disagreement is a reason to look at the frames.
    """
    n_frames = min(n_frames, len(medians), len(stats))
    luma = [s.get("YAVG", 0.0) for s in stats][:n_frames]
    ydif = [s.get("YDIF", 0.0) for s in stats][:n_frames]
    md = medians[:n_frames]
    score_at = {f: s for f, s in scenes}

    # --- cuts: cluster consecutive hot frames, keep the peak
    hot = [i for i in range(1, n_frames) if md[i] > MED_CUT]
    groups: list[list[int]] = []
    for f in hot:
        if groups and f - groups[-1][-1] <= 4:
            groups[-1].append(f)
        else:
            groups.append([f])

    cuts = []
    flashes = 0
    for g in groups:
        f = max(g, key=lambda i: md[i])
        before = _median(luma, f - 10, f - 2)
        after = _median(luma, f + 8, f + 16)
        # A flash spikes and returns. A cut spikes and stays.
        if abs(after - before) < 12 and abs(luma[f] - before) > 30:
            flashes += 1
            continue
        jump = luma[min(n_frames - 1, f)] - luma[max(0, f - 3)]
        kind = "branco" if jump > 45 or luma[f] > 225 else "seco"
        cuts.append({"frame": f, "median": round(md[f], 1),
                     "scene": round(score_at.get(f, 0.0), 3),
                     "kind": kind})

    # --- suspects: a tile changes and stays changed while the global median
    # does not move. A hand crosses tiles; a picture-in-picture or a punch-in
    # stays in one. Never a cut -- an instruction to open the frames.
    suspects: list[dict] = []
    loc = local or []
    tids = tile_ids or []
    if loc and tids:
        run_start = -1
        run_tile = -1
        run_peak = 0.0

        def close_run(end: int) -> None:
            if run_start >= 0 and end - run_start >= SUSPECT_MIN:
                mid = (run_start + end) // 2
                if any(abs(mid - c["frame"]) <= MERGE_GAP for c in cuts):
                    return
                suspects.append({"frame": mid, "start": run_start,
                                 "end": end, "tile": run_tile,
                                 "local": round(run_peak, 1),
                                 "median": round(md[min(mid, len(md) - 1)], 1)})

        for f in range(1, min(n_frames, len(loc), len(tids))):
            t = tids[f]
            hot_tile = loc[f] > LOCAL_SUSPECT and t >= 0
            if hot_tile and t == run_tile:
                run_peak = max(run_peak, loc[f])
            else:
                close_run(f)
                if hot_tile:
                    run_start, run_tile, run_peak = f, t, loc[f]
                else:
                    run_start, run_tile, run_peak = -1, -1, 0.0
        close_run(min(n_frames, len(loc)))

    # --- fades: accumulated luma drift with no cut inside the window
    cut_frames = {c["frame"] for c in cuts}
    fades = []
    i = 0
    while i + FADE_WINDOW < n_frames:
        drift = luma[i + FADE_WINDOW] - luma[i]
        inside = range(i + 1, i + FADE_WINDOW)
        clean = (max((score_at.get(k, 0.0) for k in inside), default=0.0)
                 < FADE_MAX_SCENE)
        alive = (sum(ydif[k] for k in inside) / FADE_WINDOW) > FADE_FLOOR
        blocked = any(i <= c <= i + FADE_WINDOW for c in cut_frames)
        # A fade is monotone drift: every value sits between the endpoints.
        # A flash spikes out of that band and must not qualify.
        lo = min(luma[i], luma[i + FADE_WINDOW]) - FADE_TOLERANCE
        hi = max(luma[i], luma[i + FADE_WINDOW]) + FADE_TOLERANCE
        monotone = all(lo <= luma[k] <= hi for k in inside)
        # A fade is monotone drift made of small steps. A flash is one big
        # step, and it can sit exactly on a window endpoint -- so the
        # endpoint band alone is not enough. Cap the largest single step.
        smooth = max((ydif[k] for k in inside), default=0.0) < FADE_SMOOTH_MAX
        if (abs(drift) > FADE_DRIFT and clean and alive
                and monotone and smooth and not blocked):
            fades.append({"frame": i + FADE_WINDOW // 2,
                          "drift": round(drift, 1), "kind": "fade"})
            i += FADE_WINDOW
        else:
            i += 1

    # --- boundaries
    marks = sorted([(c["frame"], c["kind"]) for c in cuts]
                   + [(f["frame"], f"fade{f['drift']:+.0f}") for f in fades])
    merged: list[tuple[int, str]] = []
    for f, kind in marks:
        if merged and f - merged[-1][0] < MERGE_GAP:
            # fade-out + fade-in of the same join: average, keep first kind
            merged[-1] = ((merged[-1][0] + f) // 2, merged[-1][1])
            continue
        merged.append((f, kind))

    bounds = [0] + [f for f, _ in merged if MIN_SCENE <= f <= n_frames - MIN_SCENE] + [n_frames]
    bounds = sorted(set(bounds))

    origin = {f: k for f, k in merged}
    scenes_out = []
    for idx in range(len(bounds) - 1):
        a, b = bounds[idx], bounds[idx + 1]
        kind = origin.get(a, "inicio")
        if kind.startswith("fade"):
            kind = f"fade {kind[4:]}"
        scenes_out.append({
            "n": idx + 1,
            "start": frame_time(a, fps),
            "end": frame_time(b, fps),
            "dur": frame_time(b - a, fps),
            "frames": [a, b],
            "origin": kind,
        })

    return {
        "cuts": cuts,
        "fades": fades,
        "suspects": suspects,
        "scenes": scenes_out,
        # two different numbers, both true: how many frames crossed the
        # threshold, and how many of those clusters were neither a cut nor a
        # flash. Frames inside a real cut are not "rejected motion".
        "hot_frames": len(hot),
        "events": len(groups),
        "rejected": max(0, len(groups) - len(cuts) - flashes),
        "flashes": flashes,
        "frames": n_frames,
        "fps": fps,
    }


# --- 4. contact sheets ---------------------------------------------------

def _draw_label(cell: bytearray, x: int, y: int, text: str, w: int) -> None:
    """Burn a frame number into an RGB24 cell using the bitmap digits."""
    pad = 3
    box_w = (len(text) * 6 + 1) * LABEL + pad * 2
    box_h = 7 * LABEL + pad * 2
    for yy in range(y, min(len(cell) // (w * 3), y + box_h)):
        for xx in range(x, min(w, x + box_w)):
            o = (yy * w + xx) * 3
            cell[o] = cell[o + 1] = cell[o + 2] = 0
    cx = x + pad
    for ch in text:
        rows = DIGITS.get(ch)
        if rows is None:
            cx += 6 * LABEL
            continue
        for ry, row in enumerate(rows):
            for rx, bit in enumerate(row):
                if bit != "1":
                    continue
                for dy in range(LABEL):
                    for dx in range(LABEL):
                        px = cx + rx * LABEL + dx
                        py = y + pad + ry * LABEL + dy
                        if px >= w:
                            continue
                        o = (py * w + px) * 3
                        cell[o] = cell[o + 1] = cell[o + 2] = 255
        cx += 6 * LABEL


def _extract_cells(path: Path, frames: list[int], work: Path,
                   cell_w: int = GRID_W, cell_h: int = GRID_H) -> bytes:
    """Decode the requested frames once, in order, into raw RGB24 cells."""
    if not frames:
        raise ToolError("no frames requested")
    expr = "+".join(f"eq(n\\,{f})" for f in frames)
    vf = (f"select='{expr}'"
          f",scale={cell_w}:{cell_h}:force_original_aspect_ratio=decrease"
          f",pad={cell_w}:{cell_h}:(ow-iw)/2:(oh-ih)/2")
    return run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(path),
                "-vf", vf, *fps_mode_args(),
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])


def _paint_sheet(raw: bytes, frames: list[int], out: Path, work: Path,
                 cell_w: int = GRID_W, cell_h: int = GRID_H,
                 cols: int = GRID_COLS) -> Path:
    cell_bytes = cell_w * cell_h * 3
    got = len(raw) // cell_bytes
    if got < len(frames):
        frames = frames[:got]
    rows = (len(frames) + cols - 1) // cols
    grid_w, grid_h = cols * cell_w, rows * cell_h
    canvas = bytearray(grid_w * grid_h * 3)

    for i, f in enumerate(frames):
        chunk = raw[i * cell_bytes:(i + 1) * cell_bytes]
        if len(chunk) < cell_bytes:
            break
        gx, gy = (i % cols) * cell_w, (i // cols) * cell_h
        for row in range(cell_h):
            src = row * cell_w * 3
            dst = ((gy + row) * grid_w + gx) * 3
            canvas[dst:dst + cell_w * 3] = chunk[src:src + cell_w * 3]
        _draw_label(canvas, gx + 2, gy + 2, str(f), grid_w)

    ppm = work / f"_grid_{out.stem}.ppm"
    with ppm.open("wb") as fh:
        fh.write(f"P6\n{grid_w} {grid_h}\n255\n".encode())
        fh.write(bytes(canvas))
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(ppm),
         "-y", "-q:v", "3", str(out)])
    ppm.unlink(missing_ok=True)
    return out


def contact_sheet(path: Path, frames: list[int], out: Path,
                  work: Path, cell_w: int = GRID_W, cell_h: int = GRID_H,
                  cols: int = GRID_COLS) -> Path:
    """One JPEG, N cells, each cell stamped with its source frame number."""
    raw = _extract_cells(path, frames, work, cell_w, cell_h)
    return _paint_sheet(raw, frames, out, work, cell_w, cell_h, cols)


def contact_sheets_batch(path: Path, groups: list[list[int]],
                         outs: list[Path], work: Path,
                         cell_w: int = GRID_W, cell_h: int = GRID_H,
                         cols: int = GRID_COLS) -> list[Path]:
    """Many sheets, one decode of the source file.

    ffmpeg's select filter walks the whole film for every sheet. Ten sheets
    cost ten full decodes. Taking the union of every requested frame in one
    pass and painting the sheets from that buffer collapses it to one.
    """
    if not groups:
        return []
    all_frames = sorted({f for g in groups for f in g})
    raw = _extract_cells(path, all_frames, work, cell_w, cell_h)
    cell_bytes = cell_w * cell_h * 3
    got = len(raw) // cell_bytes
    index = {f: i for i, f in enumerate(all_frames) if i < got}
    written = []
    for group, out in zip(groups, outs):
        picked = [f for f in group if f in index]
        if not picked:
            continue
        buf = b"".join(raw[index[f] * cell_bytes:(index[f] + 1) * cell_bytes]
                       for f in picked)
        written.append(_paint_sheet(buf, picked, out, work,
                                    cell_w, cell_h, cols))
    return written


def _cell_count(scenes: list[dict], fps: float, step: float,
                lo: int) -> int:
    total = 0
    for s in scenes:
        a, b = s["frames"]
        dur = max(0, b - a) / fps if fps else 0.0
        total += max(lo, int(-(-dur // step)) if step > 0 else lo)
    return total


def plan_cells(scenes: list[dict], fps: float,
               step: float = SHEET_STEP_SEC,
               lo: int = SHEET_MIN_PER_SCENE,
               total_max: int = SHEET_TOTAL_MAX) -> dict:
    """Pick overview frames by density: one cell per `step` seconds.

    The count comes from duration, never from a constant per scene. A 14 s
    scene gets twelve cells; a 0.6 s insert gets two.

    The only cap is on the whole file, because pages are the expensive thing
    and a scene cap reintroduces exactly the blindness this replaces (a 29 s
    scene capped at 16 cells leaves 1.8 s between samples). If a file is long
    enough to exceed `total_max` cells, the step is raised for the whole file
    and the raised step is reported -- never silently.
    """
    eff = step
    total = _cell_count(scenes, fps, eff, lo)
    while total > total_max and eff < 120.0:
        eff *= 1.15
        total = _cell_count(scenes, fps, eff, lo)

    cells: list[int] = []
    per_scene: list[dict] = []
    for s in scenes:
        a, b = s["frames"]
        span = max(0, b - a)
        dur = span / fps if fps else 0.0
        want = int(-(-dur // eff)) if eff > 0 else lo
        want = max(lo, min(want, max(lo, span)))
        picks: list[int] = []
        for k in range(want):
            f = a + int(round(k * span / max(1, want)))
            f = min(f, max(a, b - 1))
            if f not in picks:
                picks.append(f)
        per_scene.append({"scene": s["n"], "frames": [a, b],
                          "dur": round(dur, 2), "cells": len(picks),
                          "seconds_per_cell": round(dur / len(picks), 2)
                          if picks else None,
                          "pick": picks})
        for f in picks:
            if f not in cells:
                cells.append(f)
    return {"cells": cells, "scenes": per_scene,
            "step": round(eff, 2), "step_raised": eff > step}


def dense_windows(scenes: list[dict], fps: float,
                  threshold: float = LONG_SCENE_WARN,
                  step: float = DENSE_STEP_SEC) -> list[dict]:
    """Scenes long enough that the overview cannot be trusted alone."""
    out = []
    for s in scenes:
        a, b = s["frames"]
        dur = (b - a) / fps if fps else 0.0
        if dur <= threshold:
            continue
        want = max(2, int(-(-dur // step)))
        out.append({"scene": s["n"], "frames": [a, b], "dur": round(dur, 2),
                    "cells": want, "step_sec": step,
                    "cmd": f"{a}-{b}"})
    return out


# --- 5. audio ------------------------------------------------------------

def audio_slice(path: Path, meta: dict, spans: list[tuple[int, int]],
                out_dir: Path, gain: bool = True) -> list[Path]:
    """Cut audio by FRAME index, so sound shares the video's clock."""
    rate = 44100
    pcm = run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(path),
               "-vn", "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"])
    sample = array.array("h")
    sample.frombytes(pcm)
    spf = rate / meta["fps"]
    out_paths = []
    for start, end in spans:
        a = int(round(start * spf))
        b = min(len(sample), int(round(end * spf)))
        if b <= a:
            continue
        chunk = sample[a:b]
        if gain:
            peak = max((abs(v) for v in chunk), default=0)
            if peak:
                k = min(8.0, 0.72 * 32767 / peak)
                chunk = array.array("h", (int(v * k) for v in chunk))
        name = out_dir / f"a_{start:04d}_{end:04d}.wav"
        with wave.open(str(name), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(chunk.tobytes())
        out_paths.append(name)
    return out_paths


# --- 6. report -----------------------------------------------------------

def report_md(meta: dict, seg: dict, out_dir: Path,
              cov: dict | None = None) -> str:
    lines = [
        f"# {Path(meta['path']).name}",
        "",
        f"- frames: **{meta['frames']}**  |  fps: **{meta['fps_fraction']}** "
        f"({meta['fps']:.6f})  |  {meta['width']}x{meta['height']}",
        f"- duration: container {meta['duration']:.4f} s | "
        f"frames/fps **{meta['duration_from_frames']:.6f} s** "
        "(audio length is not the film length)",
        f"- sha256: `{meta['sha256'][:16]}...`",
        f"- audio: {meta['audio']['codec'] if meta['audio'] else 'none'}",
        "",
        "## Scenes",
        "",
        "Times are frame / fps, truncated to 6 places. Never rounded: "
        "rounding adds a frame.",
        "",
        "| # | start | end | dur | origin | cells |",
        "|---:|---:|---:|---:|---|---:|",
    ]
    cells_by_scene = {c["scene"]: c for c in (cov or {}).get("scenes", [])}
    for s in seg["scenes"]:
        c = cells_by_scene.get(s["n"])
        n = c["cells"] if c else "-"
        lines.append(f"| {s['n']} | {s['start']:.6f} | {s['end']:.6f} "
                     f"| {s['dur']:.6f} | {s['origin']} | {n} |")
    lines += [
        "",
        f"cuts {len(seg['cuts'])} | fades {len(seg['fades'])} | "
        f"scenes {len(seg['scenes'])} | flash rejeitado {seg['flashes']}",
        f"frames acima do limiar {seg.get('hot_frames', '-')} em "
        f"{seg.get('events', '-')} eventos | movimento rejeitado "
        f"{seg['rejected']} | cells {cov['cells'] if cov else '-'}",
        "",
    ]

    if seg.get("suspects"):
        lines += ["## Suspects (local change, not a cut)", "",
                  "A tile changed and stayed changed while the global median "
                  "did not move. Open the probe sheets; do not count these "
                  "as cuts.", ""]
        for s in seg["suspects"]:
            lines.append(
                f"- frame {s['start']}-{s['end']} (mid {s['frame']}, "
                f"tile {s['tile']}, local {s['local']}, "
                f"median {s['median']})")
        lines.append("")

    if cov and cov.get("probe_pages"):
        lines += [
            "## Consecutive frames at every mark",
            "",
            f"±{PROBE_RADIUS} frames around every cut, fade and suspect, "
            "in frame order. A one-frame flash, a blur and the direction "
            "of an entrance only exist here:",
            "",
            "- " + ", ".join(f"`{p}`" for p in cov["probe_pages"]),
            "",
        ]

    if cov:
        spc = cov.get("seconds_per_cell")
        lines += [
            "## Coverage",
            "",
            f"{cov['cells']} overview cells for {cov['frames']} frames "
            f"-- **1 cell every {spc:.2f} s**.",
            "",
        ]
        worst = cov.get("longest_scene")
        if worst:
            lines.append(
                f"Longest scene: **#{worst['scene']}**, {worst['dur']:.2f} s, "
                f"{worst['cells']} cells, one every "
                f"{worst['seconds_per_cell']:.2f} s.")
            lines.append("")
        if cov.get("dense"):
            lines += [
                f"Scenes over {LONG_SCENE_WARN:g} s get their own dense sheet "
                f"at 1 cell every {DENSE_STEP_SEC:g} s. Overview alone is a "
                "sample, not a reading:",
                "",
            ]
            for d in cov["dense"]:
                pages = ", ".join(f"`{p}`" for p in
                                  d.get("sheets", [f"folhas/denso_{d['scene']:02d}.jpg"]))
                lines.append(
                    f"- scene {d['scene']}: {d['frames'][0]}-{d['frames'][1]} "
                    f"({d['dur']:.2f} s, {d['cells']} cells) -> {pages}")
            lines.append("")

    lines += [
        "## Next step (do not skip)",
        "",
        "The scene table above is **structure only**. It says where shots "
        "begin and end. It does not read text, does not describe content, "
        "and does not judge rhythm.",
        "",
        "Read `manifest.json`, then open the contact sheets in "
        "`folhas/`. Every cell has its frame number burned in. Quote frame "
        "numbers, never 'around 12 seconds'.",
        "",
    ]
    return "\n".join(lines)


def manifest(meta: dict, seg: dict, out_dir: Path,
             cov: dict | None = None) -> dict:
    """What the model must read, in what order, at what resolution."""
    by_scene = {c["scene"]: c for c in (cov or {}).get("scenes", [])}
    items = []
    for s in seg["scenes"]:
        c = by_scene.get(s["n"], {})
        items.append({"scene": s["n"], "start": s["start"], "end": s["end"],
                      "dur": s["dur"],
                      "read_frames": c.get("pick", []),
                      "seconds_per_cell": c.get("seconds_per_cell")})
    out = {
        "source": {k: meta[k] for k in ("path", "sha256", "fps", "frames",
                                        "duration", "width", "height")},
        "clock": {
            "fps": meta["fps_fraction"],
            "session_rule": "duration = frames / fps, not audio length",
            "frames_to_seconds": f"frame / fps, truncate to {TIME_DECIMALS} "
                                 "places -- rounding lands a frame late",
        },
        "sampling": {
            "note": "cells are stamped with source frame numbers",
            "fps_equation": "seconds = frame / fps",
            "rule": (f"one overview cell per {SHEET_STEP_SEC:g} s of footage, "
                     f"min {SHEET_MIN_PER_SCENE} per scene, whole-file budget "
                     f"{SHEET_TOTAL_MAX}"),
            "probes": (f"±{PROBE_RADIUS} consecutive frames around every "
                       "cut, fade and suspect"),
        },
        "suspects": seg.get("suspects", []),
        "scenes": items,
        "limits": [
            "no text reading in this pass -- read the sheets",
            "no audio transcription in this pass",
            "soft crossfades below FADE_DRIFT are not detected",
            "a suspect is a local change to inspect, never a counted cut",
        ],
    }
    if cov:
        out["coverage"] = {
            "frames": cov["frames"],
            "cells": cov["cells"],
            "seconds_per_cell": cov["seconds_per_cell"],
            "longest_scene": cov.get("longest_scene"),
            "dense_sheets": [
                {"scene": d["scene"], "frames": d["frames"],
                 "sheet": d.get("sheets", [f"folhas/denso_{d['scene']:02d}.jpg"])[0]}
                for d in cov.get("dense", [])
            ],
            "probe_pages": cov.get("probe_pages", []),
        }
        out["limits"].append(
            "an overview cell is a sample; scenes over "
            f"{LONG_SCENE_WARN:g} s have a dense sheet -- open it"
        )
    return out


# --- CLI -----------------------------------------------------------------

def cmd_scan(args) -> int:
    require_tools()
    src = Path(args.video).expanduser().resolve()
    if not src.is_file():
        raise ToolError(f"not a file: {src}")
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    sheets = out / "folhas"
    sheets.mkdir(exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="vidprobe_") as tmp:
        work = Path(tmp)
        meta = probe(src)
        scenes = scene_scores(src, work)
        stats = frame_stats(src, work)
        medians, locals_, tile_ids = median_diffs(src, meta)
        seg = segment(meta["fps"], meta["frames"], scenes, stats, medians,
                      locals_, tile_ids)

        # metrics table, one row per frame. `local` is a hotspot, not a cut.
        with (out / "metrics.tsv").open("w", encoding="utf-8", newline="\n") as f:
            f.write("frame\tsec\tYAVG\tYDIF\tmedian\tlocal\ttile\tscene\n")
            sc = {n: s for n, s in scenes}
            for i, r in enumerate(stats):
                med = medians[i] if i < len(medians) else 0.0
                loc = locals_[i] if i < len(locals_) else 0.0
                tile = tile_ids[i] if i < len(tile_ids) else -1
                f.write(f"{r['n']}\t{r['t']:.4f}\t{r.get('YAVG', 0):.3f}\t"
                        f"{r.get('YDIF', 0):.3f}\t{med:.1f}\t{loc:.1f}\t"
                        f"{tile}\t{sc.get(r['n'], 0):.4f}\n")

        # Every sheet is planned first, then decoded once. Doing an ffmpeg
        # pass per sheet walks the whole film each time and costs minutes.
        sheet_groups: list[list[int]] = []
        sheet_outs: list[Path] = []

        # overview cells: density, not a fixed count per scene
        plan = plan_cells(seg["scenes"], meta["fps"])
        cells = [c for c in plan["cells"] if 0 <= c < meta["frames"]]
        for i in range(0, len(cells), SHEET_CELLS_PER_PAGE):
            sheet_groups.append(cells[i:i + SHEET_CELLS_PER_PAGE])
            sheet_outs.append(
                sheets / f"folha_{i // SHEET_CELLS_PER_PAGE + 1:02d}.jpg")

        # the blind spot closes here, not in the prompt: any scene long
        # enough for two overview cells to straddle a transition gets its
        # own densely sampled sheet, generated whether or not anyone asks.
        dense = dense_windows(seg["scenes"], meta["fps"])
        for d in dense:
            a, b = d["frames"]
            step = max(1, int(round(DENSE_STEP_SEC * meta["fps"])))
            frames = list(range(a, b, step)) or [a]
            pages = [frames[i:i + SHEET_CELLS_PER_PAGE]
                     for i in range(0, len(frames), SHEET_CELLS_PER_PAGE)]
            for pno, page in enumerate(pages, 1):
                suffix = f"_{chr(96 + pno)}" if len(pages) > 1 else ""
                sheet_groups.append(page)
                sheet_outs.append(
                    sheets / f"denso_{d['scene']:02d}{suffix}.jpg")
            d["sheets"] = [f"folhas/denso_{d['scene']:02d}"
                           + (f"_{chr(96 + i)}" if len(pages) > 1 else "")
                           + ".jpg" for i in range(1, len(pages) + 1)]

        # Consecutive frames around every mark. A sheet a second apart
        # cannot show which way a thing enters, a blur at a cut, or a
        # one-frame flash. These are read, not measured.
        marks = sorted({c["frame"] for c in seg["cuts"]}
                       | {f["frame"] for f in seg["fades"]}
                       | {s["frame"] for s in seg["suspects"]})
        probes: list[int] = []
        probe_ranges: list[list[int]] = []
        for m in marks:
            span = [f for f in range(max(0, m - PROBE_RADIUS),
                                     min(meta["frames"], m + PROBE_RADIUS + 1))]
            if span:
                probe_ranges.append(span)
                for f in span:
                    if f not in probes:
                        probes.append(f)
        probes_dir = out / "probes"
        probe_pages: list[str] = []
        probe_cells = sorted(probes)
        if probe_cells:
            probes_dir.mkdir(exist_ok=True)
            for i in range(0, len(probe_cells), SHEET_CELLS_PER_PAGE):
                page = probe_cells[i:i + SHEET_CELLS_PER_PAGE]
                name = f"probe_{i // SHEET_CELLS_PER_PAGE + 1:02d}.jpg"
                sheet_groups.append(page)
                sheet_outs.append(probes_dir / name)
                probe_pages.append(f"probes/{name}")

        contact_sheets_batch(src, sheet_groups, sheet_outs, work,
                             cols=GRID_COLS)

        cov = {
            "frames": meta["frames"],
            "cells": len(cells),
            "step": plan["step"],
            "step_raised": plan["step_raised"],
            "seconds_per_cell": round(
                (meta["frames"] / meta["fps"]) / max(1, len(cells)), 2),
            "scenes": plan["scenes"],
            "dense": dense,
            "probe_ranges": probe_ranges,
            "probe_pages": probe_pages,
        }
        if plan["scenes"]:
            cov["longest_scene"] = max(plan["scenes"], key=lambda c: c["dur"])

    write_text(out / "cenas.json",
               json.dumps({"meta": meta, "segment": seg, "coverage": cov},
                          ensure_ascii=False, indent=2))
    write_text(out / "manifest.json",
               json.dumps(manifest(meta, seg, out, cov),
                          ensure_ascii=False, indent=2))
    md = report_md(meta, seg, out, cov)
    write_text(out / "relatorio.md", md)

    print(md)
    print(f"written: {out}")
    return 0


def cmd_sheet(args) -> int:
    require_tools()
    src = Path(args.video).expanduser().resolve()
    out = Path(args.out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    frames: list[int] = []
    for part in args.frames.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-")
            step = args.step
            frames += list(range(int(a), int(b) + 1, step))
        else:
            frames.append(int(part))
    with tempfile.TemporaryDirectory(prefix="vidprobe_") as tmp:
        p = contact_sheet(src, frames, out, Path(tmp), cols=args.cols)
    print(p)
    return 0


def cmd_audio(args) -> int:
    require_tools()
    src = Path(args.video).expanduser().resolve()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    meta = probe(src)
    if not meta["audio"]:
        raise ToolError("no audio stream")
    spans = []
    for part in args.spans.split(","):
        a, b = part.split("-")
        spans.append((int(a), int(b)))
    paths = audio_slice(src, meta, spans, out, gain=not args.no_gain)
    for p in paths:
        print(p)
    return 0


def cmd_verify(args) -> int:
    require_tools()
    src = Path(args.video).expanduser().resolve()
    meta = probe(src)
    print(json.dumps(meta, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="vidprobe",
        description="Deterministic video measurement. ffmpeg + stdlib only.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="full pass: metadata, cuts, fades, scenes, sheets")
    s.add_argument("video")
    s.add_argument("-o", "--out", default="vidprobe_out")
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("sheet", help="contact sheet for explicit frames")
    s.add_argument("video")
    s.add_argument("frames", help="e.g. 0,120,500-520")
    s.add_argument("-o", "--out", default="folha.jpg")
    s.add_argument("--step", type=int, default=1, help="step inside a-b ranges")
    s.add_argument("--cols", type=int, default=GRID_COLS)
    s.set_defaults(func=cmd_sheet)

    s = sub.add_parser("audio", help="slice audio by FRAME index")
    s.add_argument("video")
    s.add_argument("spans", help="e.g. 0-300,600-900")
    s.add_argument("-o", "--out", default="audio")
    s.add_argument("--no-gain", action="store_true")
    s.set_defaults(func=cmd_audio)

    s = sub.add_parser("verify", help="metadata + sha256, no decoding")
    s.add_argument("video")
    s.set_defaults(func=cmd_verify)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ToolError as exc:
        print(f"vidprobe: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
