"""pipeline/transcribe.py -- word-level Whisper over a source folder.

    python3 pipeline/transcribe.py sources/<id>      (or just the bare <id>)
    python3 pipeline/transcribe.py sources/<id> --force
    python3 pipeline/transcribe.py sources/<id> --window 25:00-26:10

Reads sources/<id>/source.mp4 and writes, next to it:

    whisper.json    {"words": [{"w","t0","t1","p"}...], "segments": [...],
                     "backend": ..., "model": ...}
    whisper.srt     the segments as a human-readable SRT

--window hears only that stretch of a long source, for a reel whose place is
already known. whisper.json then carries `"window": [t0, t1]`, and align.py and
generate.py refuse a reel outside it. A window can miss a restart, as the whole
source can: listen for one, and name it with `recitation:`.

Skips work when whisper.json already exists (--force re-runs). The backend is
chosen per machine, from .env:

    QC_ASR_BACKEND   mlx (Apple silicon default) | faster (everywhere else)
    QC_ASR_MODEL     hub id or an absolute path to downloaded weights
    QC_ASR_PYTHON    interpreter that can import the backend
                     (default: tools/asr-venv's python, else this python)

Both backends load the same large-v3-turbo weights; only the runtime differs.
They do NOT emit identical word boundaries, so switching backends re-times
everything cut from this transcript -- whisper.json records which backend
wrote it for exactly that reason.

The backend runs as a SUBPROCESS against its own interpreter: whisper's
dependency tree must never land in the interpreter whose Pillow carries the
RAQM build that shapes Arabic (generate.py's), and the process boundary is
what keeps those dependency sets apart.
"""
import argparse
import json
import os
import platform
import subprocess
import sys
import tempfile

import generate  # stdlib + quran.py only at import: safe under any python3
from generate import envvar  # the one .env reader

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCES = os.path.join(ROOT, "sources")

# Per-backend default model -- the same acoustic weights, two runtimes.
MODELS = {
    "mlx": "mlx-community/whisper-large-v3-turbo",
    "faster": "deepdml/faster-whisper-large-v3-turbo-ct2",
}
MODULES = {"mlx": "mlx_whisper", "faster": "faster_whisper"}

# Seconds heard each side of --window: over ten stretches, 97% of the whole
# transcript's words came out the same with 5, and 92% with 0.
WINDOW_PAD = 5.0

# Each snippet prints nothing and writes the contract dict to argv[2]. Kept as
# source strings (not importable modules) so they run under an interpreter
# that cannot import this package at all.
_SNIPPETS = {
    "mlx": r"""
import json, sys
import mlx_whisper
wav, out, model = sys.argv[1], sys.argv[2], sys.argv[3]
r = mlx_whisper.transcribe(
    wav, path_or_hf_repo=model, language="ar", word_timestamps=True,
    condition_on_previous_text=False, temperature=0.0, verbose=None)
words = []
for seg in r.get("segments", []):
    for w in seg.get("words", []):
        words.append({"w": w["word"].strip(),
                      "t0": float(w["start"]), "t1": float(w["end"]),
                      "p": float(w.get("probability", 0.0))})
json.dump({"words": words, "backend": "mlx", "model": model,
           "segments": [{"t0": s["start"], "t1": s["end"], "text": s["text"]}
                        for s in r.get("segments", [])]},
          open(out, "w"), ensure_ascii=False, indent=1)
""",
    # faster-whisper returns a generator; word timings only exist with
    # word_timestamps=True. beam_size 1 + temperature 0 keeps it as close to
    # the mlx path's greedy decode as the two runtimes allow.
    "faster": r"""
import json, sys
from faster_whisper import WhisperModel
wav, out, model = sys.argv[1], sys.argv[2], sys.argv[3]
m = WhisperModel(model, device="auto", compute_type="default")
segs, _ = m.transcribe(
    wav, language="ar", word_timestamps=True, beam_size=1,
    condition_on_previous_text=False, temperature=0.0)
words, segments = [], []
for s in segs:
    segments.append({"t0": float(s.start), "t1": float(s.end), "text": s.text})
    for w in (s.words or []):
        words.append({"w": w.word.strip(), "t0": float(w.start),
                      "t1": float(w.end), "p": float(getattr(w, "probability", 0.0))})
json.dump({"words": words, "backend": "faster", "model": model,
           "segments": segments}, open(out, "w"), ensure_ascii=False, indent=1)
""",
}


