"""pipeline/publish.py -- post a finished reel to Instagram, Facebook and YouTube.

    python3 pipeline/publish.py reels/BANDAR-BALEELA-ANAM-102-103.mp4
    python3 pipeline/publish.py reels/BANDAR-BALEELA-ANAM-102-103.mp4 --youtube
    python3 pipeline/publish.py --youtube-login        # once per machine

One command, both platforms, one caption. The caption is BUILT, never typed:
the reel's mp4 tags say which ayat it is and who recited them, and the text
comes out of `quran.py` -- al-Tafsir al-Muyassar for the meaning, the Uthmani
mushaf for the ayat themselves, the surah name for the hashtag. Nothing here
paraphrases scripture, and the same reel always yields the same caption.

The mp4 is the record. `generate.py` writes `artist` (the reciter, in Arabic,
as the hashtag spells him) and `comment` ("Quran 56:83-87 ...") into every
render, so a reel is publishable from the file alone -- no config lookup, no
naming convention to honour, and reels made years apart post identically.
`--surah/--ayat/--reciter` override the tags for a file that has none.

Both uploads are RESUMABLE-protocol uploads of local bytes: no public URL is
needed anywhere, which is the whole reason this is a script and not a manual
upload. Instagram: create a REELS container (upload_type=resumable), POST the
file to rupload.facebook.com, poll the container until FINISHED, publish it.
Facebook: /video_reels start -> the same rupload POST -> finish. The two APIs
are the same shape with different nouns.

The two posts are independent and cannot be otherwise. The Instagram app's
"also share to Facebook" tick -- the one that links them so a single insights
page covers both -- has no Graph API equivalent: `share_to_feed` only chooses
between Instagram's own Feed and Reels tabs, and `/video_reels` crossposts
between Facebook Pages only. Uploading twice is also what keeps the Facebook
copy a real Reel rather than the still image the native cross-share sometimes
produces.

YouTube is opt-in (`--youtube`, `--yt-only`) and uses the Data API's resumable
upload the same way: a session POST, then one PUT of the bytes. Its sign-in is
a Desktop-app OAuth client (`YT_CLIENT_SECRET`) and a browser consent on this
machine (`--youtube-login`, loopback redirect + PKCE, stdlib only); the refresh
token it yields is written outside the repo (`YT_TOKEN_FILE`). The title is
built like the caption, from the tags, and the description IS the caption.

Credentials live in `.env` (FB_PAGE_ID, FB_PAGE_TOKEN, IG_BUSINESS_ACCOUNT_ID,
YT_CLIENT_SECRET, YT_CHANNEL_ID) and never in the repo. Publishing is the one stage that both leaves the
machine AND changes something irreversible, so it prints the caption and asks
before it posts unless `--yes` is given. A reel that posted is tagged green in
Finder, so `reels/` shows what has already gone out; `--draft` leaves it
untagged.
"""
import argparse
import base64
import hashlib
import http.server
import json
import os
import plistlib
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from itertools import groupby

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import quran  # noqa: E402
from generate import FFMPEG, FFPROBE, envvar  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

GRAPH = "https://graph.facebook.com/v21.0"
RUPLOAD = "https://rupload.facebook.com"

# Instagram truncates a caption past this; Facebook's limit is far higher.
# Only the ayat + tafsir can push past it (a 6-ayah span does), so the
# overflow rule drops the recited text and keeps the explanation.
IG_CAPTION_MAX = 2200

# The Finder tag a published reel carries, so `reels/` shows at a glance what
# has already gone out -- the same green label applied by hand until now.
# A tag is stored in the user-tags xattr as "<name>\n<colour index>", and the
# swatch Finder actually draws comes from the separate FinderInfo label, so
# both are written (measured: the xattr alone leaves the file colourless and
# unlisted by `mdls`). Finder's AppleScript `label index` runs the colours in
# the opposite order to the stored index -- green is 2 on disk, 6 to Finder.
PUBLISHED_TAG = "Green"
TAG_COLOR_INDEX = 2
FINDER_LABEL_INDEX = 6

# Where the cover frame is cut from, in milliseconds. Both platforms default
# to frame 0 on an API upload -- neither picks a frame the way the app's
# editor offers one -- and frame 0 of these reels is the fade-in, before the
# first caption has arrived. 1.55s is past every style's fade and lands on a
# lit frame with the first card up.
COVER_MS = 1550

# When a publish call gets no clear answer: how long the platform has to say
# what became of the post, and how many checks in a row (5 s apart) must say
# "not out", since a post can land after its connection has dropped.
CONFIRM_S = 300
CONFIRM_NO = 12

