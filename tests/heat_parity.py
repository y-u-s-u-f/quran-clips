"""tests/heat_parity.py -- the heat bake's frames against ffmpeg's `perlin`.

    tools/render-venv/bin/python tests/heat_parity.py

On an Apple silicon Mac render_bars.perlin_encode takes the heat maps' perlin
field from tools/render_gpu's port, which runs on every core. Its frames must
be those of `-f lavfi -i perlin=...` on the local ffmpeg, live: same count,
timing, SAR and bytes, no tolerance. Both axes' seeds, over the first second
at the size the maps are baked at and over a whole MIN_HEAT_SPAN map at 96x54,
whose late frames reach lattice cells the first second does not.

The port fuses the multiply-adds ffmpeg 9.1's arm64 build fuses. An ffmpeg
built without them should still pass: the port with every fuse split changes no
byte of the first 240 1920x1080 frames of either map (1.0e9 samples).

A render_gpu that dies part way must fail the bake: what it wrote decodes as
a valid short map. Every other machine bakes from its own ffmpeg's perlin, so
there this only runs that command.
"""
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import graph_parity as GP  # noqa: E402,F401  (puts pipeline/ on the path)
import fx as FX  # noqa: E402
import render_bars as RB  # noqa: E402
from render_common import FFMPEG, FPS, GPU_BIN  # noqa: E402

MD5 = ["-pix_fmt", "gray", "-f", "framemd5"]
SIZES = [(RB.CANVAS_W, RB.CANVAS_H, 1), (96, 54, RB.MIN_HEAT_SPAN)]


def read(path):
    with open(path) as f:
        return f.read()


def check(case):
    (w, h, span), (axis, seed), tmp = case
    src = FX.heat_perlin_src(RB.FX_CFG["heat"], w, h, FPS, seed)
    got, want = (os.path.join(tmp, "%s-%d-%s" % (axis, w, n))
                 for n in ("got", "want"))
    subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", src,
                    "-t", str(span)] + MD5 + [want], check=True)
    ok = RB.perlin_encode(src, span, MD5 + [got]) and read(got) == read(want)
    print("%s  %s map %dx%d, %d frames"
          % ("OK  " if ok else "FAIL", axis, w, h, span * FPS))
    return ok


def dies_part_way(tmp):
    """One good second of a two-second map, then exit 1."""
    RB.GPU_BIN = os.path.join(tmp, "dying")
    with open(RB.GPU_BIN, "w") as f:
        f.write('#!/bin/sh\n"%s" --perlin "$2" 1\nexit 1\n' % GPU_BIN)
    os.chmod(RB.GPU_BIN, 0o755)
    src = FX.heat_perlin_src(RB.FX_CFG["heat"], 96, 54, FPS, 11)
    failed = not RB.perlin_encode(src, 2, MD5 + [os.path.join(tmp, "short")])
    print("%s  a render_gpu that dies part way fails the bake"
          % ("OK  " if failed else "FAIL"))
    return failed


def main():
    with tempfile.TemporaryDirectory(prefix="heat-parity-") as tmp:
        cases = [(size, axis, tmp) for size in SIZES
                 for axis in RB.heat_axes()]
        with ThreadPoolExecutor(len(cases)) as ex:
            ok = all(list(ex.map(check, cases)))
        if RB.PERLIN_PORT:
            ok = dies_part_way(tmp) and ok
    sys.exit(0 if ok else "the heat bake's frames are not ffmpeg's perlin")


if __name__ == "__main__":
    main()
