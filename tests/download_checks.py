"""tests/download_checks.py -- a fetch lands the whole source or no source.

    python3 tests/download_checks.py

fetch.py downloads from a stub server on 127.0.0.1 that cuts connections, goes
away for a while or loses a segment, with yt-dlp and ffmpeg themselves on the
other end. Whatever source.mp4 is left must hold the packets of a clean fetch.
"""
import contextlib
import http.server
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "pipeline"))
import fetch  # noqa: E402
from generate import FFMPEG  # noqa: E402

VID = "stubstubst1"
FILES = {"h": "h.m3u8", "hv": "hv.m3u8", "ha": "ha.m3u8", "v": "v.mp4",
         "a": "a.m4a", "5s-ha": "5s.m3u8", "9s-ha": "9s.m3u8"}
YTDLP = fetch._run_ytdlp


class Stub(http.server.BaseHTTPRequestHandler):
    """The files of `www`, with byte ranges. `faults` maps a file name to what
    its next request meets: "cut" half way, "gone" (404, every time), or a
    number of seconds the whole server is away for after a cut."""
    protocol_version = "HTTP/1.1"
    www, faults, asked, back = "", {}, [], 0

    def do_GET(self):
        name = self.path.partition("?")[0].strip("/")
        fault = Stub.faults.get(name)
        self.close_connection = time.time() < Stub.back
        if self.close_connection:
            return
        Stub.asked.append(name)
        if fault == "gone":
            self.send_error(404)
            return
        with open(os.path.join(Stub.www, name), "rb") as fh:
            data = fh.read()
        size = len(data)
        want = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        if want and int(want[1]) >= size:
            self.send_error(416)
            return
        self.send_response(206 if want else 200)
        if want:
            a, b = int(want[1]), min(int(want[2] or size), size - 1)
            data = data[a:b + 1]
            self.send_header("Content-Range", "bytes %d-%d/%d" % (a, b, size))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if fault:
            del Stub.faults[name]
            data, self.close_connection = data[:len(data) // 2], True
            Stub.back = time.time() + (0 if fault == "cut" else fault)
        self.wfile.write(data)

    def log_message(self, *_):
        pass


class Download(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.www = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.www.cleanup)
        Stub.www = cls.www.name
        clip = ["-f", "lavfi", "-i", "testsrc2=s=64x64:r=30,noise=alls=40",
                "-f", "lavfi", "-i", "sine", "-t", "10", "-c:v", "libx264",
                "-crf", "10", "-g", "30", "-pix_fmt", "yuv420p", "-c:a", "aac"]
        for out in (["-f", "hls", "-hls_time", "1", "-hls_playlist_type",
                     "vod", "-hls_segment_filename", "s%02d.ts", "h.m3u8"],
                    ["-an", "-movflags", "+faststart", "v.mp4"],
                    ["-vn", "-movflags", "+faststart", "a.m4a"]):
            subprocess.run([FFMPEG, "-v", "error"] + clip + out, check=True,
                           cwd=Stub.www)
        for name, track in (("hv", "v"), ("ha", "a")):
            subprocess.run([FFMPEG, "-v", "error", "-i", "h.m3u8", "-map",
                            "0:" + track, "-c", "copy", "-hls_time", "1",
                            "-hls_playlist_type", "vod",
                            "-hls_segment_filename", name + "%02d.ts",
                            name + ".m3u8"], check=True, cwd=Stub.www)
        with open(os.path.join(Stub.www, "ha.m3u8")) as fh:
            whole = fh.read().split("#EXTINF")
        for n in (5, 9):
            with open(os.path.join(Stub.www, "%ds.m3u8" % n), "w") as fh:
                fh.write("#EXTINF".join(whole[:n + 1]) + "#EXT-X-ENDLIST\n")
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        srv.handle_error = lambda *_: None      # ffmpeg hangs up when it seeks
        cls.addClassCleanup(srv.server_close)
        cls.addClassCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        cls.url = "http://127.0.0.1:%d/" % srv.server_port

    def setUp(self):
        Stub.faults, Stub.asked, Stub.back = {}, [], 0
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def fetch(self, *args, formats="h", again=False, **meta):
        """fetch.py's own run -> source.mp4's packets, None when it fails.
        `formats`: "h" one HLS stream, "hv ha" a pair, "v a" plain files.
        `again` keeps what the last run left."""
        out = os.path.join(self.tmp.name, "got")
        if not again:
            shutil.rmtree(out, ignore_errors=True)
        video = dict(ext="mp4", vcodec="avc1", height=64, width=64, fps=30)
        kinds = {"h": dict(video, acodec="mp4a"),
                 "v": dict(video, acodec="none"),
                 "a": dict(ext="m4a", vcodec="none", acodec="mp4a")}
        meta = dict(id=VID, title="stub", extractor="stub",
                    extractor_key="Stub", webpage_url=self.url + "watch",
                    formats=[
            dict(kinds[f[-1]], format_id=f, url=self.url + FILES[f],
                 protocol="m3u8_native" if FILES[f][-1] == "8" else "http")
            for f in formats.split()], **{"duration": 10, **meta})
        info = os.path.join(self.tmp.name, "stub.json")
        with open(info, "w", encoding="utf-8") as fh:
            json.dump(meta, fh)

        def ytdlp(argv, *a, **k):
            if argv[-1].endswith("watch?v=" + VID):
                argv = argv[:-1] + ["--load-info-json", info]
            return YTDLP(["-q", "--no-warnings"] + argv, *a, **k)

        quiet = io.StringIO()
        with patch.object(fetch, "SOURCES", self.tmp.name), \
                patch.object(fetch, "_run_ytdlp", ytdlp), \
                contextlib.redirect_stdout(quiet), \
                contextlib.redirect_stderr(quiet):
            try:
                fetch.main([VID, "--client", "web_embedded", "--name", "got",
                            *args])
            except SystemExit as e:
                self.said = "%s" % e
                self.assertNotIn("source.mp4", os.listdir(out))
                return None
        self.said = quiet.getvalue()
        return subprocess.run(
            [FFMPEG, "-v", "error", "-i", os.path.join(out, "source.mp4"),
             "-c", "copy", "-f", "framemd5", "-"],
            check=True, capture_output=True, text=True).stdout

    def assertRefused(self, why, *args, **kw):
        self.assertIsNone(self.fetch(*args, **kw))
        self.assertIn(why, self.said)

    def assertWhole(self, got, *args, **kw):
        Stub.faults, Stub.back = {}, 0
        clean = self.fetch(*args, **kw)
        self.assertGreater(len(clean.splitlines()), 100)
        self.assertEqual(got, clean)

    def test_outage_is_waited_out(self):
        for formats, name in (("h", "s05.ts"), ("v a", "v.mp4")):
            Stub.faults = {name: 1.5}
            self.assertWhole(self.fetch(formats=formats), formats=formats)

    def test_lost_segment_lands_nothing(self):
        out = os.path.join(self.tmp.name, "got")
        os.makedirs(os.path.join(out, "partial"))   # the user's own
        os.makedirs(os.path.join(out, ".fetch-killed"))
        Stub.faults = {"s05.ts": "gone"}
        self.assertRefused("download failed", again=True)
        self.assertNotIn("s06.ts", Stub.asked)
        Stub.faults = {}
        got = self.fetch(again=True)
        self.assertEqual(sorted(os.listdir(out)),
                         ["captions.none", "partial", "source.mp4"])
        self.assertWhole(got)

    def test_section_with_a_hole_lands_nothing(self):
        window = ("--timestamps", "0:02.5-0:07.5")
        for name, fault, lost in (("s02.ts", "gone", "0.0s to 0.5s"),
                                  ("s05.ts", "cut", "2.8s to 3.5s"),
                                  ("s07.ts", "gone", "4.6s to 5.0s")):
            Stub.faults = {name: fault}
            self.assertRefused("no audio from " + lost, *window)
        Stub.faults = {}
        self.assertIsNotNone(self.fetch(*window))

    def test_section_of_plain_files_waits_too(self):
        window = ("--timestamps", "0:03.5-0:07")
        Stub.faults = {"v.mp4": 1.5}
        self.assertWhole(self.fetch(*window, formats="v a"), *window,
                         formats="v a")

    def test_short_track_is_noted_or_refused(self):
        window = ("--timestamps", "0:02-0:07")
        self.assertRefused("no audio from", *window, formats="hv 5s-ha")
        self.assertIsNotNone(self.fetch(*window, formats="hv ha"))
        self.assertIsNotNone(self.fetch(formats="hv 5s-ha"))
        self.assertIn("note    : no audio from 5.", self.said)

    def test_small_difference_is_accepted(self):
        self.assertIsNotNone(self.fetch(formats="hv 9s-ha", duration=60))
        self.assertNotIn("note", self.said)
        self.assertIsNotNone(
            self.fetch("--timestamps", "0:04-0:12", duration=11.5))

    def test_live_stream_is_refused(self):
        self.assertRefused("still live", is_live=True)
        self.assertEqual(Stub.asked, [])


if __name__ == "__main__":
    unittest.main()