# YouTube Data API v3. youtube.upload posts; youtube.readonly is there only so
# channels?mine=true can say WHICH channel a token posts to before it does.
YT_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
YT_TOKEN_URI = "https://oauth2.googleapis.com/token"
YT_API = "https://www.googleapis.com/youtube/v3"
YT_UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
YT_SCOPES = ("https://www.googleapis.com/auth/youtube.upload",
             "https://www.googleapis.com/auth/youtube.readonly")
# Outside the repo so a fresh clone (a branch under test) reuses the sign-in.
YT_TOKEN_DEFAULT = os.path.join("~", ".config", "quran-clips",
                                "youtube-token.json")
# The API's own limits, both in characters; neither may hold "<" or ">".
YT_TITLE_MAX = 100
YT_DESC_MAX = 5000
YT_CATEGORY = "22"      # People & Blogs
YT_LOGIN_TIMEOUT_S = 300


# --- .env ------------------------------------------------------------------
def need(*keys):
    """Credentials, read through generate.envvar: shell environment first,
    then .env -- the one reader, so publish parses .env as the render does."""
    vals = [envvar(k, None) for k in keys]
    missing = [k for k, v in zip(keys, vals) if not v]
    if missing:
        raise SystemExit("missing in .env: %s" % ", ".join(missing))
    return vals


# --- the reel --------------------------------------------------------------
def probe(path):
    """-> (tags, width, height, duration_ms). One ffprobe: the duration is
    asked for here rather than by clamp_cover, which needs it on the same
    file a moment later."""
    out = subprocess.run(
        [FFPROBE, "-v", "error",
         "-show_entries", "format=duration:format_tags:stream=width,height",
         "-select_streams", "v:0", "-of", "json", path],
        capture_output=True, text=True, check=True).stdout
    d = json.loads(out)
    fmt = d.get("format") or {}
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    stream = (d.get("streams") or [{}])[0]
    return (tags, stream.get("width"), stream.get("height"),
            float(fmt.get("duration") or 0.0) * 1000)


def reel_facts(path, surah=None, ayat=None, reciter=None):
    """-> (surah, ayah_start, ayah_end, reciter, duration_ms). Tags unless
    overridden."""
    tags, w, h, dur_ms = probe(path)
    if w and h and int(w) > int(h):
        print("  ! %sx%s is landscape. Reels are 9:16: Instagram and Facebook "
              "pad or crop it, and YouTube posts it as a video, not a Short."
              % (w, h))
    if surah is None:
        m = re.search(r"Quran\s+(\d+):(\d+)-(\d+)", tags.get("comment", ""))
        if not m:
            raise SystemExit(
                "%s carries no verse span. Re-render it (generate.py tags "
                "every reel now) or pass --surah/--ayat."
                % os.path.basename(path))
        surah, a0, a1 = (int(g) for g in m.groups())
    else:
        # "83-87", "83", or with the surah spelled in: "56:83-87".
        nums = str(ayat).split(":")[-1].split("-")
        try:
            a0, a1 = int(nums[0]), int(nums[-1])
            assert len(nums) <= 2 and 0 < a0 <= a1
        except (ValueError, AssertionError):
            raise SystemExit("--ayat %r: expected 83 or 83-87" % ayat)
    if reciter is None:
        reciter = tags.get("artist", "").strip()
        if not reciter:
            raise SystemExit(
                "%s carries no reciter. Set `reciter:` in its config and "
                "re-render, or pass --reciter with his Arabic name."
                % os.path.basename(path))
    return int(surah), a0, a1, reciter, dur_ms


# --- the caption -----------------------------------------------------------
def caption(surah, a0, a1, reciter, with_ayat=True):
    """The post description: al-Muyassar over the span, then two hashtags.

    Consecutive ayat SHARE a tafsir paragraph in al-Muyassar (56:83-85 are
    explained by one), so they are grouped: every ayah of a group is quoted,
    then their single explanation, once. Printing per ayah instead repeats
    the same paragraph three times.
    """
    # "al-Tafsir al-Muyassar: ", escaped rather than pasted -- no Arabic is
    # typed into a source file here (see AGENTS.md invariant 1). Letter by
    # letter: alef lam teh feh seen yeh reh / alef lam meem yeh seen reh.
    lines = ["\u0627\u0644\u062a\u0641\u0633\u064a\u0631"      # al-Tafsir
             " \u0627\u0644\u0645\u064a\u0633\u0631: "]  # al-Muyassar
    for t, verses in groupby(quran.range(surah, a0, a1),
                             key=lambda v: quran.tafsir(surah, v["ayah"])):
        if with_ayat:
            # U+FD3E/U+FD3F ORNATE PARENTHESIS, the pair a mushaf sets an
            # ayah in. FD3F (the "right" one) is written FIRST on purpose:
            # FD3E is drawn "(" and neither is Bidi_Mirrored, so the glyph
            # is fixed while the RTL run puts the first character on the
            # right -- FD3E-first bows both ornaments away from the ayah.
            lines += ["\ufd3f %s \ufd3e (%d)" % (v["ar"], v["ayah"])
                      for v in verses]
        lines.append(t)
    tags = "#%s | #%s" % (reciter.strip().replace(" ", "_"),
                          quran.surah_name_ar(surah, plain=True).replace(" ", "_"))
    return "\n".join(lines) + "\n\n" + tags


