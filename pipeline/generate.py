"""pipeline/generate.py -- reel config YAML -> rendered reel.

    python3 pipeline/generate.py sources/<id>/<reel>.yaml
    python3 pipeline/generate.py --print-schema
    python3 pipeline/generate.py <reel>.yaml --verify-only

This file owns everything the styles share: config validation, verse
resolution, aligning the Whisper word timings against the known-correct
mushaf text, caption grouping, silence handling, suppress/nudge corrections
and verse-number ornaments. Rendering and compositing are the style files'
job -- render_text.py (Arabic + English over graded footage, at either
1080x1920 `vertical` or 1920x1080 `horizontal`) and render_bars.py (1920x1080,
Arabic-only pills over the full picture), dispatched on the config's `style:`
key. `--vertical` delivers a landscape render letterboxed onto 1080x1920
inside the style's own graph -- one encode, no second generation.
`--verify-only` stops after the verification block: a split or timing check
costs seconds instead of a render.

    TEXT INTEGRITY. Caption Arabic is built by slicing the word list of
    `quran.ayah()` -- the committed Uthmani text -- never from the Whisper
    transcript and never retyped. The transcript's only job is TIMING.

Word timing comes from <reel>.align.json (pipeline/align.py's CTC forced
alignment) when it exists beside the config; otherwise the mushaf words are
matched onto whisper.json here. A config that names its verse span and has
been through align.py never reads a transcript at all.

Config resolution: `input` defaults to the source.* next to the config,
`whisper` to the whisper.json next to it, `output` to reels/<config-name>.mp4.
So the normal layout needs none of the three spelled out:

    sources/<id>/source.mp4
    sources/<id>/whisper.json      (from transcribe.py; only when no
                                    <reel>.align.json / no verse span)
    sources/<id>/my-reel.yaml      ->  reels/my-reel.mp4
"""
import argparse
import contextlib
import hashlib
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import quran  # noqa: E402


def envvar(name, default=None):
    """Process environment, then ROOT/.env, then `default` -- the precedence
    .env.example documents. Every script reads .env through this one. Machine
    config only: nothing read here may reach a pixel (invariant 4)."""
    if os.environ.get(name):
        return os.environ[name]
    path = os.path.join(ROOT, ".env")
    if os.path.exists(path):
        for raw in open(path, encoding="utf-8"):
            line = raw.strip()
            if line.startswith("export "):
                line = line[7:].lstrip()
            k, sep, v = line.partition("=")
            if sep and k.strip() == name:
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                elif " #" in v:
                    v = v.split(" #", 1)[0].rstrip()
                if v:
                    return v
    return default


def venv_python(name):
    """tools/<name>-venv's interpreter: bin/python, or Scripts/python.exe on
    Windows -- whichever exists, else this platform's."""
    venv = os.path.join(ROOT, "tools", name + "-venv")
    paths = [os.path.join(venv, "bin", "python"),
             os.path.join(venv, "Scripts", "python.exe")]
    return next((p for p in paths if os.path.exists(p)),
                paths[os.name == "nt"])


def use_venv(name):
    """Re-run this script under tools/<name>-venv unless it runs there
    already, so every stage starts from any python3. Without the venv it
    stays here, where the import that needs it says so."""
    py = venv_python(name)
    if not os.path.exists(py) or os.path.samefile(
            sys.prefix, os.path.dirname(os.path.dirname(py))):
        return
    if os.name == "nt":  # no exec on Windows: the child's exit is ours
        sys.exit(subprocess.run([py] + sys.argv).returncode)
    os.execv(py, [py] + sys.argv)


# The one resolution every render-side script uses: the renderers, fx.py,
# publish.py and letterbox.py all import these rather than read QC_* again.
FFMPEG = envvar("QC_FFMPEG", "ffmpeg")
FFPROBE = envvar("QC_FFPROBE", "ffprobe")

# What a fetched source may be called; resolve_paths takes the first present.
SOURCE_NAMES = tuple("source" + e for e in (".mp4", ".mkv", ".webm", ".mov",
                                           ".m4a", ".mp3", ".wav"))

# Beside the bars heat/snow caches: machine-local, gitignored with tools/, and
# outside /tmp so the macOS sweep does not re-bill the cut. Safe to delete.
TRIM_CACHE = os.path.join(ROOT, "tools", "cache", "trim")

FPS = 30    # every reel's frame rate, and the most trim_media's cut carries

ARABIC_FONT_NAMES = ("uthmanic_hafs", "thuluth")     # render_text.ARABIC_FONTS
ENGLISH_FONT_NAMES = ("albertus", "gentium")         # render_text.ENGLISH_FONTS

# A pause longer than this (seconds) is a deliberate rest in the recitation,
# not a breath: drop the caption and leave the frame clean until the reciter
# resumes, rather than holding stale text on screen for the whole silence.
MAX_HOLD = 3.0

DEFAULTS = {
    "style": "vertical",         # vertical | horizontal | bars
    "input": None,               # media path; default: source.* beside config
    "whisper": None,             # word timings; default: whisper.json beside it
    "output": None,              # default: reels/<config-name>.mp4

    "surah": None,               # verse span; omit all three to auto-detect
    "ayah_start": None,          # from the whisper transcript (reliable only
    "ayah_end": None,            # for short 1-4 ayah windows)
    "ayah_end_words": None,      # stop after this many spoken words of
                                 # ayah_end: the recitation ends mid-ayah

    "reciter": None,             # his name in Arabic, spelled as the post's
                                 # hashtag spells it. Never on screen: it is
                                 # written into the mp4's tags so
                                 # pipeline/publish.py can caption the reel
                                 # from the file alone.

    "groups": None,              # caption splits -- see --print-schema
    "recitation": None,          # [[first, last], ...] the span's words in
                                 # the order SAID -- see --print-schema

    "signature": None,           # handle burned bottom-centre, or null/omitted
                                 # for none. `bars` never burns one whatever
                                 # this says -- see render_bars.py.

    "trim": None,                # [start, end] seconds cut from source first
    "suppress": [],              # [[a, b]] windows left uncaptioned
    "nudge": [],                 # [{"group": i, "start": dt, "end": dt}]
    "verse_numbers": None,       # ayah ornament; default: on for vertical and
                                 # horizontal, off for bars

    "x_offset": 0,               # px nudge from the style's own anchor, which
    "y_offset": 0,               # is already solved: +right / +down. 0/0 is
                                 # the anchor itself, not necessarily centre.
    "signature_offset": 0,       # px, vertical + horizontal (bars burns no
                                 # signature): + lower / - higher.
                                 # The signature is ALWAYS horizontally
                                 # centered; there is no x knob on purpose.
    "signature_scale": 1.0,      # x the house 28px signature

    # every style ---------------------------------------------------------
    "crop": None,                # {x,y,w,h} source-px window -> the canvas.
                                 # pipeline/crop.py solves it.

    # vertical + horizontal -----------------------------------------------
    "arabic_font": "uthmanic_hafs",   # uthmanic_hafs | thuluth
    "english_font": "albertus",       # albertus | gentium
    "arabic_scale": 1.0,         # x the house nominal 72pt
    "english_scale": 1.0,        # x the house 33pt caps
    "text_width_frac": None,     # override the ink-width cap the fitted point
                                 # size is solved against, as a fraction of
                                 # canvas width. The house caps (0.51 Arabic /
                                 # 0.55 English on landscape) hold the type to
                                 # the reference reels' measure, and a *_scale
                                 # above them silently stops scaling instead of
                                 # erroring. Raise it only when the widest card
                                 # still leaves real margin at the size asked
                                 # for; splitting the widest groups is the
                                 # other way to buy the same size.
    "english_caps": True,        # ALL-CAPS English (the reference reels' own
                                 # setting); false sets it as authored
    "vignette": True,            # the grade plate's soft edge darkening
    "backing": True,             # the soft dark ellipse behind the caption
                                 # block; false leaves dim + vignette only
    "dim": 0.118,                # flat black over the footage, 0 (untouched)
                                 # to 1 (black). 0.118 = the measured 30/255.
                                 # The backing carries the type's contrast, so
                                 # this is the global mood knob: dial it down
                                 # for footage that should stay bright.
    "caption_transition": 0.6,   # seconds per card change: the old card fades
                                 # out over the first half, then the new one
                                 # fades in over the second. 0.6 keeps the old
                                 # card up to about the end of its last word
                                 # across the 0.16-0.86s breaths measured at
                                 # hujurat-4-5's card boundaries.
    "caption_lead": 0.0,         # seconds every card after the first comes
                                 # in earlier, its predecessor's exit with
                                 # it. 0 = half up on its first word.
    "face_bottom": None,         # vertical only: fraction of the canvas
                                 # height at which the reciter's head box
                                 # ends, measured by crop.py. The caption
                                 # block hangs just below it; omit and the
                                 # block is centred on the frame instead.

    # bars style only ----------------------------------------------------
    "bar_color": None,           # "#RRGGBB"; default: derived from the footage
    "grade": None,               # eq= overrides for the picture grade, e.g.
                                 # {brightness: -0.05, gamma: 1.0}, merged over
                                 # the house grade in render_bars.py. Keys:
                                 # brightness contrast saturation gamma.
    "fx": None,                  # per-stage switches, e.g. {heat: false};
                                 # stages: grade scrim glow barglow textglow
                                 # scan snow heat (grade off by default)
}


