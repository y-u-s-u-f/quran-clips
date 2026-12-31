"""tests/publish_checks.py -- a publish call whose answer is lost, offline.

    python3 tests/publish_checks.py

A local stub stands in for Graph and YouTube and breaks each platform's last
call. A reel that went out is reported as out, one that did not still fails,
and one whose state stays unknown says to look before running again. The
publish call is sent once in every case.
"""
import contextlib
import http.client
import http.server
import io
import json
import os
import sys
import tempfile
import threading
import types
import unittest
import urllib.parse
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "pipeline"))
import publish  # noqa: E402
import quran  # noqa: E402

RECITER = quran.ayah(1, 1)["ar"].split()[0]     # any Arabic, typed by no one
SIZE = 1234
FLAGS = {"Instagram": "--ig-only", "Facebook": "--fb-only",
         "YouTube": "--yt-only"}


class Clock:
    """publish.py's `time`: a sleep takes no real time."""
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.now += s


class Stub(http.server.BaseHTTPRequestHandler):
    """The server's `s` holds one run: `fault` is what the publish call meets,
    `late` how many status checks pass before a post shows."""

    def log_message(self, *_):
        pass

    def reply(self, obj, code=200, **headers):
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(json.dumps(obj).encode())

    def publish(self, answer):
        s = self.server.s
        s.sent += 1
        if s.fault == "refused":
            return self.reply({"error": "refused by the platform"}, 400)
        s.posts += s.fault != "unsent"
        if s.fault == "503":
            return self.reply({"error": "busy"}, 503)
        if s.fault is None:
            self.reply(answer)
        # Any other fault: the connection closes with no answer.

    def status(self, out, no, limbo):
        """Each argument is (body, code, headers) for one state of the post."""
        s = self.server.s
        s.asked += s.sent
        if s.sent and s.fault == "mute":
            return self.reply({"error": "busy"}, 503)
        body, code, headers = (
            limbo if s.sent and s.fault == "limbo"
            else out if s.posts and s.asked > s.late else no)
        self.reply(body, code, **headers)

    def route(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        url = urllib.parse.urlparse(self.path)
        base = "http://127.0.0.1:%d" % self.server.server_port
        call = "%s %s" % (self.command, url.path)
        if call == "POST /bytes":
            self.reply({})
        elif call == "POST /ig/media":
            self.reply({"id": "box", "uri": base + "/bytes"})
        elif call == "GET /box":
            self.status(*(({"status_code": c}, 200, {}) for c in
                          ("PUBLISHED", "FINISHED", "IN_PROGRESS")))
        elif call == "POST /ig/media_publish":
            self.publish({"id": "media"})
        elif call == "GET /media":
            self.reply({"permalink": "https://ig/reel"})
        elif call == "POST /page/video_reels":
            if b"upload_phase=start" in body:
                self.reply({"video_id": "vid", "upload_url": base + "/bytes"})
            else:
                self.server.s.state = urllib.parse.parse_qs(
                    body.decode())["video_state"][0].lower()
                self.publish({"success": True})
        elif call == "GET /vid" and "permalink_url" in url.query:
            self.reply({"permalink_url": "/reel/vid"})
        elif call == "GET /vid":
            # An accepted finish may wait for the encode, queued then running.
            waiting = ("upload_complete" if self.server.s.asked < 20
                       else "processing")
            self.status(*(({"status": {"video_status": v,
                                       "publishing_phase": p}}, 200, {})
                          for v, p in (
                ("ready", {"status": "complete",
                           "publish_status": self.server.s.state}),
                ("ready", {"status": "not_started"}),
                (waiting, {"status": "not_started"}))))
        elif call == "GET /channels":
            self.reply({"items": [{"id": "UC", "snippet": {"title": "Me"}}]})
        elif call == "POST /videos":
            self.server.s.state = json.loads(body)["status"]
            self.reply({}, Location=base + "/session")
        elif call == "PUT /session":
            video = {"id": "vid", "status": self.server.s.state}
            if self.headers.get("Content-Range") == "bytes */%d" % SIZE:
                self.status((video, 201, {}),
                            ({}, 308, {"Range": "bytes=0-999"}),
                            ({}, 308, {"Range": "bytes=0-%d" % (SIZE - 1)}))
            else:
                self.publish(video)
        else:
            self.reply({"error": "stub has no " + call}, 404)

    do_GET = do_POST = do_PUT = route


class LostAnswer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.reel = os.path.join(tmp.name, "reel.mp4")
        with open(self.reel, "wb") as f:
            f.write(b"\0" * SIZE)
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def run_main(self, name, fault, late=0, *flags):
        """publish.main for one platform -> (what it raised or None, stdout,
        whether the file was tagged as published)."""
        self.srv.s = types.SimpleNamespace(fault=fault, late=late, sent=0,
                                           asked=0, posts=0, state=None)
        base = "http://127.0.0.1:%d" % self.srv.server_port
        out, err = io.StringIO(), None
        with patch.dict(os.environ, {
                "IG_BUSINESS_ACCOUNT_ID": "ig", "FB_PAGE_ID": "page",
                "FB_PAGE_TOKEN": "tok", "YT_CHANNEL_ID": "UC"}), \
                patch.multiple(publish, GRAPH=base, RUPLOAD=base, YT_API=base,
                               YT_UPLOAD=base + "/videos", time=Clock(),
                               youtube_access=lambda: "tok",
                               reel_facts=lambda *_: (56, 83, 87, RECITER,
                                                      20000)), \
                patch.object(publish, "mark_published") as tag, \
                contextlib.redirect_stdout(out):
            try:
                publish.main([self.reel, "--yes", "--cover-ms", "0",
                              FLAGS[name], *flags])
            except (Exception, SystemExit) as e:    # noqa: BLE001
                err = e
        self.assertEqual(self.srv.s.sent, 1, "publish calls sent")
        return err, out.getvalue(), tag.called

    def each(self, faults, check, late=0, flags=(), names=FLAGS):
        for name in names:
            for fault in faults:
                with self.subTest(platform=name, fault=fault):
                    check(name, *self.run_main(name, fault, late, *flags))

    def went_out(self, _, err, out, tagged):
        self.assertIsNone(err)
        self.assertTrue(tagged)
        self.assertEqual(self.srv.s.posts, 1)

    def test_answered_call_asks_nothing(self):
        def check(*run):
            self.went_out(*run)
            self.assertEqual(self.srv.s.asked, 0)
        self.each([None], check)

    def test_post_that_went_out_is_a_success(self):
        self.each(["lost", "503"], self.went_out)

    def test_post_that_shows_late_is_a_success(self):
        self.each(["lost"], self.went_out, late=6)

    def test_lost_draft_answer_is_a_success(self):
        def check(_, err, out, tagged):
            self.assertIsNone(err)
            self.assertFalse(tagged)
        # Instagram's draft is an unpublished container: no publish call.
        self.each(["lost"], check, flags=["--draft"],
                  names=["Facebook", "YouTube"])

    def test_post_that_did_not_go_out_fails(self):
        def check(_, err, out, tagged):
            self.assertIsInstance(err, http.client.RemoteDisconnected)
            self.assertFalse(tagged)
        self.each(["unsent"], check)

    def test_unknown_state_says_to_look_first(self):
        def check(name, err, out, tagged):
            self.assertIn("check %s before you run this again" % name,
                          str(err))
            self.assertNotIn("went out to nothing", out)
            self.assertFalse(tagged)
        self.each(["mute", "limbo"], check)

    def test_refusal_fails_at_once(self):
        def check(_, err, out, tagged):
            self.assertIsInstance(err, SystemExit)
            self.assertIn("refused by the platform", str(err))
            self.assertEqual(self.srv.s.asked, 0)
            self.assertFalse(tagged)
        self.each(["refused"], check)


if __name__ == "__main__":
    unittest.main()