def captions_for(surah, a0, a1, reciter, for_ig=True):
    """-> (facebook, instagram). Facebook always gets the full text; only
    Instagram's 2200-character cap can force the ayat out of it, and only
    when Instagram is actually a target."""
    full = caption(surah, a0, a1, reciter)
    ig = full
    if not for_ig:
        return full, full
    if len(ig) > IG_CAPTION_MAX:
        ig = caption(surah, a0, a1, reciter, with_ayat=False)
        print("  ! full caption is %d chars, over Instagram's %d: its copy "
              "drops the quoted ayat and keeps the tafsir."
              % (len(full), IG_CAPTION_MAX))
    if len(ig) > IG_CAPTION_MAX:
        raise SystemExit(
            "even the tafsir alone is %d chars, over Instagram's %d. Post "
            "this span by hand, or split the reel." % (len(ig), IG_CAPTION_MAX))
    return full, ig


# --- Graph API -------------------------------------------------------------
def api(path, token, params=None, method="POST"):
    params = dict(params or {})
    params["access_token"] = token
    data = urllib.parse.urlencode(params).encode()
    url = "%s/%s" % (GRAPH, path)
    if method == "GET":
        url, data = "%s?%s" % (url, data.decode()), None
    req = urllib.request.Request(url, data=data, method=method)
    try:
        return json.load(urllib.request.urlopen(req, timeout=120))
    except urllib.error.HTTPError as e:
        raise SystemExit("Graph %s %s failed:\n%s" % (
            method, path, e.read().decode()[:1500])) from e


def publish_once(name, send, landed):
    """send() is the call that puts the post out, so it is never repeated: a
    second one can post twice. With no answer, or a 5xx, landed() asks the
    platform: truthy once the post is out, False while it is not, None when
    the platform cannot tell."""
    try:
        return send()
    except (Exception, SystemExit) as e:
        if isinstance(e.__cause__, urllib.error.HTTPError) \
                and e.__cause__.code < 500:
            raise
        lost = e
    print("  %s: no clear answer to the publish call; asking whether the "
          "reel is out..." % name.lower())
    no, deadline = 0, time.monotonic() + CONFIRM_S
    while time.monotonic() < deadline:
        try:
            out = landed()
        except (Exception, SystemExit):
            out = None
        if out:
            return out
        no = no + 1 if out is False else 0
        if no == CONFIRM_NO:
            raise lost
        time.sleep(5)
    raise SystemExit(
        "%s did not answer the publish call clearly (%s) and cannot say "
        "whether the reel is out. It may be: check %s before you run this "
        "again, or it can post twice." % (name, lost, name))


