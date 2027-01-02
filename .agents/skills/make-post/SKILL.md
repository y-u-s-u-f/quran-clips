---
name: make-post
description: >-
  Make a Quran recitation clip/reel from a YouTube URL or local video. Trigger on "make a post from <url>", "make a clip from this recitation", "turn this into a reel", "make a before/after" of a reel. Runs fetch -> (transcribe) -> config -> align -> crop -> generate. Styles: vertical | horizontal | bars.
---

# make-post — make a reel

Run the steps, author the YAML, fix what the output tells you. From repo root. Unfamiliar machine: `python3 install.py --check` first.

## Steps

```
python3 pipeline/fetch.py <url-or-path> [--name SLUG] [--proxy] [--timestamps A-B] [--client C]
python3 pipeline/transcribe.py sources/<id> [--window A-B]   # span finder + ibtidāʾ repair
python3 pipeline/quran.py --search "<arabic>"     # -> surah:ayah
# write sources/<id>/<reel>.yaml   (see Config)
python3 pipeline/align.py    sources/<id>/<reel>.yaml   # several configs: one model load
python3 pipeline/crop.py     sources/<id>/<reel>.yaml --write --annotate /tmp/<reel>-crop.png
python3 pipeline/generate.py sources/<id>/<reel>.yaml [--vertical]
ffmpeg -v error -i reels/<reel>.mp4 -f null -     # decode gate, always
python3 pipeline/before_after.py sources/<id>/<reel>.yaml   # ONLY if asked: "before/after"
python3 pipeline/publish.py reels/<reel>.mp4 [--youtube | --yt-only]  # ONLY if asked
```