def config_schema():
    return """Per-reel config YAML, kept in the source's own folder.
Every key has a working default with the standard layout; an unknown key is
an error rather than a silent no-op.

    style: vertical                 # vertical | horizontal | bars
    signature: "TilawatQuraniyyah"  # handle, burned bottom-centre. Omit or
                                    # null for none. `bars` NEVER burns one,
                                    # whatever this says.

    surah: 33                       # verse span. Omit all three to auto-detect
    ayah_start: 56                  # from whisper.json (short clips only)
    ayah_end: 56
    ayah_end_words: 18              # optional: the reel ends after this many
                                    # spoken words of ayah_end (recitation
                                    # stops mid-ayah). No ornament on it.
    reciter: "..."                  # his name in ARABIC, spelled the way the
                                    # post's hashtag spells it. Copied from
                                    # the source's own title or an earlier
                                    # post, never transliterated. Goes into
                                    # the mp4's tags, never on screen;
                                    # pipeline/publish.py captions from them.

    trim: [927.3, 957.3]            # seconds of source this reel covers.
                                    # Omit and pipeline/align.py measures it
                                    # off the recitation and writes it here.

    recitation: [[0, 6], [5, 13]]   # optional: the span's words in the order
                                    # SAID, [first, last] 0-based inclusive.
                                    # A stop and restart (waqf + ibtida') is
                                    # its own run, aligned and captioned
                                    # again. Needs groups, which then
                                    # partition THIS stream and end a card
                                    # where each run ends.

    groups:                         # caption cards, in Arabic word order.
      - n_words: 6                  # n_words must sum EXACTLY over the verse
        english: "Indeed, Allah..." # range's word count -- a mis-split fails
      - n_words: 5                  # loudly instead of shifting every caption.
        english: "..."              # english: vertical + horizontal only;
        line_split: 3               # bars is Arabic-only. bars: words on
                                    # line 1 (omit = auto). Omit groups
                                    # entirely for draft auto-grouping.

    crop: {x: 78, y: 30, w: 1280, h: 720}   # the reframing window, in SOURCE
    x_offset: -365                  # pixels, and the caption anchor. BOTH are
    face_bottom: 0.38               # solved by `pipeline/crop.py --write`;
                                    # see Framing below for which style uses
                                    # which key.
    y_offset: 0                     # px nudges on the solved anchor, both
                                    # styles (+x right, +y down)
    signature_offset: 0             # px: + lower / - higher (vertical and
                                    # horizontal). The signature is ALWAYS
                                    # horizontally centered.
    signature_scale: 1.0            # x the house signature size

    verse_numbers: true             # ayah ornament (default: on for vertical
                                    # and horizontal, off for bars)
    suppress: [[33, 58]]            # leave these second-windows uncaptioned
    nudge:                          # per-caption timing fix, applied LAST
      - {group: 3, start: -1.8}     # keys: group (0-based card), start, end

    # vertical + horizontal: arabic_font (uthmanic_hafs | thuluth),
    #   english_font (albertus | gentium), arabic_scale, english_scale
    #   (multipliers on the house 72pt Arabic / 33pt English caps),
    #   text_width_frac (raises the ink-width cap the fitted size is solved
    #   against, so a *_scale is not silently clipped by it),
    #   english_caps (true = ALL-CAPS, the reference reels' setting),
    #   vignette (true | false), dim (0 untouched .. 1 black; 0.118 house),
    #   backing (true | false: the dark ellipse behind the caption block),
    #   caption_transition (seconds per card change, half fading the old
    #   card out, then half fading the new one in; 0.6 house),
    #   caption_lead (seconds each later card comes in earlier; 0 house)
    # bars style: bar_color ("#RRGGBB" | omit for auto),
    #   grade: {brightness: -0.05, gamma: 1.0, ...} to move the picture
    #   grade for THIS source only (keys: brightness contrast saturation
    #   gamma; enables and merges over the house grade),
    #   fx: {heat: false, ...} to switch stages off (grade scrim glow
    #   barglow textglow scan snow heat; heat off is the cheap preview)

    input / whisper / output        # only to override the standard layout

Generation prints a verification block: every card's Arabic beside its
authored English, then each verse in BOTH reference editions (Saheeh
International and Mufti Taqi Usmani). Check every card against both before
accepting a render -- where the two editions agree on clause order, a card
whose English contradicts them is mis-split.

FRAMING. `crop` is the window of SOURCE pixels that becomes the canvas, so a
render never consults a detector and reproduces anywhere. It is REQUIRED
whenever the source is on the wrong side of square for the style (a landscape
source for a `vertical` reel, or the reverse); a source already the right way
round is cover-scaled and needs none. The caption anchor is solved with it and
differs per style:

    horizontal   block centred vertically, its column OPPOSITE the reciter,
                 via `x_offset` (crop.py's equal-gap solve)
    vertical     block centred horizontally, its top just BELOW his chin,
                 via `face_bottom`
    bars         the pill column, via `x_offset`

With neither key the block is centred on both axes -- which is also the right
answer for a shot with no reciter in it.

Output is 1080x1920 for `vertical`, 1920x1080 for `horizontal` and `bars`,
30fps, always: a low-quality source is upscaled rather than delivered small.
"""


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)


@contextlib.contextmanager
def part_file(path):
    """Yield a pid-tagged part path to write `path`'s bytes to; rename it
    into place only if the block completes, and remove it either way. The
    delivered reel must never be half a file, and the media caches (trim,
    heat, snow) are keyed by name alone, so a file that exists must be
    complete -- and a producer killed from outside (^C, a
    timeout, the OOM killer) never reaches a cleanup line of its own, leaving
    a truncated mp4 every later run would load as a valid short input. The
    pid goes BEFORE the extension: ffmpeg picks its muxer off the suffix."""
    base, ext = os.path.splitext(path)
    part = "%s.%d.part%s" % (base, os.getpid(), ext)
    try:
        yield part
        os.replace(part, path)
    finally:
        if os.path.exists(part):
            os.remove(part)


