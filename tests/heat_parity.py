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
a valid short map. A stale or missing one must end the run before any media is
cut or map baked.

Every other machine bakes from its own ffmpeg's perlin. render_bars reloaded
as on Linux or Windows and as on an Intel Mac must take that path, make the
same frames and never start render_gpu.
"""
import importlib
import os
import platform
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import graph_parity as GP  # noqa: E402,F401  (puts pipeline/ on the path)
import fx as FX  # noqa: E402
import generate as G  # noqa: E402
import render_bars as RB  # noqa: E402
import render_common as RC  # noqa: E402
from render_common import FFMPEG, FPS, GPU, GPU_BIN  # noqa: E402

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
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", src,
                    "-t", str(span)] + MD5 + [want], check=True)
    ok = RB.perlin_encode(src, span, MD5 + [got]) and read(got) == read(want)
    return report(ok, "%s map %dx%d, %d frames" % (axis, w, h, span * FPS))


def report(ok, what):
    print("%s  %s" % ("OK  " if ok else "FAIL", what))
    return ok


def fake(tmp, body):
    """-> a stand-in render_gpu, older than its source."""
    path = os.path.join(tmp, "render_gpu")
    with open(path, "w") as f:
        f.write("#!/bin/sh\n" + body)
    os.chmod(path, 0o755)
    os.utime(path, (1, 1))
    return path


def dies_part_way(tmp):
    """One good second of a two-second map, then exit 1."""
    RB.GPU_BIN = fake(tmp, '"%s" --perlin "$2" 1\nexit 1\n' % GPU_BIN)
    src = FX.heat_perlin_src(RB.FX_CFG["heat"], 96, 54, FPS, 11)
    return report(
        not RB.perlin_encode(src, 2, MD5 + [os.path.join(tmp, "short")]),
        "a render_gpu that dies part way fails the bake")


def refused(tmp):
    config = os.path.join(tmp, "reel.yaml")
    with open(config, "w") as f:
        f.write("style: bars\ninput: unread.mp4\n")
    ok = True
    for path, why in ((fake(tmp, ""), "older"),
                      (os.path.join(tmp, "none"), "missing")):
        with mock.patch.object(RC, "GPU_BIN", path), \
             mock.patch.object(G, "get_video_info", side_effect=SystemExit(
                 "the source was read")):
            try:
                error = G.run_config(config)
            except SystemExit as e:
                error = str(e)
        ok = report("render_gpu" in str(error) and why in str(error),
                    "refused before the source is read: %s" % error) and ok
    return ok


def other_machines(tmp):
    started = os.path.join(tmp, "started")
    ok = True
    for name, gpu, machine in (("Linux or Windows", False, "arm64"),
                               ("an Intel Mac", True, "x86_64")):
        with mock.patch.multiple(RC, GPU=gpu, GPU_BIN=fake(
                tmp, 'touch "%s"\nexit 1\n' % started)), \
             mock.patch.object(platform, "machine", return_value=machine):
            importlib.reload(RB)
        same = check(((96, 54, 2), RB.heat_axes()[0], tmp))
        ok = report(same and not os.path.exists(started),
                    "%s bakes that map without render_gpu" % name) and ok
    return ok


def main():
    with tempfile.TemporaryDirectory(prefix="heat-parity-") as tmp:
        cases = [(size, axis, tmp) for size in SIZES
                 for axis in RB.heat_axes()]
        with ThreadPoolExecutor(len(cases)) as ex:
            ok = all(list(ex.map(check, cases)))
        if RB.PERLIN_PORT:
            ok = dies_part_way(tmp) and ok
        if GPU:
            ok = refused(tmp) and ok
        ok = other_machines(tmp) and ok
    sys.exit(0 if ok else "the heat bake's frames are not ffmpeg's perlin")


if __name__ == "__main__":
    main()
