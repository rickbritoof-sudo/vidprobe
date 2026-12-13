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

    with tempfile.TemporaryDirectory(prefix="vidprobe_test_") as tmp:
        tmpdir = Path(tmp)
        clip = tmpdir / "clip.mp4"
        out = tmpdir / "out"
        build_clip(clip)

        r = sh([sys.executable, str(CLI), "scan", str(clip), "-o", str(out)], cwd=tmpdir)
        if r.returncode != 0:
            print(r.stdout.decode("utf-8", "replace"))
            print(r.stderr.decode("utf-8", "replace"))
            raise SystemExit("scan failed")

        data = json.loads((out / "cenas.json").read_text(encoding="utf-8"))
        meta, seg = data["meta"], data["segment"]
        frames_detected = {c["frame"] for c in seg["cuts"]}
        cut_frames = [c["frame"] for c in seg["cuts"]]

        print("\nvidprobe regression")
        check("fps is 30", abs(meta["fps"] - 30.0) < 1e-6, str(meta["fps"]))
        check("frame count", abs(meta["frames"] - EXPECTED_FRAMES) <= 2,
              f'{meta["frames"]} vs {EXPECTED_FRAMES}')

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

        # --- the report must not promise what the tool cannot do
        report = (out / "relatorio.md").read_text(encoding="utf-8")
        check("report disclaims text reading",
              "does not read text" in report or "structure only" in report)

    print()
    if failures:
        print(f"{len(failures)} FAILED")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