# ---------- media ----------------------------------------------------------

def shown_size(v):
    """An ffprobe video stream's (width, height) as ffmpeg decodes it: with a
    phone's rotation applied. (0, 0) for no stream."""
    w, h = v.get("width", 0), v.get("height", 0)
    turned = any(d.get("rotation", 0) % 180 == 90
                 for d in v.get("side_data_list", []))
    return (h, w) if turned else (w, h)


def get_video_info(path):
    """Frame size (`shown_size`), average frame rate, chroma siting and
    duration. An audio-only input has no video stream, so width/height come
    back 0 and run_config refuses it: every style renders over footage."""
    out = run([FFPROBE, "-v", "error", "-select_streams", "v:0",
               "-show_entries", "stream=width,height,avg_frame_rate,"
               "chroma_location:stream_side_data=rotation",
               "-show_entries", "format=duration", "-of", "json", path]).stdout
    data = json.loads(out)
    v = (data.get("streams") or [{}])[0]
    w, h = shown_size(v)
    num, den = map(int, v.get("avg_frame_rate", "0/0").split("/"))
    return {"width": w, "height": h, "fps": num / den if den else 0.0,
            "chroma": v.get("chroma_location", "unspecified"),
            "duration": float(data.get("format", {}).get("duration", 0))}


def trim_media(path, start, end, thumb=False):
    """Cut [start, end) out of the source and re-encode. Re-encoding rather
    than stream-copying is deliberate: a copy cuts only at the nearest
    keyframe, which shifts the real start by up to a GOP and would offset
    every aligned word against the audio the viewer hears.

    `veryfast`/crf 10 rather than `slow`/crf 16: this file is a THROWAWAY the
    renderer decodes and re-encodes moments later, so nothing about it matters
    except that it not lose what the final encode would have kept -- and a
    faster preset buys that back with bits, which cost disk here and nothing
    else. Measured against a LOSSLESS cut of the same 27.5s 1080p window:

        slow     crf 16    71.0s CPU    6.4 MB    50.14 dB
        veryfast crf 14    20.5s CPU    7.4 MB    49.46 dB
        veryfast crf 10    25.1s CPU   14.8 MB    50.39 dB

    so crf 10 is -65% CPU and BETTER than what it replaces. Do not read file
    size as fidelity across presets: crf 14 is the larger file of the first
    two and the worse picture.

    `thumb=True` is the --verify-only cut: the same frames and the same AAC
    encode, but the picture 32px wide. The block reads the window's duration
    and silences, never a pixel -- yet the duration IS the video's frame
    timing (26.19s against the audio's 26.14s on hujurat-4-5), and it sets
    the last card's end, so an audio-only cut would print a different block.

    A source above FPS is cut at FPS, both ways alike: the graphs drop the
    surplus, so carrying it buys only encode and decode. The `fps` filter
    picks each frame by its time, as the graphs do; `-r` runs a 60fps cut's
    picture 50ms late against its audio (ffmpeg 9.1).

    Both cuts are cached under TRIM_CACHE and the cached path is returned:
    the encode is deterministic, so a re-render or a re-check
    of a reel whose window has not moved copies nothing and encodes nothing.
    The key is everything that decides the bytes -- the source's path, size
    and mtime, the ffmpeg binary's, and the whole argv (which is what keeps
    the proxy and the full cut apart) -- so an edited source, a moved window,
    a changed setting or an upgraded ffmpeg misses."""
    src = os.path.abspath(path)
    cmd = [FFMPEG, "-y", "-v", "error", "-ss", "%.3f" % start]
    if end is not None:
        cmd += ["-to", "%.3f" % end]
    cmd += ["-i", src, "-c:v", "libx264", "-pix_fmt", "yuv420p"]
    info = get_video_info(src)
    vf = ["fps=%d" % FPS] if info["fps"] > FPS else []
    if thumb:
        cmd += ["-vf", ",".join(vf + ["scale=32:-2"]), "-preset", "ultrafast"]
    else:
        cmd += ["-preset", "veryfast", "-crf", "10"]
        # render_gpu reads left siting only. Both sides are named: before 9.1,
        # ffmpeg's scale ignores the frame's own.
        if info["chroma"] not in ("left", "unspecified"):
            vf.append("scale=in_chroma_loc=%s:out_chroma_loc=left"
                      % info["chroma"])
        if vf:
            cmd += ["-vf", ",".join(vf)]
    cmd += ["-c:a", "aac", "-b:a", "192k"]
    key = [(p, os.stat(p).st_size, os.stat(p).st_mtime_ns)
           for p in (src, shutil.which(FFMPEG) or FFMPEG)] + cmd
    cached = os.path.join(TRIM_CACHE, "trim_%s.mp4" % hashlib.sha256(
        repr(key).encode()).hexdigest()[:16])
    if not os.path.exists(cached):
        os.makedirs(TRIM_CACHE, exist_ok=True)
        with part_file(cached) as part:
            run(cmd + [part])
    return cached


def extract_audio(src, out_wav):
    run([FFMPEG, "-y", "-i", src, "-ar", "16000", "-ac", "1", "-vn", out_wav])


# ---------- whisper words -> mushaf word timings ----------------------------

def transcript_covers(data, t0, t1):
    """Whether transcript `data` heard all of [t0, t1], t1 None for the
    source's end. transcribe.py --window stamps what it heard as `window`;
    a transcript of the whole source has no stamp."""
    h0, h1 = data.get("window") or (0.0, None)
    return h0 <= t0 and (h1 is None or (t1 is not None and t1 <= h1))


def load_transcript(path, t0, t1):
    """whisper.json, refused unless it heard all of the reel's window: a word
    or a restart it did not hear would read as one never spoken."""
    data = json.load(open(path, encoding="utf-8"))
    if not transcript_covers(data, t0, t1):
        raise SystemExit(
            "%s heard only %s of the source and this reel is %s -- run "
            "python3 pipeline/transcribe.py %s%s"
            % (path, format_window(data["window"]), format_window((t0, t1)),
               os.path.dirname(path),
               "" if t1 is None else " --window %.2f-%.2f" % (t0, t1)))
    return data


def load_whisper_window(whisper_path, t0, t1):
    """The transcript's words inside [t0, t1), times shifted to window-relative.

    whisper.json covers the source, or its `window` stamp; a reel covers its
    `trim`.
    Words straddling an edge are kept and clamped -- dropping them would
    orphan the first or last caption word."""
    data = load_transcript(whisper_path, t0, t1)
    out = []
    for w in data["words"]:
        if w["t1"] <= t0 or (t1 is not None and w["t0"] >= t1):
            continue
        out.append({"w": w["w"],
                    "t0": max(0.0, w["t0"] - t0),
                    "t1": max(0.0, w["t1"] - t0)})
    return out, data.get("backend")


