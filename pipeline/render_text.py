"""pipeline/render_text.py -- the `vertical` and `horizontal` styles.

Arabic + English over graded footage, at one of two canvases:

    vertical    1080x1920   the reel shape; type sits BELOW the reciter
    horizontal  1920x1080   the account's landscape look; type sits BESIDE him

ONE look on two canvases, verified against
reels/BADR-AL-TURKI-AHZAB-56-56.mp4: the footage reframed by the config's
`crop` and pushed down under ONE black alpha plate (flat dim + optional soft
vignette + a backing gradient sized to the caption block), warm-white Uthmanic
Hafs on a single line with the ayah medallion inline, tracked ALL-CAPS Albertus
beneath it, one shared hard drop shadow for both scripts, and a fade through
nothing between cards (`caption_transition`). The two shapes share every one
of those: they differ only in canvas and in where the block sits.

WHERE THE TYPE GOES is the one thing the two shapes do not share, and neither
half of it is decided here at render time -- pipeline/crop.py measures the
reciter at AUTHORING time and writes numbers into the config (invariant 4: a
reel re-renders identically on a machine with no vision model at all):

  * horizontal -- the block is centred vertically and its COLUMN sits opposite
    the reciter, via the generic `x_offset` px knob (`cx = W // 2 + x_offset`),
    which crop.py solves with the equal-gap rule. No reciter -> no x_offset ->
    dead centre.
  * vertical -- the block is centred horizontally and its TOP sits just below
    his chin, via `face_bottom` (the fraction of the canvas height at which
    crop.py measured his head box to end). No face_bottom -> dead centre.

`x_offset` / `y_offset` are px nudges on top of both, as in the bars style.

`horizontal --vertical` composes the whole look at 1080x608, the size the
portrait file shows the picture, and pads it to 1080x1920 (geometry()).
The graph is tools/render_gpu's input (render_common.encode).

Called by generate.py with the resolved plan; not a standalone CLI.
"""
import functools
import math
import os
import re
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFont, features

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FONT_DIR = os.path.join(ROOT, "assets", "fonts")
sys.path.insert(0, HERE)

from render_common import (FADE_IN_S, FADE_OUT_S, FPS,  # noqa: E402
                           PORTRAIT_H, PORTRAIT_PAD, PORTRAIT_W, PROBE,
                           encode, fit_pt, hard_shadow, norm_ar,
                           start_audio, source_chain, trim_to_ink)

if not features.check("raqm"):
    sys.exit("FATAL: Pillow lacks RAQM (HarfBuzz+FriBiDi) -- Arabic would be "
             "laid out unjoined, left to right. Run under tools/render-venv "
             "(install.py builds it).")

# ---------------------------------------------------------------------------
# Style constants, derived from pixel measurements of the three landscape
# reference reels. A constant that cannot hold on both canvases is keyed by
# orientation and carries its reason.
# ---------------------------------------------------------------------------
# The canvases every pixel-sized constant below is written at. A
# `horizontal --vertical` render composes on a smaller one and carries them
# to it -- see geometry().
CANVAS = {"vertical": (1080, 1920), "horizontal": (1920, 1080)}

ARABIC_FONTS = {
    "uthmanic_hafs": os.path.join(FONT_DIR, "uthmanic_hafs_v22.ttf"),
    "thuluth": os.path.join(FONT_DIR, "AM_Thulth_Regular_0.1.ttf"),
}
# `stroke_macron` -- this font has no U+0100 and renders it as .notdef, so
# ALLAH -> ALLĀH needs its bar stroked as a rectangle over a plain A. Measured
# per font against a private-use codepoint: Albertus true, Gentium false.
ENGLISH_FONTS = {
    "albertus": {"path": os.path.join(FONT_DIR, "Albertus MT Lt Regular.ttf"),
                 "stroke_macron": True},
    "gentium": {"path": os.path.join(FONT_DIR, "GentiumPlus-Regular.ttf"),
                "stroke_macron": False},
}

ARABIC = {"color": (247, 245, 239),      # #F7F5EF, warm white
          "nominal_pt": 72,              # design target, not a fill target
          "min_pt": 40}

# Of frame WIDTH; the Arabic is a single line and is never wrapped. Landscape
# 0.51 is the reference reels' own margin (they never bring text within ~0.05 W
# of the edge) and it also has to leave the reciter his half of the frame.
# Portrait's block is centred with nothing beside it, so it may use the frame.
# The two land within a few px of each other in absolute ink -- 0.86 x 1080 =
# 929, 0.51 x 1920 = 979 -- which is why ONE nominal point size serves both.
AR_WIDTH_FRAC = {"horizontal": 0.51, "vertical": 0.86}
EN_WIDTH_FRAC = {"horizontal": 0.55, "vertical": 0.82}

ENGLISH = {"color": (245, 243, 237),     # #F5F3ED
           "alpha": 240,                 # a hair behind the Arabic
           # ALL-CAPS at ONE size: Albertus has no true small-caps. 33
           # against the 72pt Arabic is the reference reels' own pairing --
           # below it the English reads as a footnote to the ayah rather than
           # its other half.
           "cap_pt": 33,
           "tracking_pct": 3,            # of the point size, per character
           "line_height_mult": 1.62,
           # Of the frame's SHORT side, not its height: the pair's spacing
           # belongs to the TYPE, which is one size on both canvases, so a
           # height fraction would loosen it by 78% in portrait.
           "gap_below_arabic_frac": 0.02}