# --- backend selection -----------------------------------------------------

def backend():
    choice = (envvar("QC_ASR_BACKEND")
              or ("mlx" if (platform.system() == "Darwin"
                            and platform.machine() == "arm64") else "faster"))
    choice = choice.lower()
    if choice not in _SNIPPETS:
        raise SystemExit("unknown ASR backend %r (known: %s)"
                         % (choice, ", ".join(sorted(_SNIPPETS))))
    return choice


def model_for(name):
    override = envvar("QC_ASR_MODEL")
    return os.path.expanduser(override) if override else MODELS[name]


# Locate the backend without importing it: mlx-whisper and faster-whisper
# each cost seconds and hundreds of MB to import, and the probe would pay
# that for every candidate before the snippet that transcribes pays it again.
_FIND_SPEC = ("import importlib.util, sys;"
              "sys.exit(0 if importlib.util.find_spec(sys.argv[1]) else 1)")


def _can_import(py, module):
    return subprocess.run([py, "-c", _FIND_SPEC, module],
                          capture_output=True).returncode == 0


def interpreter(name):
    """The interpreter that will run the ASR snippet: QC_ASR_PYTHON, else
    tools/asr-venv, else this python -- whichever can import the backend.
    An environment that already works is never rebuilt."""
    module = MODULES[name]
    candidates = [envvar("QC_ASR_PYTHON"),
                  generate.venv_python("asr"),
                  sys.executable]
    for py in candidates:
        if py and os.path.exists(py) and _can_import(py, module):
            return py
    raise SystemExit("no interpreter can import %s -- run install.py "
                     "(it builds tools/asr-venv)" % module)


# --- transcription ---------------------------------------------------------

def parse_window(spec):
    """'A-B', each end seconds, MM:SS or HH:MM:SS -> (A, B) in seconds."""
    try:
        a, b = (sum(float(x) * 60 ** i
                    for i, x in enumerate(reversed(end.split(":"))))
                for end in spec.split("-"))
        if not 0 <= a < b:
            raise ValueError
    except ValueError:
        raise argparse.ArgumentTypeError(
            "%r is not A-B with A before B, each in seconds, MM:SS or "
            "HH:MM:SS" % spec)
    return a, b


def heard_window(src, window):
    """--window as the (t0, t1) to hear: padded, and t1 None when that reaches
    the source's end. (0.0, None) is the whole source."""
    end = generate.get_video_info(src)["duration"] or float("inf")
    if window[0] >= end:
        raise SystemExit("--window starts at %.2fs and %s ends at %.2fs"
                         % (window[0], src, end))
    t1 = window[1] + WINDOW_PAD
    return max(0.0, window[0] - WINDOW_PAD), None if t1 >= end else t1


def extract_wav(src, wav, t0, t1):
    ffmpeg = envvar("QC_FFMPEG", "ffmpeg")
    cut = ["-ss", "%.3f" % t0] if t0 else []
    cut += [] if t1 is None else ["-to", "%.3f" % t1]
    rc = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                         *cut, "-i", src, "-ar", "16000", "-ac", "1", "-vn",
                         wav]).returncode
    if rc != 0:
        raise SystemExit("could not extract 16k mono audio from %s" % src)


def stamp_window(path, t0, t1):
    """Move a windowed transcript onto the source's clock and record what it
    heard."""
    data = json.load(open(path, encoding="utf-8"))
    if not data["words"]:
        raise SystemExit("no words heard in %s of the source"
                         % generate.format_window((t0, t1)))
    for x in data["words"] + data["segments"]:
        # Rounded, or 1e-13 of noise puts a segment before the trim it opens.
        x["t0"], x["t1"] = round(x["t0"] + t0, 3), round(x["t1"] + t0, 3)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({**data, "window": [t0, t1]}, f, ensure_ascii=False,
                  indent=1)