def rupload(url, token, path):
    """The one call that moves bytes. Offset 0 and one shot: these files are
    tens of megabytes, and a resume protocol worth writing needs a failure
    mode worth handling -- a failed upload here is just re-run."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        body = f.read()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": "OAuth %s" % token,
        "offset": "0",
        "file_size": str(size),
        "Content-Type": "application/octet-stream",
    })
    try:
        return json.load(urllib.request.urlopen(req, timeout=900))
    except urllib.error.HTTPError as e:
        raise SystemExit("upload failed:\n%s" % e.read().decode()[:1500])


def clamp_cover(dur, ms):
    """A cover offset past the end of the reel is not an error on either
    platform -- Instagram just falls back to frame 0 and says nothing -- so
    it is caught here, where it can still be reported. `dur` is the
    milliseconds reel_facts already probed; a file that reported none is left
    alone rather than clamped against a zero."""
    if dur and ms >= dur:
        ms = int(dur / 2)
        print("  ! cover offset is past the end of a %.1fs reel; using "
              "%.2fs instead" % (dur / 1000, ms / 1000))
    return ms


def cover_frame(path, ms, out):
    """One JPEG at `ms` into the reel. Facebook has no thumb_offset -- its
    cover is uploaded as an image -- so the frame is cut here and both
    platforms end up on the SAME one."""
    subprocess.run(
        [FFMPEG, "-y", "-v", "error",
         "-ss", "%.3f" % (ms / 1000.0), "-i", path, "-frames:v", "1",
         "-q:v", "2", out], check=True)
    return out


def multipart(fields, filename, blob, field="source"):
    """-> (content_type, body). The thumbnail endpoint takes a file, not a
    URL, and this is the only call in the pipeline that needs multipart --
    12 lines against a dependency."""
    b = b"----qcpublish%d" % os.getpid()
    out = []
    for k, v in fields.items():
        out += [b"--" + b,
                b'Content-Disposition: form-data; name="%s"' % k.encode(),
                b"", str(v).encode()]
    out += [b"--" + b,
            b'Content-Disposition: form-data; name="%s"; filename="%s"'
            % (field.encode(), filename.encode()),
            b"Content-Type: image/jpeg", b"", blob, b"--" + b + b"--", b""]
    return "multipart/form-data; boundary=%s" % b.decode(), b"\r\n".join(out)


def upload_instagram(path, text, cover_ms=0):
    """Container + bytes. -> (ig, token, container id) for publish_instagram,
    which polls it once Instagram has transcoded it."""
    ig, token = need("IG_BUSINESS_ACCOUNT_ID", "FB_PAGE_TOKEN")
    print("  instagram: creating container...")
    c = api("%s/media" % ig, token, {
        "media_type": "REELS", "upload_type": "resumable",
        "caption": text, "share_to_feed": "true",
        # Milliseconds into the reel for the cover frame. The API default is
        # 0 -- the very first frame, which on these reels is the fade-in
        # before the first caption. Instagram does not pick a smart frame for
        # an API upload the way the app's editor suggests one.
        "thumb_offset": int(cover_ms)})
    cid = c["id"]
    print("  instagram: uploading %.1f MB..." % (os.path.getsize(path) / 1e6))
    rupload(c.get("uri") or "%s/ig-api-upload/v21.0/%s" % (RUPLOAD, cid),
            token, path)
    return ig, token, cid


def publish_instagram(ig, token, cid, publish=True):
    # The container transcodes after the bytes land; media_publish on an
    # IN_PROGRESS container is an error, not a wait.
    for _ in range(60):
        st = api(cid, token, {"fields": "status_code,status"}, method="GET")
        if st.get("status_code") == "FINISHED":
            break
        if st.get("status_code") == "ERROR":
            raise SystemExit("instagram container failed: %s" % st.get("status"))
        time.sleep(5)
    else:
        raise SystemExit("instagram container still processing after 5 min "
                         "(container %s -- publish it by hand)" % cid)
    if not publish:
        print("  instagram: container %s ready, NOT published (--draft)" % cid)
        return None

    def landed():
        code = api(cid, token, {"fields": "status_code"},
                   method="GET")["status_code"]
        return {"PUBLISHED": True, "FINISHED": False, "ERROR": False,
                "EXPIRED": False}.get(code)

    media = publish_once("Instagram", lambda: api(
        "%s/media_publish" % ig, token, {"creation_id": cid})["id"], landed)
    if media is True:       # the media id was in the lost answer
        print("  instagram: container %s is published" % cid)
        return None
    try:
        link = api(media, token, {"fields": "permalink"}, method="GET")
    except (Exception, SystemExit) as e:
        print("  ! instagram permalink unavailable: %s" % e)
        link = {}
    print("  instagram: %s" % link.get("permalink", media))
    return link.get("permalink")


def set_facebook_cover(token, video_id, jpeg):
    """Facebook's reel cover is an uploaded image, not an offset. Not fatal:
    a reel whose cover stayed on frame 0 is still a published reel, so this
    reports and moves on rather than taking the post down with it."""
    try:
        with open(jpeg, "rb") as f:
            blob = f.read()
        ctype, body = multipart({"is_preferred": "true", "access_token": token},
                                os.path.basename(jpeg), blob)
        req = urllib.request.Request(
            "%s/%s/thumbnails" % (GRAPH, video_id), data=body, method="POST",
            headers={"Content-Type": ctype})
        urllib.request.urlopen(req, timeout=120)
        return True
    except OSError as e:
        detail = (e.read().decode()[:300]
                  if isinstance(e, urllib.error.HTTPError) else str(e))
        print("  ! facebook cover not set: %s" % detail)
        return False


def publish_facebook(path, text, publish=True, cover=None):
    page, token = need("FB_PAGE_ID", "FB_PAGE_TOKEN")
    print("  facebook: opening reel session...")
    s = api("%s/video_reels" % page, token, {"upload_phase": "start"})
    vid = s["video_id"]
    print("  facebook: uploading %.1f MB..." % (os.path.getsize(path) / 1e6))
    rupload(s.get("upload_url") or "%s/video-upload/v21.0/%s" % (RUPLOAD, vid),
            token, path)
    if cover:
        set_facebook_cover(token, vid, cover)
    state = "PUBLISHED" if publish else "DRAFT"

    def landed():
        st = api(vid, token, {"fields": "status"}, method="GET")["status"]
        video, phase = st["video_status"], st["publishing_phase"]
        if phase.get("publish_status") == state.lower():
            return True
        # An accepted finish waits for the encode, so "not_started" decides
        # nothing until the video is ready.
        if video in ("error", "expired", "upload_failed") or (
                video == "ready" and phase["status"] == "not_started"):
            return False
        return None

    publish_once("Facebook", lambda: api("%s/video_reels" % page, token, {
        "upload_phase": "finish", "video_id": vid, "video_state": state,
        "description": text}), landed)
    if not publish:
        print("  facebook: video %s saved as a DRAFT" % vid)
        return None
    try:
        link = api(vid, token, {"fields": "permalink_url"}, method="GET")
    except (Exception, SystemExit) as e:
        print("  ! facebook permalink unavailable: %s" % e)
        link = {}
    url = link.get("permalink_url", "")
    print("  facebook: %s" % (("https://facebook.com" + url) if url else vid))
    return url


# --- YouTube ---------------------------------------------------------------
def youtube_meta(surah, a0, a1, reciter, title=None):
    """-> (title, description, tags). The description is the Facebook
    caption; past YouTube's 5000 characters it drops the ayat, as Instagram's
    does."""
    if title is None:
        # "Tilawa min" (a recitation from), escaped as invariant 1 asks:
        # teh lam alef waw teh-marbuta / meem noon.
        title = "\u062a\u0644\u0627\u0648\u0629 \u0645\u0646 %s - %s" % (
            quran.surah_name_ar(surah, plain=True), reciter.strip())
    desc = caption(surah, a0, a1, reciter)
    if len(desc) > YT_DESC_MAX:
        desc = caption(surah, a0, a1, reciter, with_ayat=False)
        print("  ! full caption is over YouTube's %d characters: its "
              "description drops the quoted ayat and keeps the tafsir."
              % YT_DESC_MAX)
    if len(desc) > YT_DESC_MAX:
        raise SystemExit("even the tafsir alone is over YouTube's %d "
                         "characters." % YT_DESC_MAX)
    if len(title) > YT_TITLE_MAX:
        raise SystemExit("YouTube title is %d chars, over %d: pass --yt-title"
                         % (len(title), YT_TITLE_MAX))
    if any(c in title + desc for c in "<>"):
        raise SystemExit("YouTube refuses '<' and '>' in a title or description")
    tags = [reciter.strip(), quran.surah_name_ar(surah, plain=True),
            "Surah " + quran.surah_name(surah), "Quran"]
    return title, desc, tags


def google(req, timeout=120):
    """One Google request -> (parsed JSON, headers); an HTTP error becomes
    the API's own message, as api() does for Graph."""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return (json.loads(raw) if raw else {}), r.headers
    except urllib.error.HTTPError as e:
        raise SystemExit("Google %s %s failed:\n%s" % (
            req.get_method(), req.full_url.split("?")[0],
            e.read().decode()[:1500])) from e