def align_words(ref_words, asr_words):
    """Time each mushaf display word off the Whisper words. -> [{"start","end"}]

    Needleman-Wunsch over the NORMALISED word sequences: the transcript is
    lossy (dropped/invented words, creative hamza spelling), so the mushaf
    text is matched against it rather than trusted from it. Exact normalised
    match scores highest, consonant-skeleton match catches the common ASR
    misspellings, and gaps absorb what the model dropped or hallucinated.
    Unmatched mushaf words get times interpolated between their matched
    neighbours -- every word must carry a time, because groups slice by index.
    """
    rn = [quran.normalize(w) or quran.normalize(w, keep_super_alif=True)
          for w in ref_words]
    an = [quran.normalize(w["w"]) for w in asr_words]
    n, m = len(rn), len(an)
    if m == 0:
        raise ValueError("no whisper words in the reel's window -- wrong trim, "
                         "or transcribe.py has not run")

    GAP = -0.6

    def sim(a, b):
        if not a or not b:
            return -0.4
        if a == b:
            return 2.0
        if quran.skeleton(a) == quran.skeleton(b):
            return 1.0
        return -0.5

    # score + backtrack ('d' diag, 'u' up = skip ref, 'l' left = skip asr)
    prev = [j * GAP for j in range(m + 1)]
    back = []
    for i in range(1, n + 1):
        cur = [i * GAP] + [0.0] * m
        row = [""] * (m + 1)
        for j in range(1, m + 1):
            d = prev[j - 1] + sim(rn[i - 1], an[j - 1])
            u = prev[j] + GAP
            l_ = cur[j - 1] + GAP
            best = max(d, u, l_)
            cur[j] = best
            row[j] = "d" if best == d else ("u" if best == u else "l")
        back.append(row)
        prev = cur

    matches = {}                       # ref index -> asr index
    i, j = n, m
    while i > 0 and j > 0:
        move = back[i - 1][j]
        if move == "d":
            if sim(rn[i - 1], an[j - 1]) > 0:
                matches[i - 1] = j - 1
            i, j = i - 1, j - 1
        elif move == "u":
            i -= 1
        else:
            j -= 1

    stamps = [None] * n
    for ri, ai in matches.items():
        stamps[ri] = {"start": asr_words[ai]["t0"], "end": asr_words[ai]["t1"]}

    # Interpolate the unmatched: spread each hole linearly between the
    # bracketing matched times (window edges at the ends).
    if not matches:
        raise ValueError("alignment matched no words at all -- is the verse "
                         "span right for this window?")
    idx = 0
    while idx < n:
        if stamps[idx] is not None:
            idx += 1
            continue
        lo = idx - 1
        hi = idx
        while hi < n and stamps[hi] is None:
            hi += 1
        t_lo = stamps[lo]["end"] if lo >= 0 else max(
            0.0, stamps[hi]["start"] - 0.5 * (hi - idx + 1))
        t_hi = stamps[hi]["start"] if hi < n else stamps[lo]["end"] + 0.5 * (
            n - idx)
        span = max(0.0, t_hi - t_lo)
        k = hi - idx
        for step in range(k):
            a = t_lo + span * step / k
            b = t_lo + span * (step + 1) / k
            stamps[idx + step] = {"start": a, "end": b}
        idx = hi

    # Monotonic guarantee: a skeleton mismatch can land a match slightly out
    # of order; downstream grouping assumes non-decreasing time.
    _enforce_monotonic(stamps)
    n_matched = len(matches)
    print("      aligned %d/%d mushaf words to the transcript (%d interpolated)"
          % (n_matched, n, n - n_matched))
    return stamps


def _enforce_monotonic(stamps):
    t = 0.0
    for st in stamps:
        st["start"] = max(st["start"], t)
        st["end"] = max(st["end"], st["start"])
        t = st["end"]


def output_meta(surah, a0, a1, reciter):
    """The reel's identity, written into the mp4's own tags by the delivery
    mux (render_common.mux).

    pipeline/publish.py builds a post's caption from these and nothing else,
    so a reel stays publishable with no config beside it, no filename
    convention to honour and no memory of which source it came from."""
    meta = {"title": "%s %d:%d-%d" % (quran.surah_name(surah), surah, a0, a1),
            "comment": "Quran %d:%d-%d" % (surah, a0, a1)}
    if reciter:
        meta["artist"] = reciter
    else:
        print("      no `reciter:` in the config -- publish.py will refuse "
              "this reel until one is set (or passed with --reciter)")
    return meta


def align_path_for(config_path):
    """Where pipeline/align.py writes this reel's forced word timings."""
    return os.path.splitext(os.path.abspath(config_path))[0] + ".align.json"


def require_whisper(cfg):
    """whisper.json is needed only to DISCOVER things -- the verse span, and
    the timings when no forced alignment exists. A config that names its span
    and has been through align.py never reads it."""
    if not os.path.exists(cfg["whisper"]):
        raise SystemExit(
            "%s not found -- run pipeline/transcribe.py on this source first, "
            "or name the span (surah/ayah_start/ayah_end) in the config and "
            "run pipeline/align.py, which needs no transcript"
            % cfg["whisper"])
    return cfg["whisper"]


def trim_window(cfg):
    """The config's `trim:` as (start, end) seconds -- (0.0, None) when it has
    none, and end None for "to the end of the source". Every stage that cuts
    or measures this reel's window reads it through here, so a config that
    spells the end out and one that leaves it open resolve the same way."""
    if not cfg.get("trim"):
        return 0.0, None
    t0, t1 = (list(cfg["trim"]) + [None])[:2]
    return float(t0), None if t1 is None else float(t1)


def format_window(w):
    return "[%.2f, %s]" % (w[0], "end" if w[1] is None else "%.2f" % w[1])


def check_align_window(path, data, window):
    """Refuse an align file measured against a different `trim:`.

    Its word times are RELATIVE to the window align.py cut, so editing `trim:`
    afterwards drifts every caption by the difference with nothing on screen
    to say so. Tolerance is 10ms -- under a frame at 30fps, and both sides are
    written to 2dp.

    A file with no `trim` key predates the stamp: warn and render. Erroring
    would brick every already-aligned config in sources/ over a window that
    was never recorded and so cannot be shown to be wrong, and align.py
    re-aligns such a file anyway, so the gap closes on its own."""
    stored = data.get("trim")
    if stored is None:
        print("      ! %s has no `trim` stamp, so nothing can confirm its word "
              "times were measured against %s. Re-run pipeline/align.py if the "
              "captions drift." % (os.path.basename(path),
                                   format_window(window)))
        return
    try:
        got = [None if v is None else float(v) for v in stored]
        assert len(got) == 2 and got[0] is not None
    except (TypeError, ValueError, AssertionError):
        raise SystemExit("%s: `trim` must be [start, end] seconds (end may be "
                         "null), not %r -- re-run pipeline/align.py"
                         % (path, stored))
    if any((a is None) != (b is None) or
           (a is not None and abs(a - b) > 0.01) for a, b in zip(got, window)):
        drift = window[0] - got[0]
        raise SystemExit(
            "%s was aligned against trim %s but the config now says %s -- its "
            "word times are relative to that window.%s Re-run "
            "pipeline/align.py on this config."
            % (path, format_window(got), format_window(window),
               "" if abs(drift) <= 0.01
               else " Every caption would land %+.2fs off." % drift))


def load_forced_alignment(path, ref_words, window):
    """Per-word timestamps from pipeline/align.py's CTC forced alignment
    (Meta's MMS model, run against the KNOWN mushaf text -- see align.py's
    docstring). Already 1:1 with ref_words, since the aligner places
    exactly one span per known word: no Needleman-Wunsch matching or
    interpolation needed. Falls back to align_words() + whisper.json when
    this file doesn't exist."""
    data = json.load(open(path, encoding="utf-8"))
    check_align_window(path, data, window)
    words = data["words"]
    if len(words) != len(ref_words):
        raise ValueError(
            "%s has %d words but the verse range has %d -- the config's "
            "span changed since align.py ran; re-run pipeline/align.py"
            % (path, len(words), len(ref_words)))
    differ = sum(w.get("w") != r for w, r in zip(words, ref_words))
    if differ:
        raise ValueError(
            "%s does not hold the verse range's words (%d differ or are "
            "missing) -- re-run pipeline/align.py on this config"
            % (path, differ))
    stamps = [{"start": w["t0"], "end": w["t1"]} for w in words]
    _enforce_monotonic(stamps)
    print("      %d/%d mushaf words timed by %s"
          % (len(stamps), len(ref_words), data.get("backend", "?")))
    return stamps


