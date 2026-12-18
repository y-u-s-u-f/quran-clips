"""tests/youtube_checks.py -- publish.py's YouTube path, offline.

    python3 tests/youtube_checks.py

The title and description stay inside the API's limits, the upload is one
session POST then one PUT of the file's bytes, a token for the wrong channel
uploads nothing, and --youtube-login keeps only the callback carrying its own
state, waits on no idle connection, and writes the refresh token owner-only,
only for the right channel with both scopes granted.
"""
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "pipeline"))
import publish  # noqa: E402
import quran  # noqa: E402

RECITER = quran.ayah(1, 1)["ar"].split()[0]     # any Arabic, typed by no one


class Response:
    def __init__(self, body=b"", headers=None):
        self.body, self.headers = body, headers or {}

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class Meta(unittest.TestCase):
    def test_title_and_description(self):
        title, desc, tags = publish.youtube_meta(56, 83, 87, RECITER)
        self.assertTrue(title.endswith(" - " + RECITER))
        self.assertIn(quran.surah_name_ar(56, plain=True), title)
        self.assertEqual(desc, publish.caption(56, 83, 87, RECITER))
        self.assertEqual(tags[-1], "Quran")

    def test_long_span_drops_the_ayat(self):
        # The first span of al-Baqarah whose full caption is over 5000 chars.
        b = next(b for b in range(2, 287) if len(publish.caption(
            2, 1, b, RECITER)) > publish.YT_DESC_MAX)
        _, desc, _ = publish.youtube_meta(2, 1, b, RECITER)
        self.assertEqual(desc, publish.caption(2, 1, b, RECITER,
                                               with_ayat=False))
        self.assertLessEqual(len(desc), publish.YT_DESC_MAX)

    def test_refusals(self):
        for title in ("x" * (publish.YT_TITLE_MAX + 1), "a <b>"):
            with self.assertRaises(SystemExit):
                publish.youtube_meta(56, 83, 87, RECITER, title)


class Upload(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.reel = os.path.join(self.tmp.name, "reel.mp4")
        with open(self.reel, "wb") as f:
            f.write(b"\0" * 1234)
        self.sent = []

    def tearDown(self):
        self.tmp.cleanup()

    def fake(self, req, timeout=None):
        self.sent.append(req)
        url = req.full_url
        if url.startswith(publish.YT_API + "/channels"):
            return Response(json.dumps({"items": [{
                "id": "UCmine", "snippet": {"title": "Mine"}}]}).encode())
        if url.startswith(publish.YT_UPLOAD):
            return Response(headers={"Location": "https://upload/session"})
        if url == "https://upload/session":
            return Response(json.dumps({"id": "vid", "status": {
                "privacyStatus": json.loads(self.sent[-2].data)["status"]
                ["privacyStatus"]}}).encode())
        raise AssertionError(url)

    def run_upload(self, channel, publish_=True):
        with patch.dict(os.environ, {"YT_CHANNEL_ID": channel}), \
                patch.object(publish, "youtube_access", return_value="tok"), \
                patch.object(urllib.request, "urlopen", self.fake):
            return publish.publish_youtube(self.reel, "t", "d", ["a"],
                                           publish=publish_)

    def test_session_then_bytes(self):
        self.assertEqual(self.run_upload("UCmine"), "vid")
        _, session, put = self.sent
        self.assertIn("uploadType=resumable", session.full_url)
        self.assertEqual(session.get_header("X-upload-content-length"), "1234")
        body = json.loads(session.data)
        self.assertEqual(body["status"], {"privacyStatus": "public",
                                          "selfDeclaredMadeForKids": False})
        self.assertEqual(put.get_method(), "PUT")
        self.assertEqual(put.data, b"\0" * 1234)

    def test_draft_is_private(self):
        self.run_upload("UCmine", publish_=False)
        self.assertEqual(json.loads(self.sent[1].data)["status"]
                         ["privacyStatus"], "private")

    def test_wrong_channel_uploads_nothing(self):
        with self.assertRaises(SystemExit):
            self.run_upload("UCother")
        self.assertEqual(len(self.sent), 1)


def callback(redirect, state, code="good"):
    urllib.request.urlopen(redirect + "?" + urllib.parse.urlencode(
        {"state": state, "code": code}), timeout=5)


class Login(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.client = os.path.join(tmp.name, "client.json")
        with open(self.client, "w") as f:
            json.dump({"installed": {"client_id": "cid",
                                     "client_secret": "sec"}}, f)
        self.token_file = os.path.join(tmp.name, "sub", "token.json")
        self.exchanged = []

    def login(self, hit, channel="UCmine", scope=" ".join(publish.YT_SCOPES)):
        """youtube_login against a browser that runs hit(redirect, state)."""
        def browser(url):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            threading.Thread(target=hit, args=(q["redirect_uri"][0],
                                               q["state"][0])).start()
            return True

        def token(fields):
            self.exchanged.append(fields)
            return {"access_token": "a", "refresh_token": "r", "scope": scope}

        with patch.dict(os.environ, {"YT_CLIENT_SECRET": self.client,
                                     "YT_TOKEN_FILE": self.token_file,
                                     "YT_CHANNEL_ID": "UCmine"}), \
                patch.object(publish.webbrowser, "open", browser), \
                patch.object(publish, "token_request", token), \
                patch.object(publish, "youtube_channel",
                             return_value=(channel, "Mine")):
            publish.youtube_login()

    def test_state_checked_and_token_private(self):
        def hit(redirect, state):
            for path in ("favicon.ico", "?state=wrong&code=bad"):
                try:
                    urllib.request.urlopen(redirect + path, timeout=5)
                except urllib.error.HTTPError as e:
                    e.close()
            callback(redirect, state)

        self.login(hit)
        self.assertEqual([f["code"] for f in self.exchanged], ["good"])
        self.assertIn("code_verifier", self.exchanged[0])
        with open(self.token_file) as f:
            saved = json.load(f)
        self.assertEqual((saved["type"], saved["refresh_token"]),
                         ("authorized_user", "r"))
        self.assertEqual(os.listdir(os.path.dirname(self.token_file)),
                         ["token.json"])
        if os.name != "nt":     # Windows keeps no POSIX mode bits
            self.assertEqual(stat.S_IMODE(os.stat(self.token_file).st_mode),
                             0o600)

    def test_refused_login_keeps_the_old_token(self):
        os.makedirs(os.path.dirname(self.token_file))
        for case in ({"channel": "UCother"},
                     # Google's consent screen lets youtube.upload be unticked.
                     {"scope": publish.YT_SCOPES[1]}):
            with self.subTest(**case):
                with open(self.token_file, "w") as f:
                    f.write("old")
                with self.assertRaises(SystemExit):
                    self.login(callback, **case)
                with open(self.token_file) as f:
                    self.assertEqual(f.read(), "old")

    def test_idle_connection_does_not_block_the_callback(self):
        # A browser may open a connection it never sends on.
        def hit(redirect, state):
            with socket.create_connection(
                    ("127.0.0.1", urllib.parse.urlparse(redirect).port)):
                callback(redirect, state)

        with patch.object(publish, "YT_LOGIN_TIMEOUT_S", 2):
            self.login(hit)
        self.assertTrue(os.path.exists(self.token_file))


if __name__ == "__main__":
    unittest.main()