# ONE drop shadow, composited from the MERGED ink alpha of both scripts (they
# are drawn into the same layer), so an English line never casts a second
# shadow onto the Arabic. Hard 1px down-right (315 deg light), no blur: nothing
# is plated behind the block, so the shadow alone seats the type.
SHADOW = {"color": (0, 0, 0), "alpha": 204,     # opacity 0.80
          "offset_px": 1}

# The grade: a single black RGBA plate whose alpha is dim + vignette + a
# backing gradient behind the caption block, clamped so the darkest pixel still
# reads as footage rather than a box.
GRADE = {"cap": 190,
         "vignette": {"rx_frac": 0.62, "ry_frac": 0.62,
                      "a_center": 0, "a_edge": 126, "ease": 2.2}}
# The backing is sized to the INK it seats, not to the frame: a frame-fraction
# ellipse reads as a band far bigger than the type it carries. The pads are
# multiples of the block's own half-width and of the centre's distance to its
# farther edge, and they are >1 because an ellipse through the block's corners
# would leave those corners at alpha 0.
BACKING = {"pad_x": 1.40, "pad_y": 1.55,
           "a_center": 130, "a_edge": 0, "ease": 1.45}

# With no measured reciter the block is centred on the frame; `y_offset` (and
# `x_offset`) are the per-clip nudges.
BLOCK_CENTER_Y_FRAC = 0.50
# Portrait: air between his chin and the Arabic's ink top, as a fraction of the
# short side. The brief is "a few pixels below his face"; below ~0.03 the
# tashkeel of a tall phrase starts touching the underside of his jaw.
FACE_GAP_FRAC = 0.035
# ...and the block's ink may not run past this fraction of the height, which is
# where the signature's own band begins (SIGNATURE_Y_FRAC 0.945).
BLOCK_BOTTOM_FRAC = 0.90

# Signature: the SIZE is of the short side (28px on either canvas); the
# POSITION is of the height.
SIGNATURE_SIZE_FRAC = 0.026
SIGNATURE_Y_FRAC = 0.945
SIGNATURE_ALPHA = 0.87

# The `vertical` surah title: ink width of W, top of H. It sits partly in the
# platforms' top UI band (~12%) by the owner's choice.
# The font draws one whole title per "surahNNN" ligature.
HEADER = {"font": os.path.join(FONT_DIR, "surah-name-v2.ttf"),
          "color": (255, 255, 255), "w_frac": 0.46, "top_frac": 0.09}

# Tajweed ANNOTATION marks (reading aids, neither letters nor harakat) that
# these fonts cannot mark-attach -- U+06DF SMALL HIGH ROUNDED ZERO comes out as
# a stray U+25CC dotted ring, U+06ED SMALL LOW MEEM as a floating symbol --
# plus U+0640 TATWEEL, which breaks dagger-alif anchoring in PIL/Raqm (the tiny
# alif detaches and lands at the far end of the word). Display only; the
# aligner never sees display text and no letter or pronunciation diacritic is
# lost. Escapes, not literals -- invariant 1: no Arabic is retyped in source.
DISPLAY_STRIP_CHARS = {"\u06DF", "\u06ED", "\u0640"}


def geometry(orientation, portrait):
    """The canvas a render composes on, and the one factor `k` every
    pixel-sized constant here (point sizes and their floors, the shadow
    offset, the macron's floor, the config's px offsets) is carried to it by.
    Canvas fractions follow W and H on their own; the 48x27 grade grid is a
    count, not a size, so the ramps keep their softness.

    `horizontal --vertical` composes at the size the portrait file shows the
    picture -- PORTRAIT_W wide, 608 rows -- and only pads it (PORTRAIT_PAD),
    like bars; every other case is its own CANVAS with k the integer 1, so
    no value changes type. `vertical` is already the 1080x1920 file."""
    W, H = CANVAS[orientation]
    if not (portrait and W > H):
        return {"W": W, "H": H, "k": 1}
    k = PORTRAIT_W / W
    return {"W": PORTRAIT_W, "H": 2 * round(H * k / 2), "k": k}


def truetype(path, pt):
    return ImageFont.truetype(path, pt, layout_engine=ImageFont.Layout.RAQM)


# ---------------------------------------------------------------------------
# measurement
# ---------------------------------------------------------------------------

def ar_bbox(text, font, xy=(0, 0)):
    """Ink bbox of one shaped Arabic line CENTRED on xy -> (l, top, r, bot)."""
    return PROBE.textbbox(xy, text, font=font, anchor="mm",
                          direction="rtl", language="ar")


# ---------------------------------------------------------------------------
# the English engine: ALL-CAPS, tracked, hand-stroked macron
# ---------------------------------------------------------------------------
_NON_LETTER = re.compile("[^A-Za-z\\u0100-\\u017F]")