def identify_verse_span(asr_words):
    """Fuzzy-match transcript thirds against the mushaf; return the min/max
    ayah matched. Reliable for short windows (1-4 ayahs) only."""
    text_tokens = [t for w in asr_words for t in quran.tokens(w["w"])]
    if not text_tokens:
        return None
    n_parts = max(1, min(4, len(text_tokens) // 8))
    size = len(text_tokens) // n_parts
    surahs, ayahs = {}, []
    for k in range(n_parts):
        part = text_tokens[k * size:(k + 1) * size if k < n_parts - 1 else None]
        hits = quran.search(part, top=1)
        if hits:
            s, a, score, _ = hits[0]
            if score < 0.25:
                continue
            surahs[s] = surahs.get(s, 0) + 1
            ayahs.append((s, a))
    if not ayahs:
        return None
    surah = max(surahs, key=surahs.get)
    nums = [a for s, a in ayahs if s == surah]
    return {"surah": surah, "ayah_start": min(nums), "ayah_end": max(nums)}


# ---------- reference text --------------------------------------------------

def fetch_verses(surah, a0, a1):
    """Uthmani Arabic + BOTH English editions per ayah (Saheeh International
    and Mufti Taqi Usmani), from the committed offline files -- never the
    network. Two translations so a card's English can be verified against
    both: one rendering can paraphrase in a way that hides a mis-split."""
    return [{"surah": v["surah"], "ayah": v["ayah"],
             "text_uthmani": quran.nfc(v["ar"]),
             "translation": v["en"], "translation2": v["en2"]}
            for v in quran.range(surah, a0, a1)]


def spoken_words(verses, end_words=None):
    """Flatten to the display-word list, dropping pure annotation tokens (the
    rub-el-hizb etc.) that no one speaks -- keeping them would offset display
    text against the timestamps. `end_words` keeps only that many words of
    the LAST verse, for a recitation that stops mid-ayah (range-checked in
    check_shapes)."""
    words = [w for v in verses for w in quran.display_words(v["text_uthmani"])]
    if end_words is None:
        return words
    last = len(quran.display_words(verses[-1]["text_uthmani"]))
    return words[:len(words) - last + end_words]


def reel_words(verses, cfg):
    """-> (the words in the order recited, each one's index into
    spoken_words). The mushaf holds a restarted phrase once; `recitation`
    lists the words as said, in [first, last] runs, so each utterance of it
    is aligned and captioned on its own. None says the span once."""
    words = spoken_words(verses, cfg["ayah_end_words"])
    if not cfg["recitation"]:
        return words, list(range(len(words)))
    index = []
    for k, (a, b) in enumerate(cfg["recitation"]):
        if b >= len(words):
            raise SystemExit("recitation[%d] = [%d, %d] runs past the span's "
                             "%d words" % (k, a, b, len(words)))
        index.extend(range(a, b + 1))
    missing = sorted(set(range(len(words))) - set(index))
    if missing:
        raise SystemExit("recitation never says word(s) %s of the span"
                         % ", ".join(map(str, missing)))
    return [words[i] for i in index], index


# ---------- caption building ------------------------------------------------

def check_group_total(groups, n_words):
    """n_words must sum to the span's word count exactly, or ValueError --
    catches a bad grouping immediately instead of silently misaligning every
    later caption. check_shapes runs it for a named span, align.py once it
    has identified one, apply_groups on every render."""
    total = sum(g["n_words"] for g in groups)
    if total != n_words:
        raise ValueError(
            "config groups cover %d words but the verse range has %d -- "
            "groups must partition every word exactly once"
            % (total, n_words))


def apply_groups(word_timestamps, words, groups, final_end, word_index):
    """Time config-supplied semantic groups into index-aligned
    (arabic, english) caption lists, after check_group_total. `word_index`
    maps each of `words` to the span (reel_words)."""
    check_group_total(groups, len(word_timestamps))

    arabic, english, i = [], [], 0
    for g in groups:
        j = i + g["n_words"]
        ts = word_timestamps[i:j]
        span = {"start": ts[0]["start"], "end": ts[-1]["end"]}
        arabic.append({**span, "text": " ".join(words[i:j]),
                       "line_split": g.get("line_split"),
                       "last_word": word_index[j - 1]})
        english.append({**span, "text": g.get("english", "")})
        i = j
    return _fill_gaps(arabic, english, final_end)


def auto_group(word_timestamps, words, verses, final_end,
               min_words=3, max_words=7, pause_gap=0.35):
    """Draft fallback: break at pauses within [min_words, max_words], then
    split each verse's translation proportionally. Arabic (VSO) and English
    (SVO) word order don't align 1:1, so the English can drift out of step
    with what's on screen -- use config `groups` for anything final."""
    arabic, current = [], []
    for i, (w, wt) in enumerate(zip(words, word_timestamps)):
        current.append((w, wt))
        last = i == len(word_timestamps) - 1
        pause = (not last
                 and word_timestamps[i + 1]["start"] - wt["end"] > pause_gap)
        if len(current) >= max_words or last or (len(current) >= min_words and pause):
            arabic.append({"start": current[0][1]["start"],
                           "end": current[-1][1]["end"],
                           "text": " ".join(w for w, _ in current),
                           "line_split": None, "last_word": i})
            current = []

    word_verse = [v for v in verses
                  for _ in quran.display_words(v["text_uthmani"])]
    # Card INDICES, not the cards: two cards with equal text and times compare
    # equal, and a value lookup would fill one slot twice and leave the other
    # None.
    by_verse, i = {}, 0
    for k, ph in enumerate(arabic):
        v = word_verse[i] if i < len(word_verse) else verses[-1]
        by_verse.setdefault((v["surah"], v["ayah"]), []).append(k)
        i += len(ph["text"].split())

    english = [None] * len(arabic)
    for v in verses:
        group = by_verse.get((v["surah"], v["ayah"]), [])
        for k, chunk in zip(group, _split_ratio(v["translation"], len(group))):
            english[k] = {**arabic[k], "text": chunk}
    return _fill_gaps(arabic, english, final_end)


def _split_ratio(text, n):
    """Split into n roughly-equal word chunks, preferring a nearby
    comma/semicolon over the exact proportional boundary."""
    words = text.split()
    if n <= 1:
        return [text]
    if len(words) <= n:
        return words + [""] * (n - len(words))
    per, chunks, start = len(words) / n, [], 0
    for k in range(1, n):
        target = round(per * k)
        best = next((c for off in range(4) for c in (target + off, target - off)
                     if 0 < c < len(words) and words[c - 1].endswith((",", ";"))),
                    target)
        best = max(start + 1, min(best, len(words) - (n - len(chunks) - 1)))
        chunks.append(" ".join(words[start:best]))
        start = best
    chunks.append(" ".join(words[start:]))
    return chunks


def _fill_gaps(arabic, english, final_end):
    """Extend each caption's end toward the next one's start so text stays on
    screen through breath pauses -- but cap the hold at MAX_HOLD seconds past
    the caption's own spoken end. A pause longer than that is a deliberate
    rest, so the caption drops and the frame goes clean until the reciter
    resumes. Display timing only; the audio is never touched."""
    for i in range(len(arabic)):
        nxt = arabic[i + 1]["start"] if i + 1 < len(arabic) else final_end
        end = min(max(nxt, arabic[i]["end"]), arabic[i]["end"] + MAX_HOLD)
        arabic[i]["end"] = english[i]["end"] = end
    return arabic, english


# ---------- silences --------------------------------------------------------

def measure_noise_floor(wav_path, margin_db=12.0):
    """Silence threshold in dBFS, derived from the clip's own mean volume.

    A FIXED threshold cannot work here: recitation clips are mastered at
    wildly different levels, and a hardcoded -32 dB once classified nearly an
    entire recitation as "silence". Sitting the threshold `margin_db` BELOW
    the clip's own mean separates true rests from quiet passages regardless
    of mastering level."""
    proc = subprocess.run([FFMPEG, "-v", "info", "-i", wav_path, "-af",
                           "volumedetect", "-f", "null", "-"],
                          capture_output=True, text=True)
    m = re.search(r"mean_volume:\s*(-?[\d.]+) dB", proc.stderr)
    return (float(m.group(1)) - margin_db) if m else -45.0


def detect_silences(wav_path, min_len=MAX_HOLD, noise_db=None):
    """Silence windows as [(start, end), ...] via ffmpeg silencedetect; only
    runs of at least `min_len` are returned.

    Needed because alignment can stretch a word's end across a long rest --
    the aligner has no notion of "the reciter stopped here". Measured silence
    is the ground truth for where recitation actually stops."""
    if noise_db is None:
        noise_db = measure_noise_floor(wav_path)
    proc = subprocess.run([FFMPEG, "-v", "info", "-i", wav_path, "-af",
                           "silencedetect=noise=%.1fdB:d=%s" % (noise_db, min_len),
                           "-f", "null", "-"],
                          capture_output=True, text=True)
    spans, start = [], None
    for m in re.finditer(r"silence_(start|end): (-?[\d.]+)", proc.stderr):
        kind, val = m.group(1), float(m.group(2))
        if kind == "start":
            start = val
        elif start is not None:
            spans.append((start, val))
            start = None
    if start is not None:      # silence running to EOF emits no silence_end
        spans.append((start, None))
    return spans


def clip_to_speech(arabic, english, silences):
    """Pull any caption end back to the start of a long silence it runs into.
    TRAILING silence (end None, running to EOF) is skipped: the last caption
    stays up through the natural tail rather than vanishing the instant the
    final word decays.

    run_config re-runs _fill_gaps after this on purpose: what is corrected is
    where the SPEECH ends, and the hold is then measured from there -- a
    clipped caption still holds up to MAX_HOLD into the rest, like every other
    caption, and the frame goes clean for whatever of the rest is left."""
    for cap_a, cap_e in zip(arabic, english):
        for s_start, s_end in silences:
            if s_end is not None and cap_a["start"] < s_start < cap_a["end"]:
                cap_a["end"] = cap_e["end"] = s_start
    return arabic, english


# ---------- corrections -----------------------------------------------------

def suppress_windows(arabic, english, windows):
    """Drop captions overlapping any [start, end] window, trimming partial
    overlaps. For stretches the automatic pause logic cannot detect -- a
    teaching aside, an interruption, audio that shouldn't be captioned."""
    if not windows:
        return arabic, english
    keep_a, keep_e = [], []
    for cap_a, cap_e in zip(arabic, english):
        start, end = cap_a["start"], cap_a["end"]
        for w_start, w_end in windows:
            if start >= w_start and end <= w_end:
                start = end = None
                break
            if w_start <= start < w_end:      # overlaps the window's head
                start = w_end
            elif w_start < end <= w_end:      # overlaps its tail
                end = w_start
            elif start < w_start and end > w_end:
                end = w_start                 # spans it: keep the leading part
        if start is None or end is None or end - start < 0.2:
            continue
        cap_a["start"], cap_a["end"] = start, end
        cap_e["start"], cap_e["end"] = start, end
        keep_a.append(cap_a)
        keep_e.append(cap_e)
    return keep_a, keep_e


def apply_nudges(arabic, english, nudges):
    """Shift individual captions' start/end by a signed delta, in seconds.

    Applied LAST, after gap filling, silence clipping and suppression, so
    nothing downstream can undo the hand correction. The canonical case:
    the reciter REPEATS a phrase, the aligner timed only one utterance, and
    the caption's start is pulled back to cover both. An overlap created by a
    nudge is resolved by moving the neighbour's edge, never by letting two
    cards share frames."""
    for nd in nudges:
        i = nd["group"]
        if not 0 <= i < len(arabic):
            raise ValueError("nudge group index %d out of range (0-%d)"
                             % (i, len(arabic) - 1))
        for key in ("start", "end"):
            if key not in nd:
                continue
            for track in (arabic, english):
                track[i][key] = max(0.0, track[i][key] + float(nd[key]))
        if arabic[i]["start"] >= arabic[i]["end"]:
            raise ValueError("nudge on group %d inverted its window "
                             "(%.2f >= %.2f)"
                             % (i, arabic[i]["start"], arabic[i]["end"]))
        if i and arabic[i - 1]["end"] > arabic[i]["start"]:
            for track in (arabic, english):
                track[i - 1]["end"] = arabic[i]["start"]
        if i + 1 < len(arabic) and arabic[i]["end"] > arabic[i + 1]["start"]:
            for track in (arabic, english):
                track[i + 1]["start"] = arabic[i]["end"]
    return arabic, english


# ---------- verse numbers ---------------------------------------------------

# Bare Arabic-Indic digits: both shipped faces' shaping rules draw the ayah
# ornament around them on their own. A face that does not would need a U+06DD
# ARABIC END OF AYAH prefix, and one that does renders two concentric rings if
# given it, so a new face is measured before it goes in ARABIC_FONT_NAMES.
# Escapes, not literals -- invariant 1: no Arabic is retyped in source.
_ARABIC_DIGITS = str.maketrans(
    "0123456789",
    "\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669")


def verse_end_marker(ayah_num):
    return str(ayah_num).translate(_ARABIC_DIGITS)


def append_verse_numbers(arabic, verses):
    """Append each ayah's verse-number ornament to the caption that ends that
    ayah, matching printed Qur'an convention. Display text only, after
    alignment -- the ornament is never spoken. Keyed on each card's own
    `last_word`, so a suppressed card cannot shift the ones after it."""
    ends, seen = {}, 0
    for v in verses:
        seen += len(quran.display_words(v["text_uthmani"]))
        ends[seen - 1] = v["ayah"]
    for cap in arabic:
        if cap["last_word"] in ends:
            cap["text"] = "%s %s" % (cap["text"],
                                     verse_end_marker(ends[cap["last_word"]]))
    return arabic


# ---------- verification report ---------------------------------------------

def print_verification(arabic, english, verses):
    """The card-by-card cross-check block: every card's Arabic beside its
    authored English, then each verse's TWO reference translations (Saheeh
    International and Mufti Taqi Usmani).

    This is what the operator (or the agent driving the pipeline) reads to
    verify that every frame's English matches its Arabic: a card's English
    must cover the same clause as its Arabic words, judged against BOTH
    editions -- where the two agree on clause order, a card whose English
    contradicts them is mis-split. The script can slice and time; only a
    reader can judge meaning, so the material is put in front of one."""
    print("      --- verify each card's English against its Arabic ---")
    for i, (a, e) in enumerate(zip(arabic, english)):
        print("      card %d [%6.2f-%6.2f]  %s" % (i + 1, a["start"], a["end"],
                                                   a["text"]))
        if e["text"]:
            print("             en: %s" % e["text"])
    print("      --- reference translations, per verse ---")
    for v in verses:
        print("      %d:%d [sahih] %s" % (v["surah"], v["ayah"],
                                          v["translation"]))
        if v.get("translation2"):
            print("      %d:%d [taqi ] %s" % (v["surah"], v["ayah"],
                                              v["translation2"]))


# ---------- orchestration ---------------------------------------------------

def load_config(path):
    # Imported here, not at the top: publish.py and letterbox.py import this
    # module for FFMPEG/FFPROBE and run under a bare python3.
    try:
        import yaml
    except ImportError:
        sys.exit("PyYAML not available -- run install.py, which builds "
                 "tools/render-venv")
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    if not isinstance(raw, dict):
        raise SystemExit("config %s is not a YAML mapping" % path)
    unknown = sorted(set(raw) - set(DEFAULTS))
    if unknown:
        raise SystemExit("unknown config key(s) in %s: %s -- a typo'd key "
                         "would be silently ignored otherwise"
                         % (path, ", ".join(unknown)))
    cfg = {**DEFAULTS, **raw}
    if cfg["style"] not in ("vertical", "horizontal", "bars"):
        raise SystemExit(
            "style must be `vertical` (1080x1920), `horizontal` (1920x1080) or "
            "`bars` (1920x1080), not %r." % cfg["style"])
    if cfg["face_bottom"] is not None and cfg["style"] != "vertical":
        raise SystemExit("`face_bottom` places the block below the reciter's "
                         "chin and is a `vertical` key; this config is `%s`, "
                         "where the column is placed with `x_offset`."
                         % cfg["style"])
    check_shapes(cfg, path)
    if cfg["verse_numbers"] is None:
        cfg["verse_numbers"] = cfg["style"] != "bars"
    return cfg


def _num(v):
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v))


