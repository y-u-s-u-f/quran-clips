"""tests/fetch_checks.py -- a local file's intake where symlinks are refused.

    python3 tests/fetch_checks.py

Windows refuses os.symlink without Developer Mode or admin rights, and a hard
link cannot cross drives: fetch.py must still take the file in.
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
from generate import FFMPEG  # noqa: E402


def refuse(*_):
    raise OSError("refused")


class LocalIntake(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = os.path.join(self.tmp.name, "clip.mp4")
        subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=s=64x64:r=30", "-f", "lavfi", "-i", "sine",
                        "-t", "0.5", "-c:v", "libx264", "-c:a", "aac",
                        self.src], check=True)
        self.out = os.path.join(self.tmp.name, "source")
        os.mkdir(self.out)

    def tearDown(self):
        self.tmp.cleanup()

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


if __name__ == "__main__":
    unittest.main()