def en_tokens(text, stroke_macron=True, caps=True):
    """-> [(char, stroke?)] for one line, spacing and punctuation passed
    through, upper-cased unless `caps` is off (config `english_caps`).

    `stroke` marks the second a of Allah (letter index 3) on a font that cannot
    draw the macron -- Albertus has neither U+0100 nor U+0101 and renders both
    as .notdef. A font that HAS the glyph gets the real character instead, in
    the case the line is being set in, and nothing is stroked."""
    toks = []
    for w in re.split(r"(\s+)", text):
        # strip leading quotes/punctuation to find the alpha core to test
        macron = _NON_LETTER.sub("", w).lower() == "allah"
        li = 0
        for ch in w:
            if ch.isalpha():
                out = ch.upper() if caps else ch
                mark = macron and li == 3 and out.lower() == "a"
                if mark and not stroke_macron:
                    out = "\u0100" if out.isupper() else "\u0101"
                    mark = False
                toks.append((out, mark))
                li += 1
            else:
                toks.append((ch, False))
    return toks


@functools.cache
def advance(font, ch):
    """font.getlength for ONE character, cached per (font, character).

    Every width here is a sum of per-character advances over an alphabet of a
    few dozen glyphs, and the same characters are re-measured for every line
    of every card -- the wrap solves against a whole width table, and
    backing_ellipse re-measures every line again afterwards."""
    return font.getlength(ch)


def en_width(toks, font, tracking_px):
    return sum(advance(font, ch) + tracking_px for ch, _ in toks)


def wrap_english(text, font, tracking_px, max_w, stroke_macron=True,
                 caps=True):
    """Wrap into the FEWEST lines that fit max_w, then BALANCE the split
    (min-raggedness): among all splits with that line count whose every line
    fits, the one minimising the widest line, then the spread, then the
    earliest break. Greedy first-fit alone leaves orphan last lines (a lone
    'ME.').

    That answer is SOLVED, not searched: enumerating the splits is
    C(words-1, lines-1) and stops returning at all past about six lines,
    which a draft render reaches on its own (generate.auto_group puts a whole
    verse on one card when the reciter did not pause inside it, and 2:164 is
    2.4e12 candidates). Two bottleneck passes give the same split -- minimise
    the widest line at the fixed line count, then maximise the narrowest
    subject to that -- because the optimum is exactly the set of splits whose
    every line falls in the resulting width band, and walking that band from
    the left picks the earliest break the enumeration would have kept.

    en_tokens emits one token per CHARACTER, so any line's tokens are a
    contiguous run of the whole text's, and every width below is the same
    left-to-right sum of the same advances en_width would have made: the
    table is a memoisation of the enumeration's measurements, not an
    approximation of them."""
    if not text.strip():
        return []
    words = text.split(" ")
    n = len(words)
    adv = [advance(font, ch) + tracking_px
           for ch, _ in en_tokens(" ".join(words), stroke_macron, caps)]
    at = [0] * (n + 1)                   # token index each word starts at
    for i, wd in enumerate(words):
        at[i + 1] = at[i] + len(wd) + 1

    def row(i):
        """[(j, width of words[i:j])], j ascending, stopping at the width cap.
        The first entry is always present: a word wider than the column still
        occupies a line of its own, as first-fit gives it one."""
        out, w, k = [], 0, at[i]
        for j in range(i + 1, n + 1):
            while k < at[j] - 1:
                w += adv[k]
                k += 1
            if w > max_w and j > i + 1:
                break
            out.append((j, w))
        return out

    tab = [row(i) for i in range(n)]
    lines, i = [], 0
    while i < n:                         # first-fit = the minimal line count
        fits = [j for j, w in tab[i] if w <= max_w]
        j = fits[-1] if fits else i + 1
        lines.append((i, j))
        i = j
    nl = len(lines)
    if nl <= 1 or any(t[0][1] > max_w for t in tab):
        return [" ".join(words[i:j]) for i, j in lines]   # nothing to balance

    INF = float("inf")
    widest = [INF] * (n + 1)             # min widest line, words[i:] in k
    for i, t in enumerate(tab):
        if t[-1][0] == n:
            widest[i] = t[-1][1]
    for _k in range(2, nl + 1):
        widest = [min(max(w, widest[j]) for j, w in tab[i])
                  for i in range(n)] + [INF]
    cap = widest[0]

    narrow = [-INF] * (n + 1)            # max narrowest line, under that cap
    for i, t in enumerate(tab):
        if t[-1][0] == n and t[-1][1] <= cap:
            narrow[i] = t[-1][1]
    for _k in range(2, nl + 1):
        narrow = [max([min(w, narrow[j]) for j, w in tab[i] if w <= cap]
                      or [-INF])
                  for i in range(n)] + [-INF]
    floor = narrow[0]

    # Every split whose lines all fall in [floor, cap] is optimal, so the one
    # the enumeration returned is the one that breaks earliest each time.
    ok = [[False] * (n + 1) for _ in range(nl + 1)]
    ok[0][n] = True
    for k in range(1, nl + 1):
        for i in range(n):
            ok[k][i] = any(ok[k - 1][j] for j, w in tab[i]
                           if floor <= w <= cap)
    out, i = [], 0
    for k in range(nl, 0, -1):
        j = next(j for j, w in tab[i] if floor <= w <= cap and ok[k - 1][j])
        out.append(" ".join(words[i:j]))
        i = j
    return out