def check_shapes(cfg, path):
    """The value shapes the stages index into, refused here by name rather
    than as a bare KeyError / ValueError minutes into a render -- or after
    trim_media has already paid for the re-encode."""
    def bad(msg):
        raise SystemExit("%s: %s" % (path, msg))

    for key, known in (("arabic_font", ARABIC_FONT_NAMES),
                       ("english_font", ENGLISH_FONT_NAMES)):
        if cfg[key] not in known:
            bad("%s must be one of %s, not %r"
                % (key, " | ".join(known), cfg[key]))
    trim = cfg["trim"]
    if trim is not None:
        if (not isinstance(trim, list) or not 1 <= len(trim) <= 2
                or not _num(trim[0])
                or (len(trim) == 2 and trim[1] is not None
                    and not (_num(trim[1]) and trim[1] > trim[0]))):
            bad("trim must be [start, end] seconds with end > start (end may "
                "be null for the end of the source), not %r" % (trim,))
    crop = cfg["crop"]
    if crop is not None:
        if (not isinstance(crop, dict) or set(crop) != {"x", "y", "w", "h"}
                or not all(_num(v) for v in crop.values())
                or crop["w"] <= 0 or crop["h"] <= 0):
            bad("crop must be {x, y, w, h} in source pixels, w and h > 0, "
                "not %r" % (crop,))
    if cfg["bar_color"] is not None and not re.fullmatch(
            r"#?[0-9A-Fa-f]{6}", str(cfg["bar_color"])):
        bad("bar_color must be \"#RRGGBB\", not %r" % cfg["bar_color"])
    if not isinstance(cfg["backing"], bool):
        bad("backing must be true or false, not %r" % (cfg["backing"],))
    if not (_num(cfg["caption_transition"]) and cfg["caption_transition"] > 0):
        bad("caption_transition must be seconds > 0, not %r"
            % (cfg["caption_transition"],))
    if not (_num(cfg["caption_lead"]) and cfg["caption_lead"] >= 0):
        bad("caption_lead must be seconds >= 0, not %r"
            % (cfg["caption_lead"],))
    if not (_num(cfg["signature_scale"]) and cfg["signature_scale"] > 0):
        bad("signature_scale must be a number > 0, not %r"
            % (cfg["signature_scale"],))
    n = cfg["ayah_end_words"]
    if n is not None:
        s, a1 = cfg["surah"], cfg["ayah_end"]
        if s is None or a1 is None:
            bad("ayah_end_words counts words of ayah_end, so surah and "
                "ayah_end must be set beside it")
        last = len(spoken_words(fetch_verses(s, a1, a1)))
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= last:
            bad("ayah_end_words must be 1..%d for %s:%s, not %r"
                % (last, s, a1, n))
    rec = cfg["recitation"]
    if rec is not None and (not isinstance(rec, list) or not rec or not all(
            isinstance(r, list) and len(r) == 2
            and all(isinstance(v, int) and not isinstance(v, bool) for v in r)
            and 0 <= r[0] <= r[1] for r in rec)):
        bad("recitation must be a list of [first, last] 0-based word "
            "indices with first <= last, not %r" % (rec,))
    if rec and not cfg["groups"]:
        bad("recitation needs groups: automatic grouping says the span once")
    for key in ("groups", "nudge", "suppress"):
        if cfg[key] is not None and not isinstance(cfg[key], list):
            bad("%s must be a list, not %r" % (key, cfg[key]))
    for i, g in enumerate(cfg["groups"] or []):
        if not isinstance(g, dict):
            bad("groups[%d] must be a mapping, not %r" % (i, g))
        unknown = sorted(set(g) - {"n_words", "english", "line_split"})
        if unknown:
            bad("groups[%d]: unknown key(s) %s (known: n_words english "
                "line_split)" % (i, ", ".join(map(str, unknown))))
        n = g.get("n_words")
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            bad("groups[%d] needs n_words, a positive integer (got %r)"
                % (i, n))
        if "english" in g and not isinstance(g["english"], str):
            bad("groups[%d].english must be a string" % i)
        ls = g.get("line_split")
        if ls is not None and (not isinstance(ls, int) or isinstance(ls, bool)
                               or not 1 <= ls < n):
            bad("groups[%d].line_split is the word count on line 1: %s "
                "(got %r)" % (i, "1..%d for a %d-word card" % (n - 1, n)
                              if n > 1 else "a 1-word card cannot split", ls))
    if cfg["groups"] and cfg["surah"] is not None:
        check_group_total(cfg["groups"], len(reel_words(
            fetch_verses(*resolve_span(cfg, [])), cfg)[0]))
    if rec:
        # A run ends where he stopped: a card across it would show both
        # sides of the restart at once.
        card_ends = set(itertools.accumulate(
            g["n_words"] for g in cfg["groups"]))
        crossed = [k for k, end in enumerate(itertools.accumulate(
            b - a + 1 for a, b in rec)) if end not in card_ends]
        if crossed:
            bad("a card runs across the stop after recitation run(s) %s: "
                "end a group where each run ends"
                % ", ".join(map(str, crossed)))
    for i, nd in enumerate(cfg["nudge"] or []):
        if not isinstance(nd, dict):
            bad("nudge[%d] must be a mapping, not %r" % (i, nd))
        unknown = sorted(set(nd) - {"group", "start", "end"})
        if unknown:
            bad("nudge[%d]: unknown key(s) %s (known: group start end)"
                % (i, ", ".join(map(str, unknown))))
        if not isinstance(nd.get("group"), int) or isinstance(nd["group"],
                                                              bool):
            bad("nudge[%d] needs group, the card's 0-based index" % i)
        if not all(_num(nd[k]) for k in ("start", "end") if k in nd):
            bad("nudge[%d]: start/end are signed seconds" % i)
    for i, w in enumerate(cfg["suppress"] or []):
        if (not isinstance(w, list) or len(w) != 2
                or not all(_num(v) for v in w) or w[1] <= w[0]):
            bad("suppress[%d] must be [start, end] seconds, end > start, not "
                "%r" % (i, w))