def token_request(fields):
    return google(urllib.request.Request(
        YT_TOKEN_URI, data=urllib.parse.urlencode(fields).encode(),
        method="POST"))[0]


def youtube_token_file():
    return os.path.abspath(os.path.expanduser(
        envvar("YT_TOKEN_FILE", YT_TOKEN_DEFAULT)))


def youtube_access():
    """-> a fresh access token from the stored refresh token."""
    path = youtube_token_file()
    try:
        with open(path, encoding="utf-8") as f:
            t = json.load(f)
    except FileNotFoundError:
        raise SystemExit("no YouTube sign-in at %s: run publish.py "
                         "--youtube-login" % path)
    try:
        return token_request({
            "grant_type": "refresh_token", "refresh_token": t["refresh_token"],
            "client_id": t["client_id"], "client_secret": t["client_secret"],
        })["access_token"]
    except SystemExit as e:
        raise SystemExit("%s\nsign in again: publish.py --youtube-login" % e)


def youtube_channel(token):
    """-> (channel id, title) of the channel this token posts to."""
    url = "%s/channels?part=id,snippet&mine=true" % YT_API
    items = google(urllib.request.Request(url, headers={
        "Authorization": "Bearer %s" % token}))[0].get("items") or []
    if not items:
        raise SystemExit("this Google account has no YouTube channel")
    return items[0]["id"], items[0]["snippet"]["title"]


