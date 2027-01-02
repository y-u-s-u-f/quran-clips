# pipeline/ — Qur'an reel pipeline

Each stage is a script that reads and writes plain files; every one is independently runnable. The workflow and its fixes: `.agents/skills/make-post/SKILL.md`.

```
Source (YouTube / local)
  └─ fetch.py ──► sources/<id>/source.*  (+ captions.srt, or captions.none)
transcribe.py (Whisper) ──► whisper.json + whisper.srt
     finds the span, and lets align.py repair an ibtidāʾ restart
Identify verses (quran.py --search, or name the span in the config)
Write sources/<id>/<reel>.yaml
align.py ──► <reel>.align.json (+ writes trim:, and the span if omitted)
crop.py (every style) ──► crop: + x_offset:/face_bottom: in the config
generate.py ──► reels/<reel>.mp4  (tags: title, artist, Quran s:a-b)
publish.py ──► Instagram + Facebook (+ YouTube)
```

## Files

```
sources/<id>/   source.*, captions.srt|captions.none, whisper.*,
                <reel>.yaml, <reel>.align.json, crop.json
reels/          output only
pipeline/       fetch transcribe quran align crop generate letterbox publish
                + render_text render_bars fx render_common (imported by generate)
                + gpu/render_gpu.swift (every style's GPU renderer -> tools/render_gpu)
assets/         fonts + mushaf/translation editions
tests/          graph_parity.py (bars goldens), gpu_parity.py (render_gpu's
                frames, every style), input_parity.py (odd sources against
                live ffmpeg), wrap_parity.py (English wrap),
                youtube_checks.py (publish.py's YouTube path, offline)
```

## Config

`python3 pipeline/generate.py --print-schema` is the schema; the make-post skill has an annotated example. Rules: Uthmani by word index (no model-typed Arabic); unknown key = error, inside `groups`/`nudge` entries too; group sums must partition the span, or its `recitation:` stream. `--verify-only` prints the verification block (every card vs Saheeh + Taqi) and stops — a split check costs seconds instead of a render.

## Stages

**transcribe.py** — the whole source, kept as `whisper.json` until `--force`. `--window A-B` hears only that stretch and 5s each side, for a reel already placed in a long source, and stamps what it heard as `window`. align.py and generate.py refuse a reel the stamp does not cover and print the command to run. A whole transcript answers every window, so `--window --force` refuses to replace one; a window outside the last one replaces it. Neither transcript is a sure way to find a restart: of 12 known ones (9 named by hand in configs), align.py repaired the same 1 off the whole source and off the reel's window. Listen for restarts, and name them with `recitation:`.

**align.py** — `trim:` head is measured (0.12s before the first word); hand-set trim is reported, never moved; tail keeps 0.30s. With no `trim:` it aligns the whole source and writes the window back; with no span it identifies one from Whisper and writes it back too. Both only when the source is roughly the reel. Takes several configs at once (`sources/<id>/*.yaml`), sharing the model load. Without `whisper.json` an ibtidāʾ restart goes unrepaired, unless `recitation:` names it.

Reusing a sidecar requires both its recorded trim and its exact stored mushaf words to match. `align.stale_note` re-aligns a named span with changed or missing words without `--force`, even at the same word count; `generate.load_forced_alignment` refuses it and asks for re-alignment.

**crop.py** (every style) — framing from an OpenAI-compatible vision API (`QC_VISION_*` in `.env`), cached in `crop.json`. Column styles (bars, horizontal): caption on the side he faces, edge|reciter, reciter|caption and caption|edge roughly equal, `x_offset`. `vertical` centres him and reports `face_bottom`, the fraction of the canvas height his head box ends at. Zooms only to clear burned-in graphics or reach that layout. Refuses to write on no face / no room for the caption; an EMPTY shot is a centred window and no anchor key. Check `--annotate` every time. Authoring only — no model at render time.

## Styles

All 30fps and fixed-size; a weak source is upscaled, never delivered small.

- **`vertical`** — 1080×1920, `render_text.py`. Arabic + English over a graded plate, centred horizontally, block top just under his chin (`face_bottom`).
- **`horizontal`** — 1920×1080, the SAME renderer and the same look; block centred vertically, column opposite him (`x_offset`).
- **`bars`** — 1920×1080, Thuluth on pills (213pt / 96px / 0.45 W ink), wipe then sequential crossfades, FX (`fx.py`), with the warm picture grade off by default for natural skin tones. Never burns a signature. Golden: `tests/graph_parity.py`. `fx: {heat: false}` for timing previews.