def resolve_paths(cfg, config_path, output_override=None):
    src_dir = os.path.dirname(os.path.abspath(config_path))
    stem = os.path.splitext(os.path.basename(config_path))[0]

    if not cfg["input"]:
        for name in SOURCE_NAMES:
            p = os.path.join(src_dir, name)
            if os.path.exists(p):
                cfg["input"] = p
                break
        if not cfg["input"]:
            raise SystemExit("no `input` in config and no source.* in %s"
                             % src_dir)
    elif not os.path.isabs(cfg["input"]):
        cfg["input"] = os.path.join(src_dir, cfg["input"])

    if not cfg["whisper"]:
        cfg["whisper"] = os.path.join(src_dir, "whisper.json")
    elif not os.path.isabs(cfg["whisper"]):
        cfg["whisper"] = os.path.join(src_dir, cfg["whisper"])

    cfg["output"] = os.path.abspath(
        output_override or cfg["output"]
        or os.path.join(ROOT, "reels", stem + ".mp4"))
    cfg["tmp_dir"] = os.path.join(tempfile.gettempdir(), "quran-pipeline",
                                  stem)
    return cfg


def resolve_span(cfg, asr_words):
    """-> (surah, ayah_start, ayah_end): the config's span, or -- with no
    `surah:` -- the one identified off `asr_words` (the window's Whisper
    words). An omitted ayah_start is 1 and an omitted ayah_end is the start."""
    if cfg["surah"] is None:
        span = identify_verse_span(asr_words)
        if span is None:
            raise SystemExit("could not auto-identify the verse span; set "
                             "surah/ayah_start/ayah_end in the config")
        return span["surah"], span["ayah_start"], span["ayah_end"]
    a0 = int(cfg["ayah_start"] if cfg["ayah_start"] is not None else 1)
    a1 = int(cfg["ayah_end"] if cfg["ayah_end"] is not None else a0)
    return int(cfg["surah"]), a0, a1


