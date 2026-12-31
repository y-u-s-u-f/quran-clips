# Installing quran-clips

macOS renders on Metal (`tools/render_gpu`). Linux and Windows render the same filtergraphs through ffmpeg into libx264. One script does the whole setup and is safe to re-run:

```sh
python3 install.py            # install everything (./install.sh runs the same)
python3 install.py --check    # report what resolved, change nothing
```

On Windows type `python` (or `py`) for `python3`, here and in every command. The script checks the system tools (the ffmpeg, ffprobe and yt-dlp that `QC_FFMPEG` / `QC_FFPROBE` / `QC_YT_DLP` name when set, as every script resolves them), builds the three Python environments and, on macOS, the GPU renderer, checks the vision API settings, and creates `.env` from the template. `--check` suppresses Python bytecode writes as well as setup operations. A green summary means every pipeline stage can run; anything listed under `MISSING:` names exactly which stage it blocks and the command that fixes it. `WARNING:` lines block nothing yet, such as a yt-dlp over 60 days old, which YouTube soon stops serving. Each venv line names the Python it runs; new venvs take the one running the script.

## 1. System tools

Installed with your package manager. On Windows the script installs a missing ffmpeg or yt-dlp with winget; open a new terminal after it so PATH picks them up.

```sh
# macOS
brew install ffmpeg yt-dlp python3 fribidi
# Debian/Ubuntu
sudo apt install ffmpeg yt-dlp python3-venv libfribidi0
# Windows: Python 3.14+ from python.org; install.py does ffmpeg, yt-dlp and FriBiDi
# A C++ compiler for the aligner: Xcode command line tools / build-essential /
# Microsoft C++ Build Tools
```

| tool | needed by | notes |
|---|---|---|
| `python3` | everything | 3.10+; 3.14+ on Windows, to unpack FriBiDi |
| `ffmpeg` / `ffprobe` | cutting, probing, audio, the mux, the bars bakes; off macOS the render itself | ffmpeg ≥ 7.1: the bars `heat` effect needs its `perlin` source, and the render off macOS reads its graph with `-/filter_complex`. On macOS an older build works with `fx: {heat: false}` in the reel config |
| `yt-dlp` | `fetch.py` for YouTube sources | local files work without it. Keep it current: `yt-dlp -U` or your package manager |
| `swiftc` | macOS only: building `tools/render_gpu`, every style's renderer there | `xcode-select --install`. Linux and Windows need none: ffmpeg renders |

## 2. The three Python environments

`install.py` builds all three. They are deliberately separate — whisper's and torch's dependency trees must never be installed into the interpreter that renders Arabic (see "Arabic shaping" below):

* **`tools/render-venv`** — PyYAML + Pillow with RAQM. Runs `generate.py`, `crop.py` and the two style renderers.
* **`tools/asr-venv`** — the Whisper backend: `mlx-whisper` on Apple silicon, `faster-whisper` (CPU/CUDA) everywhere else, or whichever `QC_ASR_BACKEND` in `.env` names. Runs the transcription subprocess only. `mlx-whisper` installs without its declared torch dependency: only its checkpoint converter imports torch, which has no Python 3.15 wheel on PyPI.
* **`tools/align-venv`** — `ctc-forced-aligner` (torch, Meta's MMS model, ~1.2 GB on first use). Runs `align.py`. Installed from its GitHub source zip (no git needed; it compiles a C++ extension): the PyPI package of that name is an unrelated project. Torch installs from PyPI first, falling back to its nightly CPU index when that fails (needed for Python 3.15).

The stages download the two models, `install.py` does not: the first `transcribe.py` and the first `align.py` put them in the Hugging Face cache (`~/.cache/huggingface/hub`, or where `HF_HOME` / `HF_HUB_CACHE` points). After that the downloaded copy loads without the network and stays at the revision it was downloaded at. After a download that was cut short, the next run keeps the files that finished and downloads the interrupted one again from its start. To refresh or repair a model, delete its `models--<org>--<name>` folder there and run the stage again; re-running `install.py` rebuilds the venvs only.

`fetch.py`, `transcribe.py`, `quran.py`, `publish.py` and `letterbox.py` run on any plain `python3`. `align.py`, `crop.py`, `generate.py` and `before_after.py` re-run themselves under their venv, so `python3 pipeline/<stage>.py` is the command for every stage. The venv's interpreter is `bin/python`, or `Scripts\python.exe` on Windows (`generate.venv_python`).

On macOS `install.py` also compiles `pipeline/gpu/render_gpu.swift` to `tools/render_gpu` (Metal + VideoToolbox), and recompiles it whenever the source is newer. `generate.py` refuses a missing or stale binary rather than fall back; `tests/gpu_parity.py` checks a new machine's GPU against the frame goldens (pinned on an M3 Max; another Mac may differ in the last bit -- see AGENTS.md invariant 4). On Linux and Windows there is nothing to build: `render_common.encode` runs the same graph through ffmpeg into libx264, and `tests/gpu_parity.py` checks each case's frame count, size, colour tags and stills against the goldens.

### Arabic shaping (RAQM) — the one thing worth understanding

Pillow must be built against RAQM (HarfBuzz + FriBiDi). Without it, Arabic does not fail — it silently renders unjoined, left-to-right, and every caption is wrong. The renderers hard-exit at import when RAQM is missing rather than produce that.

Pillow's pip wheels carry RAQM but load FriBiDi from the system at runtime: `brew install fribidi` on macOS, `apt install libfribidi0` on Debian/Ubuntu. Pillow ships no FriBiDi for Windows, so there `install.py` downloads MSYS2's `libfribidi-0.dll` (pinned by SHA-256) into `tools/fribidi/` and adds a `fribidi.pth` to the render venv that loads it at every start, where Pillow finds it. That needs Python 3.14+, which unpacks MSYS2's `.tar.zst`. `install.py` tries the wheel first. When the wheel lacks RAQM but the python running the script has it, the script rebuilds the venv with `--system-site-packages` to inherit that Pillow instead. If both routes fail, install a RAQM-enabled Pillow system-wide (e.g. Homebrew python + `libraqm`) and re-run `python3 install.py`.

Never `pip install` whisper, torch, opencv, or anything heavy into the render interpreter: a careless dependency resolve replacing its Pillow is exactly the failure the split exists to prevent.

## 3. Machine configuration — `.env`

`install.py` creates `.env` from `.env.example` when it is absent. Open it and fill in what applies to this machine: on a laptop with ffmpeg on PATH that is usually nothing; on a cloud host it is at least the proxy pool; to publish, the Meta credentials and, for YouTube, the OAuth client (then `python3 pipeline/publish.py --youtube-login`). `.env.example` documents every key, the precedence (shell > `.env` > default) and the proxy escalation order.

## 4. Optional: a vision API for framing

`pipeline/crop.py` solves each reel's crop and caption anchor by asking a vision model where the reciter is. It calls any OpenAI-compatible API set by `QC_VISION_BASE_URL`, `QC_VISION_API_KEY` and `QC_VISION_MODEL` in `.env`, and caches every answer in the source's `crop.json`. Without it you hand-write `crop:` and `x_offset:`/`face_bottom:`; nothing else needs it, and rendering never calls it, so a reel re-renders identically on a machine with no API key at all.

## 5. Verify

```sh
python3 install.py --check          # every line green, .env present
python3 pipeline/generate.py --print-schema
python3 pipeline/quran.py 1:1        # prints the ayah + BOTH translations
```

Then run the flow in `README.md` (fetch, transcribe, align, crop, generate); `.agents/skills/make-post/SKILL.md` is the step-by-step version.