On macOS every style renders on `tools/render_gpu` (Metal), which runs the style's own ffmpeg filtergraph string as its input spec, an exact port of each filter, and encodes VideoToolbox H.264 at `render_common.VT_QUALITY`, keyed by style; `tests/gpu_parity.py` pins the frames. Elsewhere ffmpeg runs the same graph and encodes libx264 at crf 18 / `faster` (`render_common.X264`), the quality `VT_QUALITY` is matched to. The renderer never reads the source itself: `generate.trim_media` re-encodes it to an 8-bit H.264 mp4 of at most 30fps first, the whole of it when the config has no `trim:`, so any source fetch takes (MKV, WebM, MOV, VP9, AV1, 10-bit HDR, 60fps) renders.

`generate.py --vertical` delivers a 1920×1080 style as 1080×1920, black above and below, inside the render's own encode. The picture is 1080×608, about a third of the frame, so bars' Arabic arrives on the phone at 120pt nominal instead of 213; the native `vertical` style avoids that trade. Both `horizontal` and `bars` compose their whole look at 1080×608 (`render_text.geometry`, `render_bars.geometry`), which is cheaper and looks the same at the size it is shown (`OPTIMIZATIONS.md`). `letterbox.py` does the same to an already-finished file (and refuses a portrait one).

Design rationale lives in each renderer's module docstring.

## Publishing

```sh
python3 pipeline/publish.py reels/<name>.mp4
python3 pipeline/publish.py reels/<name>.mp4 --caption-only
python3 pipeline/publish.py reels/<name>.mp4 --dry
python3 pipeline/publish.py reels/<name>.mp4 --draft
python3 pipeline/publish.py --youtube-login             # once per machine
python3 pipeline/publish.py reels/<name>.mp4 --youtube  # + YouTube
python3 pipeline/publish.py reels/<name>.mp4 --yt-only --draft
```

Cover at 1.55s (`COVER_MS`). Caption from `tafsir()` + ayat + `#reciter | #surah` (from mp4 tags; `--surah` + `--ayat` together, `--reciter` override them). `--ig-only` / `--fb-only` are exclusive. Credentials in `.env`. Posts are independent (no Graph link). The reel is tagged green in Finder once at least one platform posted; `--draft` leaves it untagged. A failed permalink lookup only warns and prints the published media ID: it cannot turn a successful post into a failed one. The temporary Facebook cover is cleaned up even after extraction fails; cleanup errors warn without interrupting Instagram publishing.

Facebook thumbnail upload is optional: HTTP, transport, timeout or local file errors warn and let the uploaded video finish without that cover.

`upload_instagram` creates and uploads a container, then Facebook runs while Instagram transcodes, then `publish_instagram` polls and publishes it. Failures are collected per platform so either can still succeed, with one Finder-tag attempt after the flow and an explicit partial-post report on failure. `--draft` uploads a Facebook draft and leaves the ready Instagram container unpublished; neither is a live post, and partial success reports drafts ready rather than posts that went out. `--dry` copies the caption and `--caption-only` prints it, both without uploads or network requests. Consecutive ayat sharing a tafsir paragraph are grouped with `groupby` so the paragraph appears once.

YouTube is opt-in: `--youtube` adds it to Instagram + Facebook (not combinable with `--ig-only`/`--fb-only`), `--yt-only` posts there alone. Title `<recitation from> <surah> - <reciter>` from the same tags (`--yt-title` overrides it), the Facebook caption as the description (past 5000 characters it drops the ayat, as Instagram's copy does), tags reciter / Arabic surah / English surah / `Quran`, category 22, language `ar`, not made for kids. A vertical or square reel up to 3 minutes is a Short; a landscape one posts as a regular video. `--draft` uploads it private. No cover is set. The upload runs while Instagram transcodes and fails on its own like the other two. Sign-in: `--youtube-login` runs Google's installed-app flow (loopback redirect + PKCE, stdlib) against `YT_CLIENT_SECRET` and checks that both scopes were granted and the channel against `YT_CHANNEL_ID` before saving anything, then writes the refresh token owner-only, by rename, to `YT_TOKEN_FILE` (default `~/.config/quran-clips/youtube-token.json`); scopes `youtube.upload` + `youtube.readonly`. Every upload first reads which channel the token posts to and refuses one other than `YT_CHANNEL_ID` when that is set.

## Environments

`install.py` / `INSTALL.md`. Render: `tools/render-venv` (RAQM Pillow). Whisper: `asr-venv`. Align: `align-venv` (`ctc-forced-aligner` from its GitHub source zip — PyPI name is unrelated). Each stage re-runs itself under its venv (`generate.use_venv`). GPU render: `tools/render_gpu`, swiftc-built from `pipeline/gpu/render_gpu.swift` (macOS; a stale or missing binary is an error, not a fallback); elsewhere ffmpeg renders. Machine config in `.env` only. `docs/asr-and-alignment.md` before an ASR swap; `OPTIMIZATIONS.md` before a performance change.
