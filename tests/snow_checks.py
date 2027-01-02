"""fx.render_snow against its serial definition, without an encode.

    tools/render-venv/bin/python tests/snow_checks.py

The loop is drawn on threads. What reaches ffmpeg must be frame 0, 1, 2 ... of
SnowField, each tinted, byte for byte, and a failed frame or a dead ffmpeg
must fail the bake: a short loop is a valid mp4.
"""
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "pipeline"))
import fx as FX
import render_bars as RB
from PIL import Image

W, H = 480, 270
CFG = RB.FX_CFG["snow"]


class Ffmpeg:
    """Popen's stand-in: keeps the frames, or dies after `dies` of them."""

    def __init__(self, dies=None):
        self.frames, self.dies, self.stdin = [], dies, self

    def write(self, frame):
        if len(self.frames) == self.dies:
            raise BrokenPipeError
        self.frames.append(frame)

    def close(self):
        pass

    def wait(self):
        return 0


def bake(tint, ffmpeg):
    with mock.patch.object(FX.subprocess, "Popen", lambda *a, **k: ffmpeg):
        FX.render_snow("snow.mp4", W, H, RB.FPS, CFG, tint)
    return ffmpeg.frames


class SnowChecks(unittest.TestCase):
    def test_frames_are_the_serial_loop(self):
        fld = FX.SnowField(W, H, RB.FPS, CFG)
        loop = [fld.frame(f) for f in range(fld.nframes)]
        self.assertEqual(len({v.tobytes() for v in loop}), len(loop))
        k = CFG["tint_mix"]
        for tint in ((0xAD, 0x7F, 0x48), (0x2B, 0x4A, 0x9E), (255, 255, 255)):
            luts = [[min(255, int(i * (1 - k + k * (c / 255) / (max(tint) / 255)) + 0.5))
                     for i in range(256)] for c in tint]
            want = [Image.merge("RGB", [v.point(lut) for lut in luts]).tobytes()
                    for v in loop]
            self.assertTrue(bake(tint, Ffmpeg()) == want, tint)

    def test_a_failed_frame_fails_the_bake(self):
        draw = FX.SnowField.frame

        def frame(fld, f):
            if f == 100:
                raise MemoryError("frame 100")
            return draw(fld, f)
        ffmpeg = Ffmpeg()
        with mock.patch.object(FX.SnowField, "frame", frame):
            with self.assertRaisesRegex(MemoryError, "frame 100"):
                bake((255, 255, 255), ffmpeg)
        self.assertEqual(len(ffmpeg.frames), 100)

    def test_a_dead_ffmpeg_fails_the_bake(self):
        with self.assertRaises(BrokenPipeError):
            bake((255, 255, 255), Ffmpeg(dies=100))


if __name__ == "__main__":
    unittest.main()
