#!/usr/bin/env python3
"""install.py -- set up everything the pipeline needs on this machine.

    python3 install.py            full setup (idempotent; re-run any time)
    python3 install.py --check    report only, install nothing

Standard library only, so it runs on any python3 (`python` on Windows).
What it does, in order:
  1. checks the system tools (ffmpeg, ffprobe, yt-dlp -- as QC_FFMPEG /
     QC_FFPROBE / QC_YT_DLP resolve, like every script); on Windows winget
     installs a missing one. A yt-dlp over 60 days old is a warning
  2. builds tools/render-venv -- PyYAML + a Pillow whose RAQM does Arabic
     shaping (on Windows with MSYS2's FriBiDi; falls back to
     --system-site-packages when the pip wheel's Pillow lacks RAQM but this
     python's has it)
  3. builds tools/asr-venv -- the Whisper backend transcribe.py picks
     (QC_ASR_BACKEND overrides, read from the shell or .env like every
     script reads it)
  4. builds tools/align-venv -- ctc-forced-aligner (torch) for align.py
  5. on macOS, builds tools/render_gpu -- every style's Metal renderer, from
     pipeline/gpu/render_gpu.swift with swiftc (rebuilt when older than the
     source); elsewhere ffmpeg renders
  6. checks the vision API settings pipeline/crop.py uses (optional)
  7. copies .env.example -> .env when absent
  8. prints a doctor-style summary of what resolved and what is missing

The extra venvs exist so whisper's and torch's dependency trees can NEVER
be installed into the interpreter that renders Arabic: without RAQM, every
caption silently renders unjoined. A venv whose interpreter does not start
(its python upgraded away) is rebuilt from scratch.
"""
import argparse
import datetime
import hashlib
import io
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import venv

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "pipeline"))
if "--check" in sys.argv[1:]:
    # Even the configuration reader's import, and every venv's import check,
    # must leave the checkout and the venvs alone.
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
import generate as G  # noqa: E402  (stdlib + quran.py only at import)
import transcribe  # noqa: E402

WINDOWS = os.name == "nt"
RAQM = ("from PIL import features; import sys; "
        "sys.exit(0 if features.check('raqm') else 1)")
# winget package per tool; ffmpeg and ffprobe ship together
WINGET = {"ffmpeg": "Gyan.FFmpeg", "ffprobe": "Gyan.FFmpeg",
          "yt-dlp": "yt-dlp.yt-dlp"}
WINGET_RAN = set()
# Pillow's wheels load FriBiDi at runtime, and Windows has none. MSYS2's
# builds are standalone DLLs (KERNEL32 + the UCRT), signatures checked
# 2026-11-28; a 404 means MSYS2 dropped the release: pin the current one.
FRIBIDI = {
    "AMD64": ("ucrt64/mingw-w64-ucrt-x86_64-fribidi-1.0.18-1-any.pkg.tar.zst",
              "4837d3626349c617aaa2db3d116f9b7ea208b11644f507a6a83eab36bb3ac920"),
    "ARM64": ("clangarm64/"
              "mingw-w64-clang-aarch64-fribidi-1.0.18-1-any.pkg.tar.zst",
              "5050f91ea0874be8da8f25f547ce17182dde67460f991f0526ce7cfab841efe8"),
}
# YouTube breaks old builds within weeks: 2026.07.04 failed every fetch in
# 2026-11, where 2026.11.23 fetched.
YTDLP_MAX_AGE = 60


def runs(py, code):
    """True when `py` exists and runs `code` cleanly."""
    return os.path.exists(py) and subprocess.run(
        [py, "-c", code], capture_output=True).returncode == 0


def output(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True).stdout.strip()


def version(py):
    return output(py, "-c",
                  "import platform; print(platform.python_version())")


def pip(py, *args):
    return subprocess.run([py, "-m", "pip", "-q", "install",
                           *args]).returncode == 0


def mkvenv(name, system_site=False):
    """tools/<name>-venv's interpreter, creating the venv when it has none
    (or afresh over this python's site-packages)."""
    py = G.venv_python(name)
    if runs(py, "") and not system_site:
        return py
    path = os.path.join(ROOT, "tools", name + "-venv")
    print("  creating %s" % os.path.relpath(path, ROOT))
    venv.create(path, clear=True, with_pip=True, symlinks=not WINDOWS,
                system_site_packages=system_site)
    py = G.venv_python(name)
    pip(py, "--upgrade", "pip")
    return py


