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
        check("fps is 30", abs(meta["fps"] - 30.0) < 1e-6, str(meta["fps"]))
        check("frame count", abs(meta["frames"] - EXPECTED_FRAMES) <= 2,
              f'{meta["frames"]} vs {EXPECTED_FRAMES}')
        check("fps kept as a fraction", meta["fps_fraction"] == "30/1",
              str(meta.get("fps_fraction")))
        check("duration from frames, not audio",
              abs(meta["duration_from_frames"] * FPS - EXPECTED_FRAMES) <= 1,
              str(meta.get("duration_from_frames")))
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

    print()
    if failures:
        print(f"{len(failures)} FAILED")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