def draw_en_line(layer, x0, baseline, toks, font, tracking_px, fill, k=1):
    """One tracked line, drawn a glyph at a time because Pillow has no letter-
    spacing. `x0` is the pen, not the centre; `k` is geometry()'s factor."""
    d = ImageDraw.Draw(layer)
    x = x0
    for ch, mac in toks:
        d.text((x, baseline), ch, font=font, fill=fill, anchor="ls")
        adv = advance(font, ch)
        if mac:
            # the glyph actually being set, not a hardcoded "A": with
            # `english_caps: false` the bar has to sit on an x-height "a".
            cb = font.getbbox(ch)
            cap_h = cb[3] - cb[1]
            bar_w = adv * 0.55           # centred, ~55% of the glyph, above cap
            bx = x + (adv - bar_w) / 2.0
            by = baseline - cap_h - max(2 * k, cap_h * 0.14)
            th = max(1, int(round(cap_h * 0.08)))
            d.rectangle([bx, by, bx + bar_w, by + th], fill=fill)
        x += adv + tracking_px


# ---------------------------------------------------------------------------
# layout -- pure numbers; draw_layers() consumes exactly these
# ---------------------------------------------------------------------------

def layout(orientation, phrases, english, cfg, face_bottom, geo):
    """WHERE the Arabic anchor and every English baseline goes.

    The vertical anchor is SOLVED, not configured: `ar_cy` anchors the ARABIC
    line, but the block extends below it by an amount that depends on the ink
    height, the fitted point size and -- most of all -- how many lines the
    English wraps to, so no fixed anchor puts the block where it is wanted.
    The anchor is a pure translation of the whole block, so ONE measurement at
    a trial anchor solves it exactly. Phrase blocks differ in height (a
    two-line English hangs ~0.02 H lower than a one-line one), so the MEDIAN
    phrase is the one placed.

    What it is solved AGAINST is the difference between the two shapes:
    landscape centres the block's MIDDLE on the frame; portrait puts its TOP
    below the reciter's chin, which is the number `face_bottom` carries.

    On geo's canvas; the English is wrapped on the CANVAS one whatever geo
    is, so a reel's portrait file breaks its lines where the landscape one
    does -- hinting at a smaller size can tip a near-tie the other way.
    """
    W, H, k = geo["W"], geo["H"], geo["k"]
    short = min(W, H)
    cx = W // 2 + int(cfg["x_offset"] * k)

    ar_path = ARABIC_FONTS[cfg["arabic_font"]]
    en_spec = ENGLISH_FONTS[cfg["english_font"]]
    stroke = en_spec["stroke_macron"]

    texts = [norm_ar(p["text"], DISPLAY_STRIP_CHARS) for p in phrases]
    width_frac = cfg["text_width_frac"]
    max_ar_w = (width_frac or AR_WIDTH_FRAC[orientation]) * W
    nominal = ARABIC["nominal_pt"] * cfg["arabic_scale"] * k
    probe = truetype(ar_path, max(1, int(nominal)))
    raw = [ar_bbox(t, probe) for t in texts]
    widest = max([1.0] + [b[2] - b[0] for b in raw])
    pt = fit_pt(nominal, ARABIC["min_pt"] * cfg["arabic_scale"] * k,
                max_ar_w, widest)
    ar_font = truetype(ar_path, pt)

    def cap_size(k):
        return max(int(12 * k),
                   int(round(ENGLISH["cap_pt"] * cfg["english_scale"] * k)))

    def tracking_of(pt):
        return ENGLISH["tracking_pct"] / 100.0 * pt

    cap_pt = cap_size(k)
    en_font = truetype(en_spec["path"], cap_pt)
    tracking = tracking_of(cap_pt)
    caps = cfg["english_caps"]
    wrap_pt = cap_size(1)
    wrap_font = en_font if k == 1 else truetype(en_spec["path"], wrap_pt)
    en_frac = width_frac or EN_WIDTH_FRAC[orientation]
    en_lines = [wrap_english(e["text"], wrap_font, tracking_of(wrap_pt),
                             en_frac * CANVAS[orientation][0], stroke, caps)
                for e in english]
    cap_bb = en_font.getbbox("H")
    cap_h = cap_bb[3] - cap_bb[1]
    gap = int(ENGLISH["gap_below_arabic_frac"] * short)
    line_h = int(cap_pt * ENGLISH["line_height_mult"])
    # Every card's English hangs off the deepest card's ink so it holds one
    # line: on an Al-Imran reel a card with no marks below its letters is
    # 31px shallower than one with a kasra.
    ar_drop = max(ar_bbox(t, ar_font)[3] for t in texts)

    def rows(text, lines, ar_cy):
        """(arabic bbox, [(line, baseline_y)]) for one phrase at one anchor."""
        bb = ar_bbox(text, ar_font, (cx, ar_cy))
        y0 = ar_cy + ar_drop + gap + cap_h
        return bb, [(ln, y0 + k * line_h) for k, ln in enumerate(lines)]

    def bounds(bb, base):
        """The block's (top, bottom) in px. Measured on the INK: the shadow is
        a hard 1px down-right offset, so including it would leave the top alone
        and move the solved centre by half a pixel -- and `y_offset` is the
        knob for that kind of nudge anyway."""
        bot = bb[3]
        for ln, y in base:
            bot = max(bot, PROBE.textbbox((cx, y), ln, font=en_font,
                                          anchor="ls")[3])
        return bb[1], bot

    trial = 0.5 * H
    spans = [bounds(*rows(text, lines, trial))
             for text, lines in zip(texts, en_lines)]
    if orientation == "vertical" and face_bottom is not None:
        # anchor -> block-TOP offset (near-constant across phrases: they share
        # a point size, and only the English line count moves the bottom)
        rise = trial - sorted(t for t, _ in spans)[len(spans) // 2]
        want = float(face_bottom) * H + FACE_GAP_FRAC * short
        placed_on = "chin %.3f H + %dpx" % (face_bottom, int(FACE_GAP_FRAC * short))
        ar_cy = want + rise
    else:
        # anchor -> block-CENTRE offset, measured on the median phrase
        drop = sorted((t + b) / 2.0 for t, b in spans)[len(spans) // 2] - trial
        want = BLOCK_CENTER_Y_FRAC * H
        placed_on = "frame centre %.2f H" % BLOCK_CENTER_Y_FRAC
        ar_cy = want - drop

    # The deepest phrase decides whether the block clears the signature: a
    # two-line English under a low chin is the case that runs off the frame,
    # and silently drawing type into the signature's band is worse than saying
    # so and lifting the whole block.
    deepest = max(b for _, b in spans) + (ar_cy - trial)
    overrun = deepest - BLOCK_BOTTOM_FRAC * H
    if overrun > 0:
        ar_cy -= overrun
        placed_on += ", lifted %dpx to clear %.2f H" % (overrun,
                                                        BLOCK_BOTTOM_FRAC)
    ar_cy = int(round(ar_cy)) + int(cfg["y_offset"] * k)

    out = {"pt": pt, "cap_pt": cap_pt, "ar_font": ar_font, "en_font": en_font,
           "k": k,
           "cx": cx, "ar_cy": ar_cy, "tracking": tracking, "widest": widest,
           "max_ar_w": max_ar_w, "stroke_macron": stroke, "caps": caps,
           "placed_on": placed_on, "overrun": max(0.0, overrun), "phrases": []}
    for i, (text, lines) in enumerate(zip(texts, en_lines), start=1):
        bb, base = rows(text, lines, ar_cy)
        top, bot = bounds(bb, base)
        out["phrases"].append({"i": i, "text": text, "ar_bbox": bb,
                               "english": base, "top": top, "bottom": bot})
    return out


# ---------------------------------------------------------------------------
# drawing
# ---------------------------------------------------------------------------

def with_shadow(ink, k=1):
    """The ink plus ONE hard drop shadow struck from its merged alpha, pushed
    down-right -- a lift off the footage, not an outline ring. Never under 1px
    on a smaller canvas."""
    off = max(1, round(SHADOW["offset_px"] * k))
    return hard_shadow(ink, SHADOW["color"], SHADOW["alpha"], (off, off))


def draw_layers(lay, W, H, out_dir):
    """One RGBA card per phrase: Arabic + English + the shared shadow, drawn at
    full canvas and saved cropped to its own ink. The box it came from travels
    with it, since the compositor now has to place it.
    -> [{"path", "box", "ar_w", "en_lines"}]."""
    os.makedirs(out_dir, exist_ok=True)
    report = []
    for p in lay["phrases"]:
        ink = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(ink).text(
            (lay["cx"], lay["ar_cy"]), p["text"], font=lay["ar_font"],
            fill=ARABIC["color"] + (255,), anchor="mm",
            direction="rtl", language="ar")
        for ln, y in p["english"]:
            toks = en_tokens(ln, lay["stroke_macron"], lay["caps"])
            w = en_width(toks, lay["en_font"], lay["tracking"])
            draw_en_line(ink, lay["cx"] - w / 2.0, y, toks, lay["en_font"],
                         lay["tracking"], ENGLISH["color"] + (ENGLISH["alpha"],),
                         lay["k"])
        path = os.path.join(out_dir, "phrase%d.png" % p["i"])
        card, x0, y0 = trim_to_ink(with_shadow(ink, lay["k"]))
        card.save(path)
        bb = p["ar_bbox"]
        report.append({"path": path, "box": (x0, y0),
                       "ar_w": bb[2] - bb[0],
                       "en_lines": len(p["english"])})
    return report


def radial_alpha(w, h, cx, cy, rx, ry, a_center, a_edge, ease, lo=48, hi=27):
    """An 'L' alpha ramp (a_center -> a_edge over an ellipse), built at 48x27
    and bilinearly upscaled.

    The low resolution IS the softness of this look: a full-resolution ramp
    with the same maths reads as a hard-edged gradient, because the upscale's
    bilinear interpolation is what rounds the ellipse's shoulder off. Do not
    "fix" lo/hi.
    """
    small = Image.new("L", (lo, hi), 0)
    px = small.load()
    for j in range(hi):
        for i in range(lo):
            fx = (i + 0.5) / lo * w
            fy = (j + 0.5) / hi * h
            d = min(1.0, math.sqrt(((fx - cx) / rx) ** 2 + ((fy - cy) / ry) ** 2))
            val = a_center + (a_edge - a_center) * d ** ease
            px[i, j] = max(0, min(255, int(round(val))))
    return small.resize((w, h), Image.BILINEAR)


def backing_ellipse(lay):
    """(cx, cy, rx, ry) for the backing, solved from the UNION of the phrase
    blocks -- one plate serves every card, so it has to cover the widest and
    the deepest. Both scripts are centred on `cx`, and an English line that
    does NOT wrap outruns the Arabic it sits under, so the half-width is the
    max over both rather than the Arabic's alone."""
    cx = lay["cx"]
    half = 0.0
    for p in lay["phrases"]:
        bb = p["ar_bbox"]
        half = max(half, bb[2] - cx, cx - bb[0])
        for ln, _ in p["english"]:
            half = max(half, en_width(en_tokens(ln, lay["stroke_macron"],
                                                lay["caps"]),
                                      lay["en_font"], lay["tracking"]) / 2.0)
    y0 = min(p["top"] for p in lay["phrases"])
    y1 = max(p["bottom"] for p in lay["phrases"])
    # Halfway between the Arabic line and the mean English baseline, so both
    # scripts get the same darkness: white English over a white thobe needs
    # as much as the Arabic does.
    en = [y for p in lay["phrases"] for _, y in p["english"]]
    cy = (lay["ar_cy"] + sum(en) / len(en)) / 2.0 if en else (y0 + y1) / 2.0
    return (cx, cy, half * BACKING["pad_x"],
            max(cy - y0, y1 - cy) * BACKING["pad_y"])


def grade_plate(lay, W, H, vignette, backing, dim, tmp):
    """The single black plate that seats the type: flat dim, then optionally
    a vignette and the backing behind the caption block (live footage runs
    brighter than the account's moody grade, and warm-white type over a sunlit
    thobe needs the backing to read at all). Capped so the darkest pixel is
    still footage."""
    v = GRADE["vignette"]
    combo = Image.new("L", (W, H), max(0, min(255, int(round(dim * 255)))))
    if vignette:
        combo = ImageChops.add(combo, radial_alpha(
            W, H, W / 2.0, H / 2.0, W * v["rx_frac"], H * v["ry_frac"],
            v["a_center"], v["a_edge"], v["ease"]))
    if backing:
        bcx, bcy, brx, bry = backing_ellipse(lay)
        combo = ImageChops.add(combo, radial_alpha(
            W, H, bcx, bcy, brx, bry,
            BACKING["a_center"], BACKING["a_edge"], BACKING["ease"]))
    combo = combo.point(lambda a: min(a, GRADE["cap"]))
    black = Image.new("L", (W, H), 0)
    path = os.path.join(tmp, "grade.png")
    Image.merge("RGBA", (black, black, black, combo)).save(path)
    return path


def surah_header(plate_path, surah, W, H, offset):
    """The surah's title, drawn into the grade plate: it is still for the whole
    reel and sits over the grade, so the graph needs no input of its own.
    `offset` moves it vertically only (+ lower / - higher)."""
    text = "surah%03d" % surah
    font = truetype(HEADER["font"], W // 2)
    x0, y0, x1, y1 = font.getbbox(text)
    title = Image.new("RGBA", (x1 - x0, y1 - y0), HEADER["color"] + (0,))
    ImageDraw.Draw(title).text((-x0, -y0), text, font=font,
                               fill=HEADER["color"] + (255,))
    title = title.crop(title.getbbox())      # the font's box adds bearings
    w = round(W * HEADER["w_frac"])
    title = title.resize((w, round(title.height * w / title.width)),
                         Image.LANCZOS)
    top = int(H * HEADER["top_frac"]) + int(offset)
    if not 0 <= top <= H - title.height:
        raise SystemExit("surah_header_offset %s puts the title off the frame: "
                         "it can be %d to %d" % (offset, int(offset) - top,
                         int(offset) - top + H - title.height))
    ink = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ink.alpha_composite(title, ((W - w) // 2, top))
    plate = Image.open(plate_path)
    plate.alpha_composite(with_shadow(ink))
    plate.save(plate_path)


def signature_card(text, font_path, W, H, tmp, offset, k, scale):
    """`offset` moves the line vertically only (+ lower / - higher); the
    signature is ALWAYS horizontally centered -- no x knob on purpose.
    `scale` multiplies the house size.

    -> (path, x, y), cropped to its own ink like the caption cards. It is the
    one overlay up for the WHOLE reel, so a full-canvas plate for ~200x27px of
    type would cost the most of any of them: 13.1s -> 10.1s CPU and 371 -> 220
    MB peak RSS on a 23s reel."""
    size = int(min(W, H) * SIGNATURE_SIZE_FRAC * scale)
    font = ImageFont.truetype(font_path, max(int(12 * k), size))
    bbox = PROBE.textbbox((0, 0), text, font=font)
    ink = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(ink).text(
        (W // 2 - (bbox[2] - bbox[0]) // 2 - bbox[0],
         int(H * SIGNATURE_Y_FRAC) - (bbox[3] - bbox[1]) // 2 - bbox[1]
         + int(offset * k)),
        text, font=font, fill=(255, 255, 255, 255))
    card = with_shadow(ink, k)
    card.putalpha(card.getchannel("A").point(
        lambda a: int(round(a * SIGNATURE_ALPHA))))
    card, x0, y0 = trim_to_ink(card)
    path = os.path.join(tmp, "signature.png")
    card.save(path)
    return path, x0, y0


# ---------------------------------------------------------------------------
# transition schedule
# ---------------------------------------------------------------------------

def schedule(phrases, dur, transition, lead):
    """One (t_in, d_in, t_out, d_out) per card. Cards change over in fixed
    position and strictly in sequence: the outgoing card fades to nothing over
    half of `transition`, then the incoming card fades up over the other half,
    so no frame shows two cards. A later card is half up on its first word's
    onset. No slide, no scale, no per-word reveal.

    The offsets were tuned once on the reference reels:
      0.05  the FIRST card is up a hair before its own first word, so the frame
            is never empty on the word onset;
      0.02  a non-last card with a clean pause after it holds a beat past its
            last word;
      0.15  the LAST card starts leaving before its last word ends, so it is
            gone INTO the tail fade rather than cut off by it.

    `lead` brings every later card in that many seconds earlier and moves its
    predecessor's latest exit with it, so the two fades still never overlap:
    at 0 a card is half up on its first word, at transition/4 fully up.
    """
    n = len(phrases)
    f = transition / 2.0
    out = []
    for i, ph in enumerate(phrases):
        t_in = (max(0.0, ph["start"] - 0.05) if i == 0
                else ph["start"] - f / 2 - lead)
        t_out = (min(dur - f, ph["end"] - 0.15) if i == n - 1
                 else min(ph["end"] + 0.02,
                          phrases[i + 1]["start"] - 1.5 * f - lead))
        out.append((t_in, f, t_out, f))
    return out


# ---------------------------------------------------------------------------
# the filtergraph
# ---------------------------------------------------------------------------

def reframe(orientation, info, crop):
    """The source -> canvas decision, made once and printed. -> (crop, note)

    A source already on the target's side of square is cover-scaled -- written
    on directly, nothing to solve. One on the WRONG side needs a reviewed
    window, not a blind centre crop that would saw the reciter in half, so it
    is refused and sent to pipeline/crop.py, which is where the caption anchor
    has to come from anyway.
    """
    if crop:
        return crop, "crop %dx%d+%d+%d" % (crop["w"], crop["h"],
                                           crop["x"], crop["y"])
    portrait = info["height"] >= info["width"]
    if (orientation == "vertical") != portrait:
        raise SystemExit(
            "this source is %dx%d and the reel is %s, so it needs a reviewed "
            "`crop:` -- a blind centre crop would cut the reciter. Solve it "
            "with\n    python3 pipeline/crop.py "
            "<config> --write --annotate /tmp/crop.png\nwhich writes `crop:` "
            "and `%s:` together."
            % (info["width"], info["height"], orientation,
               "face_bottom" if orientation == "vertical" else "x_offset"))
    return None, "cover-scaled (source already %s)" % (
        "portrait" if portrait else "landscape")


def build_graph(src, dur, crop, W, H, grade_png, cards, sched, sig=None,
                portrait=False):
    """-> (filter_complex, input argv). Inputs: [0]=source, [1]=grade plate,
    [2..]=one card per phrase, then the signature (last, so dropping it cannot
    shift any other index).

    The grade plate is genuinely full-canvas; every other overlay arrives
    cropped to its own ink and is PLACED at the box it came from. Each card is
    also gated to its own alpha window widened by a frame either side, so the
    enable can only ever switch on frames the card was already fully
    transparent for.

    Only the cards are looped, because only they fade: `fade` needs a frame
    at every timestamp to ramp over. The grade plate and the signature never
    change, so each is ONE frame that overlay's default eof_action=repeat
    holds for the whole reel. The output's `-t` bounds the looped cards.
    """
    argv = ["-ss", "0.000", "-t", "%.3f" % dur, "-i", src, "-i", grade_png]
    for c in cards:
        argv += ["-framerate", str(FPS), "-loop", "1", "-i", c["path"]]
    if sig:
        argv += ["-i", sig[0]]

    parts = ["[0:v]%s,setsar=1,fps=%d,format=rgba[bg];"
             "[1:v]format=rgba[grd];[bg][grd]overlay=0:0:format=auto[b0]"
             % (source_chain(crop, W, H), FPS)]
    base = "b0"
    for i, ((t_in, d_in, t_out, d_out), c) in enumerate(zip(sched, cards)):
        parts.append(";[%d:v]format=rgba,"
                     "fade=t=in:st=%.3f:d=%s:alpha=1,"
                     "fade=t=out:st=%.3f:d=%s:alpha=1[c%d]"
                     % (i + 2, t_in, d_in, t_out, d_out, i + 1))
        parts.append(";[%s][c%d]overlay=%d:%d:format=auto"
                     ":enable='between(t,%.3f,%.3f)'[b%d]"
                     % (base, i + 1, c["box"][0], c["box"][1],
                        max(0.0, t_in - 1.0 / FPS), t_out + d_out + 1.0 / FPS,
                        i + 1))
        base = "b%d" % (i + 1)
    if sig:
        sidx = 2 + len(cards)
        parts.append(";[%d:v]format=rgba[sg];[%s][sg]overlay=%d:%d:"
                     "format=auto[sig]" % (sidx, base, sig[1], sig[2]))
        base = "sig"
    # whole-frame fade from/to black, mirroring the audio fades (all 3 refs)
    parts.append(";[%s]fade=t=in:st=0:d=%s,fade=t=out:st=%.3f:d=%s%s,"
                 "format=yuv420p[vout]"
                 % (base, FADE_IN_S, dur - FADE_OUT_S, FADE_OUT_S,
                    "," + PORTRAIT_PAD if portrait else ""))
    return "".join(parts), argv


# ---------------------------------------------------------------------------
# the style entry point
# ---------------------------------------------------------------------------

def render(plan):
    cfg, info = plan["cfg"], plan["info"]
    src, tmp = plan["src"], plan["tmp"]
    phrases, english = plan["arabic"], plan["english"]
    orientation = cfg["style"]
    audio = start_audio(src, info["duration"], tmp)
    # A portrait delivery of a landscape canvas composes small and pads
    # inside this one graph; the `vertical` canvas is already 1080x1920.
    geo = geometry(orientation, plan.get("portrait"))
    W, H = geo["W"], geo["H"]
    portrait = geo["k"] != 1
    dur = info["duration"]

    crop, note = reframe(orientation, info, cfg.get("crop"))
    face_bottom = cfg.get("face_bottom")
    lay = layout(orientation, phrases, english, cfg, face_bottom, geo)

    print("      %dx%d | %s" % (W, H, note))
    if portrait:
        print("      portrait delivery: composed at %dx%d, then %s (in-graph)"
              % (W, H, PORTRAIT_PAD))
    print("      arabic: %s @ %dpt (nominal %d, widest raw %dpx, cap %dpx) | "
          "english: %s @ %dpt"
          % (cfg["arabic_font"], lay["pt"],
             int(ARABIC["nominal_pt"] * cfg["arabic_scale"] * geo["k"]),
             lay["widest"],
             lay["max_ar_w"], cfg["english_font"], lay["cap_pt"]))
    print("      block x=%d (%.3f W), Arabic anchor y=%d (%.3f H) -- on %s"
          % (lay["cx"], lay["cx"] / float(W), lay["ar_cy"],
             lay["ar_cy"] / float(H), lay["placed_on"]))
    if orientation == "vertical" and face_bottom is None:
        print("      no `face_bottom:` -- the block is centred on the frame "
              "and may land on the reciter. crop.py --write measures it.")
    if lay["overrun"] > 0:
        print("! the caption block ran %dpx past %.2f H and the whole block "
              "was lifted to clear the signature. His chin is low in this "
              "window, or a card's English wraps to more lines than the rest "
              "-- check the render before accepting it."
              % (lay["overrun"], BLOCK_BOTTOM_FRAC), file=sys.stderr)

    rep = draw_layers(lay, W, H, os.path.join(tmp, "overlays"))
    for r, p in zip(rep, lay["phrases"]):
        print("      phrase%d: ar_w=%dpx en_lines=%d block %d..%d "
              "(%.3f..%.3f H)"
              % (p["i"], r["ar_w"], r["en_lines"], p["top"], p["bottom"],
                 p["top"] / float(H), p["bottom"] / float(H)))

    grade_png = grade_plate(lay, W, H, cfg["vignette"], cfg["backing"],
                            cfg["dim"], tmp)
    if cfg["surah_header"]:
        surah_header(grade_png, plan["surah"], W, H,
                     cfg["surah_header_offset"])
    sig = (signature_card(cfg["signature"],
                          ENGLISH_FONTS[cfg["english_font"]]["path"], W, H,
                          tmp, cfg["signature_offset"], geo["k"],
                          cfg["signature_scale"])
           if cfg["signature"] else None)
    sched = schedule(phrases, dur, cfg["caption_transition"],
                     cfg["caption_lead"])

    fc, in_argv = build_graph(src, dur, crop, W, H, grade_png, rep, sched,
                              sig, portrait)

    out = plan["out"]
    print("      " + " | ".join(
        "P%d in@%.2f out@%.2f" % (i + 1, ti, to)
        for i, (ti, _, to, _) in enumerate(sched)))
    encode(in_argv, fc, dur, out, plan.get("meta"), tmp, orientation, audio)
    print("      %s | %dx%d%s | %s"
          % (os.path.relpath(out, ROOT), W, H,
             " padded to %dx%d" % (PORTRAIT_W, PORTRAIT_H) if portrait else "",
             note))
