#!/usr/bin/env python3
"""install.py -- set up everything the pipeline needs on this machine.

    python3 install.py            full setup (idempotent; re-run any time)
    python3 install.py --check    report only, install nothing

Standard library only, so it runs on any python3 (`python` on Windows).
What it does, in order:
  1. checks the system tools (ffmpeg, ffprobe, yt-dlp -- as QC_FFMPEG /
     QC_FFPROBE / QC_YT_DLP resolve, like every script); on Windows winget
     installs a missing one
  2. builds tools/render-venv -- PyYAML + a Pillow whose RAQM does Arabic
     shaping (falls back to --system-site-packages when the pip wheel's
     Pillow lacks RAQM but this python's has it)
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
caption silently renders unjoined. A venv whose interpreter is gone (its
python upgraded away) is rebuilt from scratch.
"""
import argparse
import os
import platform
import shutil
import subprocess
import sys
import venv

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "pipeline"))
# Even the configuration reader's import must leave a fresh checkout alone.
sys.dont_write_bytecode = "--check" in sys.argv[1:]
import generate as G  # noqa: E402  (stdlib + quran.py only at import)
import transcribe  # noqa: E402

WINDOWS = os.name == "nt"
RAQM = ("from PIL import features; import sys; "
        "sys.exit(0 if features.check('raqm') else 1)")
# winget package per tool; ffmpeg and ffprobe ship together
WINGET = {"ffmpeg": "Gyan.FFmpeg", "ffprobe": "Gyan.FFmpeg",
          "yt-dlp": "yt-dlp.yt-dlp"}
WINGET_RAN = set()


def runs(py, code):
    """True when `py` exists and runs `code` cleanly."""
    return os.path.exists(py) and subprocess.run(
        [py, "-c", code], capture_output=True).returncode == 0


def pip(py, *args):
    return subprocess.run([py, "-m", "pip", "-q", "install",
                           *args]).returncode == 0


def mkvenv(name, system_site=False):
    """tools/<name>-venv's interpreter, creating the venv when it has none
    (or afresh over this python's site-packages)."""
    py = G.venv_python(name)
    if os.path.exists(py) and not system_site:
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


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true",
                    help="report only, install nothing")
    a = ap.parse_args()
    install = not a.check
    sys.stdout.reconfigure(line_buffering=True)
    ok, bad = [], []

    # -----------------------------------------------------------------------
    print("== system tools")
    ok.append("python3      %s (%s)" % (sys.executable,
                                        platform.python_version()))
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
        if not runs(rpy, RAQM) and runs(sys.executable, RAQM):
            # the pip wheel's Pillow lacks RAQM but this python's has it:
            # rebuild the venv over its site-packages and keep that Pillow
            print("  pip Pillow lacks RAQM; rebuilding venv with "
                  "--system-site-packages")
            rpy = mkvenv("render", system_site=True)
            pip(rpy, "pyyaml")
    if runs(rpy, RAQM) and runs(rpy, "import yaml"):
        ok.append("render venv  %s (Pillow+RAQM, PyYAML)" % rpy)
    else:
        bad.append("render venv: %s missing RAQM Pillow or PyYAML -- "
                   "generate.py cannot run. Pillow loads FriBiDi from the "
                   "system: brew install fribidi / apt install libfribidi0 / "
                   "Windows: fribidi.dll on the DLL search path. See "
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
        ok.append("asr venv     %s (%s)" % (apy, pkg))
    else:
        bad.append("asr venv: cannot import %s -- transcribe.py cannot run. "
                   "%s -m pip install %s" % (mod, apy, pkg))

    # -----------------------------------------------------------------------
    # CTC forced alignment: torch/transformers, kept out of the render venv
    # for the same reason as whisper's tree.
    print("== align venv")
    fpy = G.venv_python("align")
    # PyPI's "ctc-forced-aligner" is an UNRELATED project (an English-only
    # onnx aligner); Meta's MMS one only ships from git.
    fpkg = "git+https://github.com/MahmoudAshraf97/ctc-forced-aligner.git"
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
        ok.append("align venv   %s (ctc-forced-aligner)" % fpy)
    else:
        bad.append("align venv: cannot import ctc_forced_aligner -- align.py "
                   "cannot run (generate.py still works off whisper.json). "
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