def run_config(config_path, output_override=None, vertical=False,
               verify_only=False):
    cfg = load_config(config_path)
    cfg = resolve_paths(cfg, config_path, output_override)
    if not verify_only:
        import render_common
        render_common.require_gpu()
    tmp = cfg["tmp_dir"]
    os.makedirs(tmp, exist_ok=True)
    os.makedirs(os.path.dirname(cfg["output"]), exist_ok=True)

    print("[1/6] Reading source...")
    source = cfg["input"]
    info = get_video_info(source)
    if not info["width"]:
        raise SystemExit("%s has no video stream -- every style renders over "
                         "footage" % os.path.basename(cfg["input"]))
    window = trim_window(cfg)
    t0w = window[0]
    # Cut even with no `trim:` (0 to the end): tools/render_gpu decodes with
    # AVFoundation, which reads no MKV/WebM and on an M1 no AV1 or VP9.
    print("      %s%s"
          % ("trimming to %s-%ss" % (window[0], "end" if window[1] is None
                                     else window[1])
             if cfg.get("trim") else "re-encoding the whole source",
             " (32px proxy)" if verify_only else ""))
    source = trim_media(source, window[0], window[1], thumb=verify_only)
    info = {**get_video_info(source),
            **({"width": info["width"], "height": info["height"]}
               if verify_only else {})}
    print("      %sx%s, %.1fs" % (info["width"], info["height"],
                                  info["duration"]))

    align_path = align_path_for(config_path)
    forced = os.path.exists(align_path)
    asr_words = []
    if forced and cfg["surah"] is not None:
        print("[2/6] Word timings from %s" % os.path.basename(align_path))
    else:
        print("[2/6] Loading whisper words...")
        asr_words, asr_backend = load_whisper_window(
            require_whisper(cfg), t0w,
            t0w + info["duration"] if cfg.get("trim") else None)
        print("      %d words in window (backend %s)"
              % (len(asr_words), asr_backend))

    if cfg["surah"] is None:
        print("[3/6] Identifying verse span from the transcript...")
    surah, a0, a1 = resolve_span(cfg, asr_words)
    print(("      detected %s %d:%d-%d" if cfg["surah"] is None
           else "[3/6] Verse span from config: %s %d:%d-%d")
          % (quran.surah_name(surah), surah, a0, a1))

    verses = fetch_verses(surah, a0, a1)
    words, word_index = reel_words(verses, cfg)
    if cfg["recitation"]:
        print("      recitation: %d runs, %d words said"
              % (len(cfg["recitation"]), len(words)))

    if forced:
        print("[4/6] Using forced alignment (pipeline/align.py)...")
        stamps = load_forced_alignment(align_path, words, window)
    else:
        print("[4/6] Aligning %d mushaf words..." % len(words))
        stamps = align_words(words, asr_words)

    print("[5/6] Building captions...")
    if cfg.get("groups"):
        print("      %d config groups" % len(cfg["groups"]))
        arabic, english = apply_groups(stamps, words, cfg["groups"],
                                       info["duration"], word_index)
    else:
        print("      no groups in config -- automatic grouping (draft quality)")
        arabic, english = auto_group(stamps, words, verses, info["duration"])

    wav = os.path.join(tmp, "audio.wav")
    extract_audio(source, wav)
    silences = detect_silences(wav)
    if silences:
        print("      %d long pause(s) >= %ss: %s"
              % (len(silences), MAX_HOLD,
                 ", ".join("%.1f-%.1fs" % (a, b) if b else "%.1fs-end" % a
                           for a, b in silences)))
        arabic, english = _fill_gaps(
            *clip_to_speech(arabic, english, silences), info["duration"])
    if cfg["suppress"]:
        before = len(arabic)
        arabic, english = suppress_windows(arabic, english, cfg["suppress"])
        print("      suppressed %s -> %d caption(s) dropped"
              % (cfg["suppress"], before - len(arabic)))
    if cfg["nudge"]:
        arabic, english = apply_nudges(arabic, english, cfg["nudge"])
        print("      %d caption nudge(s) applied" % len(cfg["nudge"]))
    if cfg["verse_numbers"]:
        arabic = append_verse_numbers(arabic, verses)
    gaps = sum(1 for i in range(len(arabic) - 1)
               if arabic[i + 1]["start"] - arabic[i]["end"] > 0.05)
    print("      %d captions, %d pause gap(s) left clean" % (len(arabic), gaps))
    print_verification(arabic, english, verses)

    result = {"surah": surah, "ayah_start": a0, "ayah_end": a1,
              "captions": len(arabic), "output": None,
              "style": cfg["style"], "signature": cfg["signature"]}
    if verify_only:
        print("      --verify-only: stopping before the render")
        return result

    plan = {"cfg": cfg, "src": source, "info": info,
            "arabic": arabic, "english": english,
            "tmp": tmp, "out": cfg["output"], "portrait": vertical,
            "meta": output_meta(surah, a0, a1, cfg["reciter"])}

    print("[6/6] Rendering (%s style)..." % cfg["style"])
    if cfg["style"] == "bars":
        import render_bars
        render_bars.render(plan)
    else:
        import render_text
        render_text.render(plan)
    print("Done: %s" % cfg["output"])
    result["output"] = cfg["output"]
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="render a reel from a per-reel YAML config")
    ap.add_argument("config", nargs="?", help="sources/<id>/<reel>.yaml")
    ap.add_argument("-o", "--output", help="override the output path")
    ap.add_argument("--print-schema", action="store_true")
    ap.add_argument("--vertical", action="store_true",
                    help="deliver 1080x1920: the letterbox is folded into "
                         "the render's own encode")
    ap.add_argument("--verify-only", action="store_true",
                    help="stop after the verification block; nothing rendered")
    # These runs are long and normally watched: line-buffer so progress reaches
    # a pipe or a log as it happens, not all at once at exit.
    sys.stdout.reconfigure(line_buffering=True)
    a = ap.parse_args(argv)
    if a.print_schema:
        print(config_schema())
        return 0
    if not a.config:
        ap.error("config path required (or --print-schema)")
    result = run_config(a.config, a.output, a.vertical, a.verify_only)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    use_venv("render")
    sys.exit(main())