- Skip transcribe only when you know the verses AND the reciter never restarts a phrase, or `recitation:` names every restart: without `whisper.json` align.py cannot repair an ibtidāʾ restart, and the card silently opens late.
- `transcribe.py --window A-B` hears only that stretch. Use it on a source over about 10 minutes (a shorter one takes under 25s whole), and only when you already know where the reel is: from `captions.srt`, a timestamp the owner gave, or a hand-set `trim:`. On an unknown span or a config with no `trim:`, transcribe the whole source. The times are on `source.mp4`'s own clock, so on a `--timestamps` section count from its start. A second reel elsewhere in the source needs its own window; align.py and generate.py refuse until it has one, and print the command.
- With a window or without, `recitation:` is the only sure way to caption a restart: the automatic repair can miss one and print nothing (`pipeline/README.md`). Listen for one before you align.
- Name the span in the config. Omitted, align.py identifies it from Whisper and writes it back beside `trim:` — reliable only on a short source; check what it wrote.
- `captions.srt` is the cheapest span finder: dedupe rolling windows (keep each block's last line). Timings are ±1–2s — enough to pick a span, never to `trim:`.
- Open `/tmp/<reel>-crop.png` and look, every time: every solve rewrites it, an EMPTY shot included, and the per-reel name keeps another reel's frame out of it. crop.py's guards check its own numbers against each other, not whether it found a real face.
- A before/after is cut from the finished reel, never a re-render: run it after generate, or alone on an existing reel's config. Writes `reels/<reel>-before-after.mp4`. Landscape and `--vertical` reels only.
- Never pipe `generate.py` through `tail`: output is withheld until the process exits, so a healthy 15-minute render reads as hung. `grep --line-buffered`, or redirect to a file and read that.

## Config

`generate.py --print-schema` is authoritative. Unknown key = error.

```yaml
style: vertical                   # vertical | horizontal | bars
signature: null                   # omit/null = none; bars never burns one
surah: 78
ayah_start: 31
ayah_end: 34
reciter: "..."                    # Arabic, COPIED from the title or an earlier config
trim: [16.4, 48.0]                # see Fixing → trim
groups:
  - n_words: 3                    # MUST sum to the span's word count
    english: "..."                # vertical + horizontal; bars is Arabic-only
    line_split: 2                 # bars only; omit = auto
# crop:, x_offset:, face_bottom: are written by crop.py --write
# optional: ayah_end_words (recitation stops mid-ayah), recitation (stop +
#   restart: the words in the order said), suppress, nudge,
#   verse_numbers, y_offset, signature_offset, signature_scale,
#   arabic_font, english_font, arabic_scale, english_scale, text_width_frac,
#   english_caps, vignette, backing, dim, caption_transition, caption_lead,
#   bar_color, grade, fx
```

Unknown keys are refused inside `groups` (`n_words english line_split`) and `nudge` (`group start end`) entries too, as are bad shapes (`trim`, `crop`, fonts, `line_split` outside `1..n_words-1`, `ayah_end_words` without `surah` + `ayah_end` or outside 1 to the ayah's word count).

Requirements:

- **No Arabic typed by you, anywhere.** `n_words` slices the mushaf. Count with:

  ```
  python3 -c "import sys; sys.path.insert(0,'pipeline'); import generate; \
    w=generate.spoken_words(generate.fetch_verses(57,16,16)); \
    print(len(w)); [print(i,x) for i,x in enumerate(w)]"
  ```

  Not `ayah()['ar'].split()` — it counts unspoken marks (57:16 is 28, not 30).
- Split groups at waqf; never span two ayat; don't open a card on a connective.
- `english:` from Saheeh, cut at clause boundaries.
- `suppress:` anything that is not recitation.
- Hand-write `crop:`/`x_offset:`/`face_bottom:` only if crop.py refused.

Per style: `vertical` (1080×1920) needs `crop:` + `face_bottom:` — generate refuses a landscape source without a crop rather than centre-crop him blind. `horizontal` and `bars` (1920×1080) need `x_offset:`. `--vertical` letterboxes a 1920×1080 style onto 1080×1920 in the same encode, shrinking the picture to a third of the frame (`pipeline/README.md`); native `vertical` avoids that trade. `horizontal --vertical` and `bars --vertical` compose their look at that 1080×608 size, cheaper than the landscape render. `generate.py --verify-only` prints the verification block and stops — use it to check a split before paying a render. On macOS every style renders on the GPU (`tools/render_gpu`, built by `install.py`); "tools/render_gpu missing" or "older than" means re-run `python3 install.py`. Linux and Windows render the same graph through ffmpeg.

## Verify English against BOTH translations

`generate.py` prints each card's Arabic + English, then Saheeh + Taqi for every verse. **Check every card against both.** Card English must cover the same clause as its Arabic; where the editions agree on order, a contradiction means a mis-split — fix `groups`/`english:` and re-run. Do not accept unverified.

## Fixing

**Trim / the opening word.** Open ON the first word. Auto-trim (omit `trim:`) is only safe when the source is roughly the reel; on a long recording it returns valid JSON while a trailing word is captured, and the only tell is a collapsed score. So: rough span from captions/whisper → hand `trim:` → read the scores (low mid-phrase madd is normal) → re-bound. Hand-set trim is never moved; align prints the head gap and calls out >0.25s. Also hand-set for deliberate excerpts and second takes. Haram audio has no true silence (~−35dB floor): find boundaries by RMS envelope dips (0.4–0.9s at −27…−34dB against speech ~−11dB), not `silencedetect`.

**Restarted phrase (ibtidāʾ).** Without `recitation:`, every mushaf word stays in `groups` once — never repeat the phrase as a second group (the counts must partition the span, so a duplicate is refused). Give the restarted phrase its own group instead: align.py finds the restart from consecutive Whisper segments, or runs of them, that say the same words, moves that group's opening word back onto the FIRST utterance and prints it, so the one card spans both attempts. Whisper sometimes collapses a restart into one long word — scan align output for duration outliers (3.1s beside 0.7–1.2s neighbours) before concluding there was none. When the restart does not begin on a card boundary, or each utterance needs its own card, set `recitation:` to the words in the order said, as `[first, last]` 0-based runs over the span: `[[0, 12], [11, 14]]` stops after word 12 and restarts at 11. `groups` then partition that stream and end a card where each run ends, and align.py aligns the repeat as its own words, with no Whisper repair. Check the card start against the envelope before reaching for `nudge:` (0-based indices).

**crop.py boxed a shoulder.** A draped, hooded or turned head can box clean and confident (fy=0.275) and still be wrong; bowed posture fails differently. Look at the annotation. Hand-solve by measuring crown / body / congregation / graphics over several frames: face centre at **0.275 of the window height** (`FACE_Y`), crown kept in frame. For `x_offset`, match the outer margins, or centre him in the free space if he runs off the edge — `(f-0.5)*1920`. For `face_bottom`, where his head box ends as a fraction of canvas height.

**Text size is width-limited.** `fit_pt` shrinks the shared point size until the widest card fits the ink cap (0.51 W Arabic / 0.55 W English on landscape), so a big `arabic_scale` can silently resolve smaller than asked: 1.80 on a 4-word card fitted 111pt, not 130pt, with no error. Read generate.py's `arabic:` line — when `widest raw` equals `cap`, the cap is binding. Either split the widest groups or raise `text_width_frac`, and measure the widest card at the target size first so the new cap still leaves margin (130pt → 1143px = 0.595 W, so 0.62).

**Bars caption lines.** Budget is 213pt with an 864px ink cap → 2–3 words a line. If the reported pt is under nominal, one long line is dragging the whole reel down. Lines should land within ~30px of each other; >60px is visible. Let auto-balance try first, then fix the card boundary (`n_words`) before `line_split`. A `line_split` is never re-wrapped: a line past the cap keeps the split and `fit_pt` shrinks the shared point size for EVERY card. There is no kashida. Single line only at a waqf or ayah end. Take ~3pt of loss over a broken clause; some cards won't balance, so pick the closer break and stop.

**Bars timing previews.** `fx: {heat: false}` (cost: `OPTIMIZATIONS.md`), but never judge the LOOK without the full stack.

**Bars picture grade.** The warm picture grade is off by default to preserve natural skin tones. A reel can opt in with `fx: {grade: true}` or a `grade:` override (keys: brightness, contrast, saturation, gamma; merged over `GRADE_EQ` in render_bars.py). With grading enabled, pill colour is sampled at `BAR_SAMPLE_EQ` with the same overrides.

**fetch: "Sign in to confirm you're not a bot", or low resolution.** The bot check is per exit IP and per player client; fetch walks the clients itself and passes over any that offers under 720p (without a PO token only `web_embedded` reaches 1080p). Read the printed `client` and `WxH` before blaming the proxy pool. If every client lands short fetch stops and says so; for a genuinely low-res source pin one with `--client`, which takes whatever it offers. Pool + `--proxy` goes static residential → datacentre → fail; rotating exits cannot download. Prefer a full download plus `trim:` over `--timestamps` through an authenticated proxy.

## Rules

- No model-typed Arabic — it comes from `quran.py` only.
- Never pip-install into a venv; `install.py` only.
- Trust fetch's stub gate; don't bypass it.
- Decode-check before calling a render done.
- Do not `open` artefacts; report the path.
- Never publish unless asked (`--caption-only` is safe for review; with `--youtube` it also prints the YouTube title and tags). YouTube is opt-in: `--youtube` adds it, `--yt-only` posts there alone, `--draft` uploads it private; first sign in on the machine with `--youtube-login` (browser, the channel owner's account). `--ig-only`/`--fb-only`/`--yt-only` are exclusive; `--surah` and `--ayat` go together. A reel is tagged green in Finder once one platform posted; `--draft` and `--caption-only` never tag.
- Don't delete or overwrite a different reel; the filename is its identity.