def youtube_login():
    """Browser consent on this machine -> a refresh token in
    youtube_token_file(). Google's installed-app flow: a loopback redirect
    to a port picked here, PKCE, and `prompt=consent` so a refresh token is
    issued even when this account consented before."""
    secret = envvar("YT_CLIENT_SECRET", None)
    if not secret:
        raise SystemExit("missing in .env: YT_CLIENT_SECRET (the downloaded "
                         "Desktop-app OAuth client JSON)")
    with open(os.path.expanduser(secret), encoding="utf-8") as f:
        client = json.load(f).get("installed")
    if not client:
        raise SystemExit("%s is not a Desktop-app OAuth client" % secret)
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(16)
    got = {}

    class Callback(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            # A browser also asks for /favicon.ico; only the answer to THIS
            # request carries the state.
            ok = q.get("state", [None])[0] == state
            if ok:
                got.update({k: v[0] for k, v in q.items()})
            self.send_response(200 if ok else 404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            if ok:
                self.wfile.write(b"Signed in. You can close this tab.")

        def log_message(self, *_):
            pass

    # A thread per connection: a browser's idle preconnect must not hold the
    # real callback behind it.
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Callback)
    srv.timeout = 1
    redirect = "http://127.0.0.1:%d/" % srv.server_port
    url = "%s?%s" % (YT_AUTH, urllib.parse.urlencode({
        "client_id": client["client_id"], "redirect_uri": redirect,
        "response_type": "code", "scope": " ".join(YT_SCOPES),
        "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(
            verifier.encode()).digest()).rstrip(b"=").decode(),
        "code_challenge_method": "S256"}))
    print("sign in with the Google account that owns the channel:\n  %s" % url)
    webbrowser.open(url)
    deadline = time.monotonic() + YT_LOGIN_TIMEOUT_S
    try:
        while not got and time.monotonic() < deadline:
            srv.handle_request()
    finally:
        srv.server_close()
    if not got:
        raise SystemExit("no sign-in within %ds" % YT_LOGIN_TIMEOUT_S)
    if "code" not in got:
        raise SystemExit("sign-in refused: %s" % got.get("error", got))
    tok = token_request({
        "grant_type": "authorization_code", "code": got["code"],
        "redirect_uri": redirect, "code_verifier": verifier,
        "client_id": client["client_id"],
        "client_secret": client["client_secret"]})
    if "refresh_token" not in tok:
        raise SystemExit("Google issued no refresh token: %s" % sorted(tok))
    # The consent screen lets each scope be unticked; refuse before saving.
    missing = set(YT_SCOPES) - set(tok.get("scope", "").split())
    if missing:
        raise SystemExit("Google granted no %s: sign in again and allow "
                         "every permission; nothing saved"
                         % ", ".join(sorted(missing)))
    # Checked before anything is written, so signing in with the wrong
    # account leaves a working token in place.
    cid, name = youtube_channel(tok["access_token"])
    want = envvar("YT_CHANNEL_ID", None)
    if want and cid != want:
        raise SystemExit("signed in to %s (%s), not YT_CHANNEL_ID %s: "
                         "nothing saved" % (name, cid, want))
    path = youtube_token_file()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # A fresh owner-only file renamed over the old one: an interrupted write
    # never leaves half a token, and a symlink at `path` is replaced, not
    # followed. google-auth's authorized_user shape, so its tools read it too.
    tmp = "%s.%d.tmp" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"type": "authorized_user",
                       "client_id": client["client_id"],
                       "client_secret": client["client_secret"],
                       "refresh_token": tok["refresh_token"],
                       "token_uri": YT_TOKEN_URI,
                       "scopes": list(YT_SCOPES)}, f)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    print("signed in: %s (%s), token in %s" % (name, cid, path))


def publish_youtube(path, title, desc, tags, publish=True):
    """Resumable upload: a session POST carrying the metadata, then one PUT
    of the bytes (offset 0, one shot, for rupload's reason). `publish=False`
    uploads it private, flippable to public in Studio."""
    token = youtube_access()
    cid, name = youtube_channel(token)
    want = envvar("YT_CHANNEL_ID", None)
    if want and cid != want:
        raise SystemExit("signed in to %s (%s), not YT_CHANNEL_ID %s"
                         % (name, cid, want))
    # Read once, before the session: the size declared and the bytes sent
    # come from the same snapshot even if a render replaces the file.
    with open(path, "rb") as f:
        blob = f.read()
    size = len(blob)
    privacy = "public" if publish else "private"
    body = {"snippet": {"title": title, "description": desc, "tags": tags,
                        "categoryId": YT_CATEGORY, "defaultLanguage": "ar",
                        "defaultAudioLanguage": "ar"},
            "status": {"privacyStatus": privacy,
                       "selfDeclaredMadeForKids": False}}
    print("  youtube: opening upload session on %s..." % name)
    _, headers = google(urllib.request.Request(
        "%s?uploadType=resumable&part=snippet,status" % YT_UPLOAD,
        data=json.dumps(body).encode(), method="POST", headers={
            "Authorization": "Bearer %s" % token,
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(size),
            "X-Upload-Content-Type": "video/mp4"}))
    print("  youtube: uploading %.1f MB..." % (size / 1e6))

    def put(data, timeout, extra={}):
        return google(urllib.request.Request(
            headers["Location"], data=data, method="PUT", headers={
                "Authorization": "Bearer %s" % token,
                "Content-Type": "video/mp4", **extra}), timeout=timeout)[0]

    def landed():
        """An empty PUT: the video if the upload completed, else a 308 with
        the range received. All of it received is a video still to come."""
        try:
            return put(b"", 120, {"Content-Range": "bytes */%d" % size})
        except SystemExit as e:
            if e.__cause__.code != 308:
                raise
            whole = "bytes=0-%d" % (size - 1)
            return None if e.__cause__.headers.get("Range") == whole else False

    v = publish_once("YouTube", lambda: put(blob, 900), landed)
    got = v["status"]["privacyStatus"]
    print("  youtube: https://youtu.be/%s (%s)" % (v["id"], got))
    if got != privacy:
        raise SystemExit("youtube: video %s is %s, not %s" % (v["id"], got,
                                                              privacy))
    return v["id"]


