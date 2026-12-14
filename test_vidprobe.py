#!/usr/bin/env python3
"""Self-contained regression test for vidprobe.

No fixture video is shipped. The test synthesises one with ffmpeg, so it
runs anywhere ffmpeg runs and never depends on a binary in git.

The clip has exactly two things a naive detector gets wrong:

    red 0-3 s  |  white flash at 1.47-1.50 s  |  hard cut at 3.0 s  |  blue

A mean-based or scene-score-based detector fires on the flash. vidprobe
must reject it and keep the cut. If this test fails, the tool's central
claim is false.

    python test_vidprobe.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLI = HERE / "vidprobe.py"

sys.path.insert(0, str(HERE))
import vidprobe  # noqa: E402  (path set above)

FPS = 30
CLIP_SECONDS = 6
EXPECTED_FRAMES = FPS * CLIP_SECONDS
CUT_FRAME = 3 * FPS          # 90
FLASH_FRAMES = (44, 45)      # inside the red half


def sh(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def build_clip(path: Path) -> None:
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=0x8a3020:s=320x240:d=3:r={FPS}",
        "-f", "lavfi", "-i", f"color=c=0x203080:s=320x240:d=3:r={FPS}",
        "-filter_complex",
        "[0:v][1:v]concat=n=2:v=1,"
        f"drawbox=c=white:t=fill:enable='between(n,{FLASH_FRAMES[0]},{FLASH_FRAMES[1]})',"
        "format=yuv420p",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
        str(path),
    ]
    r = sh(cmd)
    if r.returncode != 0:
        raise SystemExit("ffmpeg could not build the test clip:\n"
                         + r.stderr.decode("utf-8", "replace")[-1500:])


def main() -> int:
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(("  PASS  " if ok else "  FAIL  ") + name
              + (f"   [{detail}]" if detail else ""))
        if not ok:
            failures.append(name + (" " + detail if detail else ""))

    # --- sampling density, no ffmpeg needed -----------------------------
    # The regression that shipped 1.0.0: two cells per scene regardless of
    # length. A 14 s scene got two samples 7 s apart and a 0.4 s transition
    # between them was invisible. Density must follow duration.
    fake = [
        {"n": 1, "frames": [0, 101]},        # 3.37 s
        {"n": 2, "frames": [101, 520]},      # 13.97 s
        {"n": 3, "frames": [520, 543]},      # 0.77 s
        {"n": 4, "frames": [543, 1416]},     # 29.10 s
    ]
    plan = vidprobe.plan_cells(fake, FPS)
    by = {c["scene"]: c for c in plan["scenes"]}

    print("\nvidprobe sampling rules (no ffmpeg)")
    check("14 s scene gets >= 11 cells", by[2]["cells"] >= 11,
          f'{by[2]["cells"]} cells, {by[2]["seconds_per_cell"]} s each')
    check("29 s scene keeps the density", by[4]["cells"] >= 24,
          f'{by[4]["cells"]} cells, {by[4]["seconds_per_cell"]} s each')
    check("0.8 s insert still gets both ends", by[3]["cells"] == 2,
          f'{by[3]["cells"]} cells')
    check("no cell stands more than 1.5 s from the next",
          all(c["seconds_per_cell"] <= plan["step"] * 1.5
              for c in plan["scenes"] if c["dur"] > plan["step"]),
          f'step {plan["step"]}: '
          + str([[c["scene"], c["seconds_per_cell"]] for c in plan["scenes"]]))
    check("cells are sorted and unique",
          plan["cells"] == sorted(set(plan["cells"])),
          f'{len(plan["cells"])} cells')

    # a file too long for the page budget raises the step instead of
    # silently under-sampling; the raise must be reported
    huge = [{"n": 1, "frames": [0, 30 * 1800]}]   # 30 minutes, one scene
    big = vidprobe.plan_cells(huge, FPS)
    check("long file stays inside the cell budget",
          len(big["cells"]) <= vidprobe.SHEET_TOTAL_MAX,
          f'{len(big["cells"])} cells, step {big["step"]} s')
    check("raised step is reported, not hidden", big["step_raised"] is True)

    dense = vidprobe.dense_windows(fake, FPS)
    check("long scenes get a dense window", {d["scene"] for d in dense} == {2, 4},
          str([d["scene"] for d in dense]))
    check("short scenes do not", all(d["dur"] > vidprobe.LONG_SCENE_WARN
                                     for d in dense))

    # time is truncated, never rounded -- a rounded mark lands a frame late
    check("frame 83 at 30 fps is 2.766666",
          vidprobe.frame_time(83, 30.0) == 2.766666,
          str(vidprobe.frame_time(83, 30.0)))
    check("truncate stays before the next frame",
          vidprobe.frame_time(83, 30.0) * 30 < 83.0 + 1e-6)
    check("NTSC keeps its fraction",
          vidprobe.frame_time(83, 30000 / 1001) < 2.77,
          str(vidprobe.frame_time(83, 30000 / 1001)))

    check("0/0 rate parses to 0, not a crash",
          vidprobe._parse_rate("0/0") == 0.0
          and vidprobe._parse_rate(None) == 0.0
          and abs(vidprobe._parse_rate("30000/1001") - 29.97) < 0.01)
    check("rotation read from side data and tag",
          vidprobe._rotation({"side_data_list": [{"rotation": -90}]}) == 270
          and vidprobe._rotation({"tags": {"rotate": "90"}}) == 90
          and vidprobe._rotation({}) == 0)

    # --- time thresholds: seconds, calibrated as frames at 30 fps -----
    # 12/15/15/6 frames at 30 fps became 0.4/0.5/0.5/0.2 s in 1.0.4.
    # At 30 fps (and NTSC) the effective counts must be the originals;
    # at other rates the durations, not the counts, must hold.
    check("30 fps keeps the calibrated frame counts",
          vidprobe.effective_threshold_frames(30.0) == {
              "MIN_SCENE": 12, "MERGE_GAP": 15,
              "FADE_WINDOW": 15, "SUSPECT_MIN": 6},
          str(vidprobe.effective_threshold_frames(30.0)))
    check("NTSC keeps the calibrated frame counts",
          vidprobe.effective_threshold_frames(30000 / 1001) == {
              "MIN_SCENE": 12, "MERGE_GAP": 15,
              "FADE_WINDOW": 15, "SUSPECT_MIN": 6})
    check("24 fps scales by time, not by count",
          vidprobe.effective_threshold_frames(24.0) == {
              "MIN_SCENE": 10, "MERGE_GAP": 12,
              "FADE_WINDOW": 12, "SUSPECT_MIN": 5},
          str(vidprobe.effective_threshold_frames(24.0)))
    check("60 fps scales by time, not by count",
          vidprobe.effective_threshold_frames(60.0) == {
              "MIN_SCENE": 24, "MERGE_GAP": 30,
              "FADE_WINDOW": 30, "SUSPECT_MIN": 12},
          str(vidprobe.effective_threshold_frames(60.0)))

    def seg_with_cuts(fps, n, hot_frames):
        stats = [{"YAVG": 100.0, "YDIF": 0.0} for _ in range(n)]
        medians = [0.0] * n
        for f in hot_frames:
            medians[f] = 50.0
        return vidprobe.segment(fps, n, [], stats, medians)

    # a mark 0.33 s in is inside the 0.4 s min scene at BOTH rates:
    # frame 10 of 300 at 30 fps, frame 20 of 600 at 60 fps. With the
    # old frame count (12) the 60 fps mark would have survived.
    seg30 = seg_with_cuts(30.0, 300, [10, 150])
    seg60 = seg_with_cuts(60.0, 600, [20, 300])
    check("min scene is 0.4 s at 30 and 60 fps alike",
          [s["frames"] for s in seg30["scenes"]] == [[0, 150], [150, 300]]
          and [s["frames"] for s in seg60["scenes"]] == [[0, 300], [300, 600]],
          f'30:{[s["frames"] for s in seg30["scenes"]]} '
          f'60:{[s["frames"] for s in seg60["scenes"]]}')
    # two marks 0.33 s apart merge at 60 fps (20 frames < 0.5 s);
    # the old 15-frame gap would have kept them as two events
    seg_merge = seg_with_cuts(60.0, 600, [300, 320])
    check("merge gap is 0.5 s at 60 fps",
          len(seg_merge["scenes"]) == 2
          and seg_merge["scenes"][1]["frames"] == [310, 600],
          str([s["frames"] for s in seg_merge["scenes"]]))

    check("frame spec sorted and deduplicated",
          vidprobe.parse_frames_spec("500,100,100,520-522") ==
          [100, 500, 520, 521, 522])
    for bad, fn in [("reversed range", lambda: vidprobe.parse_frames_spec("9-3")),
                    ("step 0", lambda: vidprobe.parse_frames_spec("1-9", 0)),
                    ("negative frame", lambda: vidprobe.parse_frames_spec("-5")),
                    ("reversed span", lambda: vidprobe.parse_spans_spec("300-0")),
                    ("empty span", lambda: vidprobe.parse_spans_spec("5-5"))]:
        try:
            fn()
            check(f"bad input rejected: {bad}", False, "no error raised")
        except vidprobe.ToolError:
            check(f"bad input rejected: {bad}", True)

    with tempfile.TemporaryDirectory(prefix="vidprobe_test_") as tmp:
        tmpdir = Path(tmp)
        clip = tmpdir / "clip.mp4"
        out = tmpdir / "out"
        build_clip(clip)

        r = sh([sys.executable, str(CLI), "scan", str(clip), "-o", str(out)], cwd=tmpdir)
        if r.returncode != 0:
            print(r.stdout.decode("utf-8", "backslashreplace"))
            print(r.stderr.decode("utf-8", "backslashreplace"))
            raise SystemExit("scan failed")

        data = json.loads((out / "cenas.json").read_text(encoding="utf-8"))
        meta, seg = data["meta"], data["segment"]
        frames_detected = {c["frame"] for c in seg["cuts"]}
        cut_frames = [c["frame"] for c in seg["cuts"]]

        print("\nvidprobe regression")
        check("artefacts carry basename, not absolute path",
              meta["path"] == "clip.mp4", meta["path"])
        check("fps is 30", abs(meta["fps"] - 30.0) < 1e-6, str(meta["fps"]))
        check("frame count", abs(meta["frames"] - EXPECTED_FRAMES) <= 2,
              f'{meta["frames"]} vs {EXPECTED_FRAMES}')
        check("fps kept as a fraction", meta["fps_fraction"] == "30/1",
              str(meta.get("fps_fraction")))
        check("duration from frames, not audio",
              abs(meta["duration_from_frames"] * FPS - EXPECTED_FRAMES) <= 1,
              str(meta.get("duration_from_frames")))
        check("no-audio clip reported as none, scan still works",
              meta["audio"] is None)
        check("probe carries warnings/vfr/rotation fields",
              meta["warnings"] == [] and meta["vfr_suspected"] is False
              and meta["rotation"] == 0)
        check("suspects reported separately from cuts",
              isinstance(seg.get("suspects"), list),
              f'{len(seg.get("suspects", []))} suspects')

        # --- the whole point: the flash must not become a cut
        flash_hits = [f for f in cut_frames
                      if FLASH_FRAMES[0] - 12 <= f <= FLASH_FRAMES[1] + 12]
        check("white flash rejected", not flash_hits, str(flash_hits))
        check("flash counted as rejected", seg["flashes"] >= 1,
              f'flashes={seg["flashes"]}')

        # --- and the real cut must survive
        near_cut = [f for f in cut_frames if abs(f - CUT_FRAME) <= 2]
        check("hard cut at 3.0 s found", len(near_cut) == 1, str(cut_frames))
        check("scene score indexed by source frame, not post-select",
              seg["cuts"] and seg["cuts"][0]["scene"] > 0.1,
              str(seg["cuts"]))
        check("exactly one cut", len(seg["cuts"]) == 1,
              f'{len(seg["cuts"])}: {cut_frames}')
        check("two scenes", len(seg["scenes"]) == 2,
              str([(s["start"], s["end"]) for s in seg["scenes"]]))

        # --- determinism: same file, second run, same numbers
        out2 = tmpdir / "out2"
        sh([sys.executable, str(CLI), "scan", str(clip), "-o", str(out2)], cwd=tmpdir)
        a = (out / "metrics.tsv").read_text(encoding="utf-8")
        b = (out2 / "metrics.tsv").read_text(encoding="utf-8")
        check("metrics.tsv identical across runs", a == b)

        # --- artefact: contact sheet with burned numbers
        sheet = out / "folhas" / "folha_01.jpg"
        check("contact sheet written",
              sheet.is_file() and sheet.stat().st_size > 2000,
              f"{sheet.stat().st_size if sheet.is_file() else 0} B")

        # --- coverage is a reported fact, not a silent assumption
        cov = data.get("coverage", {})
        check("coverage recorded in cenas.json",
              cov.get("cells", 0) >= 4 and cov.get("frames") == meta["frames"],
              f'{cov.get("cells")} cells / {cov.get("frames")} frames')
        check("overview density within spec",
              cov.get("seconds_per_cell", 99) <= vidprobe.SHEET_STEP_SEC * 1.5,
              f'{cov.get("seconds_per_cell")} s per cell')
        man = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        check("metrics carries local and tile columns",
              (out / "metrics.tsv").read_text(encoding="utf-8")
              .splitlines()[0] == "frame\tsec\tYAVG\tYDIF\tmedian\tlocal\ttile\tscene")
        check("probe sheets written at every mark",
              len(cov.get("probe_pages", [])) >= 1
              and all((out / p).is_file() for p in cov.get("probe_pages", [])),
              f'{len(cov.get("probe_pages", []))} pages')
        check("manifest carries the coverage block",
              "coverage" in man and man["coverage"]["cells"] == cov.get("cells"),
              str(man.get("coverage", {}).get("cells")))
        check("manifest states the clock rule",
              "truncate" in man.get("clock", {}).get("frames_to_seconds", ""),
              str(man.get("clock", {}).get("frames_to_seconds")))
        check("no scene claims more cells than frames",
              all(c["cells"] <= (c["frames"][1] - c["frames"][0])
                  for c in cov.get("scenes", [])))

        # --- the report must not promise what the tool cannot do
        report = (out / "relatorio.md").read_text(encoding="utf-8")
        check("report disclaims text reading",
              "does not read text" in report or "structure only" in report)
        check("report states its own coverage", "## Coverage" in report)

        r = sh([sys.executable, str(CLI), "sheet", str(clip), "500,100",
                "-o", str(tmpdir / "s.jpg")], cwd=tmpdir)
        check("sheet past end is a clean error, exit 2",
              r.returncode == 2 and b"past the end" in r.stderr,
              r.stderr.decode("utf-8", "replace")[-120:])
        out3 = tmpdir / "out3"
        r = sh([sys.executable, str(CLI), "scan", str(clip), "-o", str(out3),
                "--med-cut", "999", "--min-scene", "0.4"], cwd=tmpdir)
        d3 = json.loads((out3 / "cenas.json").read_text(encoding="utf-8"))
        check("threshold override works and is recorded",
              r.returncode == 0 and d3["thresholds"]["MED_CUT"] == 999.0
              and len(d3["segment"]["cuts"]) == 0,
              str(d3.get("thresholds")))
        check("time thresholds recorded in seconds + effective frames",
              d3["thresholds"]["MIN_SCENE_SEC"] == 0.4
              and d3["thresholds"]["MERGE_GAP_SEC"] == 0.5
              and d3["thresholds"]["effective_frames"] == {
                  "MIN_SCENE": 12, "MERGE_GAP": 15,
                  "FADE_WINDOW": 15, "SUSPECT_MIN": 6},
              str(d3.get("thresholds")))
        r = sh([sys.executable, str(CLI), "audio", str(clip), "300-0",
                "-o", str(tmpdir / "a")], cwd=tmpdir)
        check("reversed audio span is a clean error, exit 2",
              r.returncode == 2, r.stderr.decode("utf-8", "replace")[-120:])

        # --- fade: gradual drift must be a fade, never a cut
        fade_clip = tmpdir / "fade.mp4"
        sh(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=0x202020:s=320x240:d=4:r={FPS}",
            "-f", "lavfi", "-i", f"color=c=0xd0d0d0:s=320x240:d=4:r={FPS}",
            "-filter_complex",
            "[0:v][1:v]xfade=transition=fade:duration=1:offset=1.5,format=yuv420p",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
            str(fade_clip)])
        fout = tmpdir / "fade_out"
        r = sh([sys.executable, str(CLI), "scan", str(fade_clip),
                "-o", str(fout)], cwd=tmpdir)
        fseg = json.loads((fout / "cenas.json").read_text(encoding="utf-8"))["segment"]
        check("crossfade detected as fade, not cut",
              r.returncode == 0 and len(fseg["fades"]) >= 1
              and len(fseg["cuts"]) == 0,
              f'fades={fseg["fades"]} cuts={fseg["cuts"]}')

        # --- very short video: no crash, one scene
        short_clip = tmpdir / "short.mp4"
        sh(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=0x406040:s=320x240:d=0.5:r={FPS}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
            str(short_clip)])
        sout = tmpdir / "short_out"
        r = sh([sys.executable, str(CLI), "scan", str(short_clip),
                "-o", str(sout)], cwd=tmpdir)
        sdata = json.loads((sout / "cenas.json").read_text(encoding="utf-8"))
        check("0.5 s video scans as one scene",
              r.returncode == 0 and len(sdata["segment"]["scenes"]) == 1,
              f'frames={sdata["meta"]["frames"]}')

        # --- audio slice by frame index, with real audio
        av_clip = tmpdir / "av.mp4"
        sh(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=0x404040:s=320x240:d=4:r={FPS}",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:d=4",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
            "-c:a", "aac", "-shortest", str(av_clip)])
        aout = tmpdir / "audio_out"
        r = sh([sys.executable, str(CLI), "audio", str(av_clip), "30-90",
                "-o", str(aout)], cwd=tmpdir)
        wav = aout / "a_0030_0090.wav"
        # 60 frames at 30 fps = 2 s = 88200 samples = 176400 bytes + header
        check("audio slice 30-90 is 2 s of wav",
              r.returncode == 0 and wav.is_file()
              and abs(wav.stat().st_size - 176444) < 2000,
              f'{wav.stat().st_size if wav.is_file() else 0} B')

    print()
    if failures:
        print(f"{len(failures)} FAILED")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