def srt_time(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return "%02d:%02d:%02d,%03d" % (h, m, s, ms)


def write_srt(data, path):
    with open(path, "w", encoding="utf-8") as f:
        for i, seg in enumerate(data.get("segments", []), start=1):
            f.write("%d\n%s --> %s\n%s\n\n"
                    % (i, srt_time(seg["t0"]), srt_time(seg["t1"]),
                       seg["text"].strip()))


def find_source(folder):
    for name in generate.SOURCE_NAMES:
        p = os.path.join(folder, name)
        if os.path.exists(p):
            return p
    raise SystemExit("no source.* media file in %s -- run fetch.py first, or "
                     "place one there" % folder)


def transcribe(folder, force=False, window=None):
    folder = folder if os.path.isdir(folder) else os.path.join(SOURCES, folder)
    if not os.path.isdir(folder):
        raise SystemExit("no such source folder: %s" % folder)
    out_json = os.path.join(folder, "whisper.json")
    out_srt = os.path.join(folder, "whisper.srt")
    if os.path.exists(out_json) and (window or not force):
        data = json.load(open(out_json, encoding="utf-8"))
        # Minutes of work that serves every reel: losing it takes a deliberate
        # step, not a flag.
        if force and "window" not in data:
            raise SystemExit("%s heard the whole source, which answers any "
                             "window -- move it aside to hear only this one"
                             % out_json)
        if not force and generate.transcript_covers(
                data, *(window or (0.0, None))):
            print("whisper.json exists (%d words, backend %s) -- use --force to "
                  "re-run" % (len(data.get("words", [])), data.get("backend")))
            return out_json
        print("whisper.json heard only %s -- transcribing again"
              % generate.format_window(data["window"]))

    src = find_source(folder)
    t0, t1 = heard_window(src, window) if window else (0.0, None)
    windowed = (t0, t1) != (0.0, None)
    name = backend()
    model = model_for(name)
    py = interpreter(name)
    print("transcribing %s" % os.path.relpath(src, ROOT))
    print("  backend : %s (%s)" % (name, py))
    print("  model   : %s" % model)

    # Only a finished transcript is renamed into place: a crash mid-dump must
    # not leave a partial whisper.json that the exists-check above accepts, and
    # the backend of a killed run must not write into the next run's.
    with tempfile.TemporaryDirectory(prefix="quran-transcribe-") as tmp, \
            generate.part_file(out_json) as part:
        wav = os.path.join(tmp, "audio.wav")
        extract_wav(src, wav, t0, t1)
        p = subprocess.run([py, "-c", _SNIPPETS[name], wav, part, model],
                           stdout=sys.stderr, stderr=sys.stderr)
        if p.returncode != 0:
            raise SystemExit("ASR backend %r failed on %s" % (name, src))
        if windowed:
            stamp_window(part, t0, t1)

    data = json.load(open(out_json, encoding="utf-8"))
    write_srt(data, out_srt)
    print("  %d words, %d segments -> %s + %s"
          % (len(data["words"]), len(data["segments"]),
             os.path.relpath(out_json, ROOT), os.path.relpath(out_srt, ROOT)))
    if windowed:
        print("  ! heard only %s: a window can miss a restart, so listen for "
              "one and name it with `recitation:`"
              % generate.format_window((t0, t1)))
    return out_json


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="word-level Whisper transcript for a source folder")
    ap.add_argument("folder", help="sources/<id> (or the bare <id>)")
    ap.add_argument("--force", action="store_true",
                    help="re-transcribe even if whisper.json exists")
    ap.add_argument("--window", metavar="A-B", type=parse_window,
                    help="hear only this stretch of the source, each end in "
                         "seconds, MM:SS or HH:MM:SS")
    a = ap.parse_args(argv)
    transcribe(a.folder, force=a.force, window=a.window)
    return 0


if __name__ == "__main__":
    sys.exit(main())