def find_reel(arg):
    """Accept whatever names the reel: a path, a bare filename, or the reel
    name alone. `publish` is typed from any directory and the file is usually
    dragged in or half-remembered, so the argument is resolved against
    reels/ rather than the shell's cwd. Ambiguity is never guessed at."""
    if os.path.exists(arg) and not os.path.isdir(arg):
        return arg
    name = os.path.basename(arg)
    reels = os.path.join(ROOT, "reels")
    for cand in (name, name + ".mp4"):
        if os.path.exists(os.path.join(reels, cand)):
            return os.path.join(reels, cand)
    stem = name.lower().removesuffix(".mp4")
    hits = [f for f in sorted(os.listdir(reels))
            if f.endswith(".mp4") and stem in f.lower()]
    if len(hits) == 1:
        return os.path.join(reels, hits[0])
    if hits:
        raise SystemExit("%r matches %d reels:\n  %s"
                         % (arg, len(hits), "\n  ".join(hits)))
    raise SystemExit("no reel matches %r (looked in %s)" % (arg, reels))


def mark_published(path):
    """Tag the reel green in Finder, the way a posted reel has always been
    marked by hand.

    Existing tags are preserved and the tag is not duplicated on a re-post.
    Cosmetic and macOS-only: a failure here never fails a publish that already
    succeeded, so it is reported rather than raised."""
    if sys.platform != "darwin":
        return
    key = "com.apple.metadata:_kMDItemUserTags"
    try:
        # -x: hex out. The payload is a binary plist and is not text.
        cur = subprocess.run(["xattr", "-p", "-x", key, path],
                             capture_output=True, text=True)
        tags = []
        if cur.returncode == 0:
            blob = bytes.fromhex("".join(cur.stdout.split()))
            tags = list(plistlib.loads(blob))
        if any(t.split("\n")[0] == PUBLISHED_TAG for t in tags):
            return
        tags.append("%s\n%d" % (PUBLISHED_TAG, TAG_COLOR_INDEX))
        subprocess.run(
            ["xattr", "-w", "-x", key,
             plistlib.dumps(tags, fmt=plistlib.FMT_BINARY).hex(), path],
            check=True, capture_output=True)
        # The path goes in as an argument, never spliced into the script: a
        # quote or backslash in a filename would otherwise be AppleScript.
        subprocess.run(
            ["osascript", "-e", "on run argv", "-e",
             'tell application "Finder" to set label index of '
             "(POSIX file (item 1 of argv) as alias) to %d"
             % FINDER_LABEL_INDEX, "-e", "end run", os.path.abspath(path)],
            capture_output=True, timeout=15)
        print("  tagged %s in Finder" % PUBLISHED_TAG.lower())
    except Exception as e:                                  # noqa: BLE001
        print("  ! could not tag the file %s: %s" % (PUBLISHED_TAG.lower(), e))


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="publish a rendered reel to Instagram + Facebook "
                    "(+ YouTube with --youtube)")
    ap.add_argument("reel", nargs="?",
                    help="reels/<name>.mp4, or just the reel's name")
    only = ap.add_mutually_exclusive_group()
    only.add_argument("--ig-only", action="store_true")
    only.add_argument("--fb-only", action="store_true")
    only.add_argument("--yt-only", action="store_true")
    ap.add_argument("--youtube", action="store_true",
                    help="also upload to YouTube")
    ap.add_argument("--youtube-login", action="store_true",
                    help="sign in to YouTube in the browser and stop")
    ap.add_argument("--yt-title", help="override the built YouTube title")
    ap.add_argument("--draft", action="store_true",
                    help="upload but do not publish: an Instagram container, "
                         "a Facebook draft and a private YouTube video, all "
                         "publishable by hand")
    ap.add_argument("--caption-only", action="store_true",
                    help="print the caption and stop -- no network")
    ap.add_argument("--dry", action="store_true",
                    help="copy the caption to the clipboard and stop -- no network")
    ap.add_argument("--yes", "-y", action="store_true",
                    help="skip the confirmation prompt")
    ap.add_argument("--cover-ms", type=int, default=COVER_MS,
                    help="milliseconds into the reel for the cover frame "
                         "(default %d; 0 = the first frame)" % COVER_MS)
    ap.add_argument("--surah", type=int, help="override the mp4's tags")
    ap.add_argument("--ayat", help="e.g. 83-87 (with --surah)")
    ap.add_argument("--reciter", help="Arabic name, as the hashtag spells him")
    a = ap.parse_args(argv)
    if a.youtube_login:
        youtube_login()
        return 0
    if not a.reel:
        ap.error("the reel is required")
    if (a.surah is None) != (a.ayat is None):
        ap.error("--surah and --ayat go together")
    if a.youtube and (a.ig_only or a.fb_only):
        ap.error("--youtube adds YouTube to Instagram + Facebook; for two "
                 "targets run twice, for YouTube alone use --yt-only")
    yt = a.youtube or a.yt_only

    a.reel = find_reel(a.reel)
    surah, a0, a1, reciter, dur_ms = reel_facts(a.reel, a.surah, a.ayat,
                                                a.reciter)
    print("%s -- %s %d:%d-%d, %s" % (os.path.basename(a.reel),
                                     quran.surah_name(surah), surah, a0, a1,
                                     reciter))
    fb_text, ig_text = captions_for(surah, a0, a1, reciter,
                                    for_ig=not (a.fb_only or a.yt_only))
    if yt:
        yt_title, yt_desc, yt_tags = youtube_meta(surah, a0, a1, reciter,
                                                  a.yt_title)
    if a.dry:
        subprocess.run(["pbcopy"], input=ig_text.encode(), check=True)
        print("caption copied to clipboard")
        return 0
    print("-" * 60)
    print(ig_text)
    print("-" * 60)
    if yt:
        print("YouTube title: %s\nYouTube tags:  %s" % (yt_title,
                                                        ", ".join(yt_tags)))
        if yt_desc != ig_text:
            print("YouTube description:\n%s" % yt_desc)
    if a.caption_only:
        return 0

    targets = []
    if not (a.fb_only or a.yt_only):
        targets.append("Instagram")
    if not (a.ig_only or a.yt_only):
        targets.append("Facebook")
    if yt:
        targets.append("YouTube")
    what = "upload as DRAFT" if a.draft else "PUBLISH"
    if not a.yes:
        if input("%s to %s? [y/N] " % (what, " + ".join(targets))).strip().lower() \
                not in ("y", "yes"):
            return 1

    if a.cover_ms:
        a.cover_ms = clamp_cover(dur_ms, a.cover_ms)
    # A Facebook failure must not strand an Instagram container that is
    # already uploaded; a partial post still needs its Finder tag.
    posted, failed = [], []
    try:
        container = None
        if "Instagram" in targets:
            try:
                container = upload_instagram(a.reel, ig_text,
                                             cover_ms=a.cover_ms)
            except (Exception, SystemExit) as e:
                failed.append(("Instagram", e))
        # Instagram transcodes the container after its bytes land; the whole
        # Facebook and YouTube flows run inside that wait instead of after it.
        if "Facebook" in targets:
            cover = None
            try:
                if a.cover_ms:
                    cover = os.path.join(tempfile.gettempdir(),
                                         "qc-cover-%d.jpg" % os.getpid())
                    cover_frame(a.reel, a.cover_ms, cover)
                publish_facebook(a.reel, fb_text, publish=not a.draft,
                                 cover=cover)
                posted.append("Facebook")
            except (Exception, SystemExit) as e:
                failed.append(("Facebook", e))
            finally:
                if cover and os.path.exists(cover):
                    try:
                        os.remove(cover)
                    except OSError as e:
                        print("  ! could not remove cover %s: %s" % (cover, e))
        if yt:
            try:
                publish_youtube(a.reel, yt_title, yt_desc, yt_tags,
                                publish=not a.draft)
                posted.append("YouTube")
            except (Exception, SystemExit) as e:
                failed.append(("YouTube", e))
        if container:
            try:
                publish_instagram(*container, publish=not a.draft)
                posted.insert(0, "Instagram")
            except (Exception, SystemExit) as e:
                failed.insert(0, ("Instagram", e))
    finally:
        if posted and not a.draft:
            mark_published(a.reel)
        if len(posted) < len(targets):
            print("  ! %s %s only" % (
                "draft ready on" if a.draft else "confirmed on",
                " + ".join(posted) or "nothing"))
    if len(targets) == 1 and failed:
        raise failed[0][1]
    if failed:
        raise SystemExit("\n".join("%s failed: %s" % f for f in failed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
