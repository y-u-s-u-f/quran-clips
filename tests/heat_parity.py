"""tests/heat_parity.py -- the heat bake's frames against ffmpeg's `perlin`.

    tools/render-venv/bin/python tests/heat_parity.py

render_bars.perlin_encode computes the heat maps' perlin field on every core:
tools/render_gpu's port on macOS, ffmpeg's own source once per frame
elsewhere. Each must give the frames of the one-core source it stands for,
`-f lavfi -i perlin=...`: same count, timing, SAR and bytes, no tolerance.
Both axes' seeds, over the first second at the size the maps are baked at and
over a whole MIN_HEAT_SPAN map at 96x54, whose late frames reach lattice cells
the first second does not. The ffmpeg path runs on every system.

On macOS a render_gpu that dies part way must fail the bake: what it wrote
decodes as a valid short map.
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
from render_common import FFMPEG, FPS, GPU, GPU_BIN  # noqa: E402

MD5 = ["-pix_fmt", "gray", "-f", "framemd5"]
SIZES = [(RB.CANVAS_W, RB.CANVAS_H, 1), (96, 54, RB.MIN_HEAT_SPAN)]


def read(path):
    with open(path) as f:
        return f.read()


def check(case):
    (w, h, span), (axis, seed), tmp = case
    path = os.path.join(tmp, "%s-%d-" % (axis, w))
    src = FX.heat_perlin_src(RB.FX_CFG["heat"], w, h, FPS, seed)
    subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", src,
                    "-t", str(span)] + MD5 + [path + "want"], check=True)
    ok = True
    for name, gpu in [("render_gpu", True)] * GPU + [("ffmpeg", False)]:
        same = (RB.perlin_encode(seed, w, h, span, MD5 + [path + name], gpu)
                and read(path + name) == read(path + "want"))
        print("%s  %s %s map %dx%d, %d frames"
              % ("OK  " if same else "FAIL", name, axis, w, h, span * FPS))
        ok = ok and same
    return ok


def dies_part_way(tmp):
    """One good second of a two-second map, then exit 1."""
    RB.GPU_BIN = os.path.join(tmp, "dying")
    with open(RB.GPU_BIN, "w") as f:
        f.write('#!/bin/sh\n"%s" --perlin "$2" 1\nexit 1\n' % GPU_BIN)
    os.chmod(RB.GPU_BIN, 0o755)
    out = os.path.join(tmp, "short")
    failed = not RB.perlin_encode(11, 96, 54, 2, MD5 + [out], True)
    print("%s  a render_gpu that dies part way fails the bake"
          % ("OK  " if failed else "FAIL"))
    return failed


def main():
    with tempfile.TemporaryDirectory(prefix="heat-parity-") as tmp:
        cases = [(size, axis, tmp) for size in SIZES
                 for axis in RB.heat_axes()]
        with ThreadPoolExecutor(len(cases)) as ex:
            ok = all(list(ex.map(check, cases)))
        if GPU:
            ok = dies_part_way(tmp) and ok
    sys.exit(0 if ok else "heat maps differ from ffmpeg's perlin")


if __name__ == "__main__":
    main()