def winget(pkg):
    """Install `pkg` with winget, once per run."""
    if pkg in WINGET_RAN or not shutil.which("winget"):
        return
    WINGET_RAN.add(pkg)
    print("  winget install %s" % pkg)
    subprocess.run(["winget", "install", "--id", pkg, "--exact", "--silent",
                    "--accept-package-agreements",
                    "--accept-source-agreements"])
    # winget links portable packages here; this process's PATH predates it
    os.environ["PATH"] += os.pathsep + os.path.join(
        os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links")


def ytdlp_age(ytdlp):
    """Days since this yt-dlp's release (its version is the date); 0 when
    the version is no date."""
    try:
        return (datetime.date.today() - datetime.date(
            *map(int, output(ytdlp, "--version").split(".")[:3]))).days
    except (TypeError, ValueError):
        return 0


def fribidi(rpy):
    """Windows: MSYS2's FriBiDi DLL into tools/fribidi, loaded by a .pth at
    every start of the render venv, so Pillow's LoadLibrary("libfribidi-0")
    finds it already loaded. -> None, or why it failed."""
    url, sha = FRIBIDI.get(platform.machine(), (None, None))
    if not url:
        return "no MSYS2 build for %s" % platform.machine()
    if sys.version_info < (3, 14):
        return "unpacking MSYS2's .tar.zst needs Python 3.14+"
    try:
        data = urllib.request.urlopen("https://repo.msys2.org/mingw/" + url,
                                      timeout=60).read()
        if hashlib.sha256(data).hexdigest() != sha:
            return "%s does not match its pinned SHA-256" % url
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:zst") as t:
            dll = t.extractfile(next(
                m for m in t if m.name.endswith("/libfribidi-0.dll"))).read()
    except (OSError, tarfile.TarError, StopIteration) as e:
        return "%s: %r" % (url, e)
    path = os.path.join(ROOT, "tools", "fribidi", "libfribidi-0.dll")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(dll)
    site = output(rpy, "-c",
                  "import sysconfig; print(sysconfig.get_path('purelib'))")
    with open(os.path.join(site, "fribidi.pth"), "w") as f:
        f.write("import ctypes, os; os.path.exists(%r) and ctypes.CDLL(%r)\n"
                % (path, path))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true",
                    help="report only, install nothing")
    a = ap.parse_args()
    install = not a.check
    sys.stdout.reconfigure(line_buffering=True)
    ok, warn, bad = [], [], []

    # -----------------------------------------------------------------------
    print("== system tools")
    ok.append("python3      %s (%s; builds new venvs)"
              % (sys.executable, platform.python_version()))
    ffmpeg = None
    for tool, key in (("ffmpeg", "QC_FFMPEG"), ("ffprobe", "QC_FFPROBE"),
                      ("yt-dlp", "QC_YT_DLP")):
        cmd = G.envvar(key) or tool
        path = shutil.which(cmd)
        if not path and install and WINDOWS and cmd == tool:
            winget(WINGET[tool])
            path = shutil.which(cmd)
        if tool == "ffmpeg":
            ffmpeg = path
        if path:
            ok.append("%-12s %s" % (tool, path))
            age = ytdlp_age(path) if tool == "yt-dlp" else 0
            if age > YTDLP_MAX_AGE:
                warn.append("yt-dlp is %d days old -- YouTube breaks old "
                            "builds and every fetch fails. Upgrade it: "
                            "yt-dlp -U, or your package manager" % age)
            continue
        miss = "not found" if cmd == tool else "%s not found" % cmd
        pkg = "ffmpeg" if tool == "ffprobe" else tool
        fix = ("brew install %s / apt install %s / winget install %s, then "
               "open a new terminal" % (pkg, pkg, WINGET[tool]))
        bad.append("%s: %s -- %s. %s" % (
            tool, miss, "fetch.py needs it for YouTube sources (local files "
            "still work)" if tool == "yt-dlp" else "cutting, probing, audio, "
            "the render and the mux need it", fix))
    # the heat effect needs ffmpeg's perlin source, and the ffmpeg render
    # reads its graph with -/filter_complex: both ffmpeg >= 7.1
    if ffmpeg and " perlin " not in subprocess.run(
            [ffmpeg, "-hide_banner", "-filters"], capture_output=True,
            text=True).stdout:
        bad.append("ffmpeg has no 'perlin' filter (needs ffmpeg >= 7.1) -- "
                   "the bars heat effect fails, and off macOS every render "
                   "does. Upgrade ffmpeg")

    # -----------------------------------------------------------------------
    print("== render venv")
    rpy = G.venv_python("render")
    if install:
        rpy = mkvenv("render")
        runs(rpy, "import yaml") or pip(rpy, "pyyaml")
        runs(rpy, RAQM) or pip(rpy, "--upgrade", "pillow")
        if WINDOWS and not runs(rpy, RAQM):
            why = fribidi(rpy)
            if why:
                print("  FriBiDi: " + why)
        if not runs(rpy, RAQM) and runs(sys.executable, RAQM):
            # the pip wheel's Pillow lacks RAQM but this python's has it:
            # rebuild the venv over its site-packages and keep that Pillow
            print("  pip Pillow lacks RAQM; rebuilding venv with "
                  "--system-site-packages")
            rpy = mkvenv("render", system_site=True)
            pip(rpy, "pyyaml")
    if runs(rpy, RAQM) and runs(rpy, "import yaml"):
        ok.append("render venv  %s (Python %s; Pillow+RAQM, PyYAML)"
                  % (rpy, version(rpy)))
    else:
        bad.append("render venv: %s missing RAQM Pillow or PyYAML -- "
                   "generate.py cannot run. Pillow loads FriBiDi from the "
                   "system: brew install fribidi / apt install libfribidi0; "
                   "on Windows install.py fetches it, with Python 3.14+. See "
                   "INSTALL.md 'Arabic shaping'" % rpy)

    # -----------------------------------------------------------------------
    print("== asr venv")
    backend = transcribe.backend()
    pkg, mod = backend + "-whisper", transcribe.MODULES[backend]
    apy = G.venv_python("asr")
    # Each heavy import costs seconds, so a working venv is imported once and
    # the answer kept; only an install attempt earns a second import.
    asr_ok = runs(apy, "import " + mod)
    if install and not asr_ok:
        apy = mkvenv("asr")
        print("  installing %s (first transcription will also download the "
              "model)" % pkg)
        if backend == "mlx":
            # mlx-whisper lists torch, but only its checkpoint converter
            # imports it, and torch has no Python 3.15 wheel on PyPI (2026-10).
            pip(apy, "--no-deps", pkg) and pip(
                apy, "mlx", "numba", "numpy", "tqdm", "more-itertools",
                "tiktoken", "huggingface_hub", "scipy")
        else:
            pip(apy, pkg)
        asr_ok = runs(apy, "import " + mod)
    if asr_ok:
        ok.append("asr venv     %s (Python %s; %s)"
                  % (apy, version(apy), pkg))
    else:
        bad.append("asr venv: cannot import %s -- transcribe.py cannot run. "
                   "%s -m pip install %s" % (mod, apy, pkg))

    # -----------------------------------------------------------------------
    # CTC forced alignment: torch/transformers, kept out of the render venv
    # for the same reason as whisper's tree.
    print("== align venv")
    fpy = G.venv_python("align")
    # PyPI's "ctc-forced-aligner" is an UNRELATED project (an English-only
    # onnx aligner); Meta's MMS one ships only from GitHub, whose source zip
    # installs with no git. It compiles a C++ extension.
    fpkg = ("https://github.com/MahmoudAshraf97/ctc-forced-aligner/archive/"
            "HEAD.zip")
    fcheck = "import ctc_forced_aligner, yaml"
    align_ok = runs(fpy, fcheck)
    if install and not align_ok:
        fpy = mkvenv("align")
        print("  installing ctc-forced-aligner + torch (first align will "
              "also download the ~1.2GB MMS model)")
        # Python 3.15 wheels are only on the nightly index (2026-10).
        pip(fpy, "torch") or pip(
            fpy, "--pre", "torch", "--index-url",
            "https://download.pytorch.org/whl/nightly/cpu")
        pip(fpy, fpkg, "pyyaml")
        align_ok = runs(fpy, fcheck)
    if align_ok:
        ok.append("align venv   %s (Python %s; ctc-forced-aligner)"
                  % (fpy, version(fpy)))
    else:
        bad.append("align venv: cannot import ctc_forced_aligner -- align.py "
                   "cannot run (generate.py still works off whisper.json). "
                   "It compiles C++: Xcode command line tools / "
                   "build-essential / Microsoft C++ Build Tools. "
                   "%s -m pip install %s pyyaml" % (fpy, fpkg))

    # -----------------------------------------------------------------------
    # Metal + VideoToolbox: macOS only. Elsewhere ffmpeg renders the same
    # graph (render_common.encode), so there is nothing to build.
    if sys.platform == "darwin":
        print("== gpu renderer")
        gsrc = os.path.join(ROOT, "pipeline", "gpu", "render_gpu.swift")
        gbin = os.path.join(ROOT, "tools", "render_gpu")
        swiftc = shutil.which("swiftc")

        def fresh():
            return (os.access(gbin, os.X_OK)
                    and os.path.getmtime(gsrc) <= os.path.getmtime(gbin))
        if install and swiftc and not fresh():
            print("  swiftc -O %s" % os.path.relpath(gsrc, ROOT))
            # the log holds deprecation warnings (AVFoundation calls
            # deprecated on macOS 27, not removed); only an error stops it
            log = os.path.join(ROOT, "tools", "render_gpu.log")
            with open(log, "w") as f:
                failed = subprocess.run([swiftc, "-O", gsrc, "-o", gbin],
                                        stderr=f).returncode
            if failed:
                lines = open(log).read().splitlines()
                for i, ln in enumerate(lines):
                    if "error:" in ln:
                        print("\n".join(lines[i:i + 4]))
                if os.path.exists(gbin):
                    os.remove(gbin)
        if fresh():
            ok.append("gpu render   %s" % gbin)
        elif swiftc:
            bad.append("gpu render: %s missing or older than %s -- every "
                       "render needs it. Re-run install.py" % (gbin, gsrc))
        else:
            bad.append("gpu render: no swiftc (Xcode command line tools: "
                       "xcode-select --install) -- every render on macOS "
                       "needs tools/render_gpu")

    # -----------------------------------------------------------------------
    # The vision API (pipeline/crop.py; optional, authoring only). Nothing at
    # RENDER time consults a model, so this being absent cannot change a pixel.
    model = G.envvar("QC_VISION_MODEL")
    if G.envvar("QC_VISION_API_KEY") and model:
        ok.append("framing      %s (crop.py)" % model)
    else:
        ok.append("framing      QC_VISION_API_KEY/QC_VISION_MODEL unset "
                  "(optional; hand-write crop:/x_offset:)")

    # -----------------------------------------------------------------------
    env, example = (os.path.join(ROOT, n) for n in (".env", ".env.example"))
    if not os.path.exists(env) and os.path.exists(example) and install:
        shutil.copyfile(example, env)
        ok.append(".env         created from .env.example (all keys optional)")
    elif os.path.exists(env):
        ok.append(".env         present")

    # -----------------------------------------------------------------------
    print("\n== summary")
    print("\n".join("  " + s for s in ok))
    if warn:
        print("\n  WARNING:")
        print("\n".join("  ! " + s for s in warn))
    if bad:
        print("\n  MISSING:")
        print("\n".join("  ! " + s for s in bad))
        return 1
    print("\nAll set. Next (python3 is `python` on Windows; each stage "
          "picks its own venv):")
    for line in (
            "fetch.py <youtube-url-or-file>",
            "transcribe.py sources/<id>        # span finder + ibtida' repair",
            "align.py      sources/<id>/<reel>.yaml",
            "crop.py       sources/<id>/<reel>.yaml --write --annotate "
            "/tmp/<reel>-crop.png",
            "generate.py   sources/<id>/<reel>.yaml"):
        print("  python3 pipeline/" + line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
