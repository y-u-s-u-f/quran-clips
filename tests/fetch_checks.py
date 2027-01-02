"""tests/fetch_checks.py -- a local file's intake, and the cut taken off it.

    python3 tests/fetch_checks.py

Windows refuses os.symlink without Developer Mode or admin rights, and a hard
link cannot cross drives: fetch.py must still take the file in. A 60fps file
goes in as it is, or as a copy in Matroska when the stages do not read its
container, and generate.trim_media's cut of it is 30fps.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "pipeline"))
import fetch  # noqa: E402
import generate as G  # noqa: E402
from generate import FFMPEG  # noqa: E402


def refuse(*_):
    raise OSError("refused")


class LocalIntake(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = self.clip("clip.mp4", 30)
        self.out = os.path.join(self.tmp.name, "source")
        os.mkdir(self.out)

    def tearDown(self):
        self.tmp.cleanup()

    def clip(self, name, fps):
        """Half a second of flat grey that brightens with every frame."""
        path = os.path.join(self.tmp.name, name)
        subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                        "color=s=64x48:r=%d,geq=16+400*T:128:128" % fps,
                        "-f", "lavfi", "-i", "sine", "-t", "0.5", "-c:v",
                        "libx264", "-c:a", "aac", path], check=True)
        return path

    def cut(self, src, **kw):
        """trim_media's cut of `src` -> (its info, its argv)."""
        cmds, run = [], G.run
        with patch.object(G, "TRIM_CACHE", self.tmp.name), patch.object(
                G, "run", lambda c: cmds.append(c) or run(c)):
            return G.get_video_info(G.trim_media(src, 0.1, None, **kw)), cmds[1]

    def take(self):
        fetch.fetch_local(self.src, self.out)
        dst = os.path.join(self.out, "source.mp4")
        with open(dst, "rb") as a, open(self.src, "rb") as b:
            self.assertEqual(a.read(), b.read())
        return dst

    def test_hard_link_without_symlinks(self):
        with patch("os.symlink", refuse):
            self.assertTrue(os.path.samefile(self.take(), self.src))

    def test_copy_without_links(self):
        with patch("os.symlink", refuse), patch("os.link", refuse):
            dst = self.take()
        self.assertFalse(os.path.samefile(dst, self.src))
        # trim_media's cache keys on the mtime
        self.assertEqual(os.stat(dst).st_mtime_ns,
                         os.stat(self.src).st_mtime_ns)

    def test_source_the_stages_read_first_is_kept(self):
        dst = self.take()
        self.src = os.path.join(self.tmp.name, "clip.mov")
        os.link(dst, self.src)
        fetch.fetch_local(self.src, self.out)
        self.assertEqual(os.listdir(self.out), ["source.mp4"])

    def test_high_frame_rate_capped_in_the_cut(self):
        at_30, self.src = self.src, self.clip("clip60.mp4", 60)
        dst = self.take()
        for thumb in (False, True):
            info, _ = self.cut(dst, thumb=thumb)
            self.assertEqual((info["fps"], info["duration"]), (30.0, 0.4))
            _, argv = self.cut(at_30, thumb=thumb)
            self.assertNotIn("fps=", " ".join(argv))

    def test_other_container_copied_above_fps(self):
        def greys(path):
            return subprocess.run(
                [FFMPEG, "-v", "error", "-i", path, "-f", "rawvideo",
                 "-fps_mode", "passthrough", "-pix_fmt", "gray", "-"],
                check=True, capture_output=True).stdout[::64 * 48]

        for ext in ("mts", "ts", "avi", "flv", "3gp"):
            with self.subTest(ext), tempfile.TemporaryDirectory() as out:
                src = self.clip("clip60." + ext, 60)
                fetch.fetch_local(src, out)
                self.assertEqual(os.listdir(out), ["source.mkv"])
                want = greys(src)
                self.assertEqual(sorted(set(want)), list(want))
                dst = os.path.join(out, "source.mkv")
                self.assertEqual(greys(dst), want)
                with patch.object(G, "TRIM_CACHE", out):
                    first = greys(G.trim_media(dst, 0.2, None))[0]
                # 0.2s is source frame 12: the cut opens within one of it
                self.assertTrue(want[11] - 1 <= first <= want[13] + 1)
                with self.assertRaisesRegex(SystemExit, "unsupported"):
                    fetch.fetch_local(self.clip("clip30." + ext, 30), out)

    def test_rotated_source_reads_as_shown(self):
        src = os.path.join(self.tmp.name, "rotated.mp4")
        subprocess.run([FFMPEG, "-v", "error", "-display_rotation", "90", "-i",
                        self.src, "-c", "copy", src], check=True)
        size = [(i["width"], i["height"])
                for i in (G.get_video_info(src), self.cut(src)[0])]
        self.assertEqual(size, [(48, 64)] * 2)


if __name__ == "__main__":
    unittest.main()
