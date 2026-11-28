"""tests/graph_parity.py -- the golden parity gate for render_bars + fx.

    tools/render-venv/bin/python tests/graph_parity.py
    tools/render-venv/bin/python tests/graph_parity.py --bless

AGENTS.md invariant 2: a look change is an owner decision and never a
refactor side-effect. This rebuilds the at-tawbah-128-128 graph -- the useful
case because it exercises a wipe card, crossfade cards, a two-line card and a
single-line card in one graph -- and diffs it filter by filter against
tests/golden/bars-filtergraph.txt. The `--vertical` graph is a second code
path (the look composed at the portrait width, render_bars.geometry), so the
same recipe is pinned again with portrait=True in
tests/golden/bars-portrait-filtergraph.txt.

The graph text carries every number that decides a pixel (geometry, sigmas,
gains, fade times, each caption layer's ink box and enable window). The input
argv is fixtured beside each (tests/golden/bars-argv.txt,
bars-portrait-argv.txt), one argument per
line with the per-run overlay directory written as TMP: it is the rest of
tools/render_gpu's input spec -- input order, `-t`, `-framerate`,
`-stream_loop` -- and a refactor can move one silently. The pixels the
graph makes are pinned by tests/gpu_parity.py.

    NO ARABIC IS TYPED HERE. The caption text is read out of
    tests/golden/at-tawbah-128-128.yaml, the recipe the golden was recorded
    against (a first-generation clip config, kept verbatim as data).

The recipe, recovered from the golden:
x_offset -384 (0.30 W of the 1920 canvas), dur 23.720, crop 48,30,1280x720,
tint (191,140,54) recovered from the golden's glow scalars via rr/0.35*255,
every switch on. The graph is the picture only: the sound is
render_common.start_audio's. The style burns no signature, so there is none
to set.
"""
import argparse
import difflib
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# Drop any cached bytecode for pipeline/ BEFORE importing it. CPython
# validates a .pyc against (source mtime IN WHOLE SECONDS, source size), so
# an edit that changes neither -- a constant tweaked from 0.35 to 0.36, then
# tweaked back within the same second -- loads the stale .pyc and this gate
# reports on code that is not on disk. Caught exactly that way while checking
# that the gate could fail at all. A check that can pass spuriously is worse
# than no check, and the cache is gitignored, so just remove it.
shutil.rmtree(os.path.join(ROOT, "pipeline", "__pycache__"), ignore_errors=True)
sys.dont_write_bytecode = True

sys.path.insert(0, os.path.join(ROOT, "pipeline"))

try:
    import yaml
except ImportError:
    sys.exit("PyYAML not available -- run under tools/render-venv "
             "(install.py builds it)")

import render_bars as RB  # noqa: E402

CLIP = os.path.join(HERE, "golden", "at-tawbah-128-128.yaml")
GOLDEN = os.path.join(HERE, "golden")

DUR = 23.720
X_OFFSET = -384
CROP = {"x": 48, "y": 30, "w": 1280, "h": 720}
TINT_RGB = (191, 140, 54)


def phrases_from_clip():
    """The archived recipe's cards, in this pipeline's phrase shape.

    ar1/ar2 are the two caption lines as that config spelled them, so
    the split is carried over as `line_split` (words on line 1) rather than
    left to the auto balancer -- the fixture must pin the layout it recorded,
    not re-derive it."""
    doc = yaml.safe_load(open(CLIP, encoding="utf-8"))
    out = []
    for p in doc["phrases"]:
        if "ar" in p:
            text, split = p["ar"], None
        else:
            text = p["ar1"] + " " + p["ar2"]
            split = len(p["ar1"].split())
        ph = {"text": text, "start": float(p["t0"]), "end": float(p["t1"])}
        if split:
            ph["line_split"] = split
        out.append(ph)
    return out


def build(portrait):
    """-> (filtergraph, argv text) for the fixture clip."""
    phrases = phrases_from_clip()
    on = RB.switches(None)
    lay = RB.layout(phrases, X_OFFSET, 0, RB.geometry(portrait))
    with tempfile.TemporaryDirectory(prefix="graph-parity-") as tmp:
        rep = RB.draw_layers(lay, RB.predraw_color(TINT_RGB),
                             os.path.join(tmp, "overlays"))
        sched, _cuts = RB.schedule(phrases, DUR)
        fc, argv = RB.build_graph(
            "SOURCE", DUR, CROP, rep, sched, [c / 255.0 for c in TINT_RGB],
            on, "SNOW", "SCRIM", ["HEATX", "HEATY"],
            portrait=portrait)
        return fc, "\n".join(a.replace(tmp, "TMP") for a in argv)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bless", action="store_true",
                    help="record the current graph as the fixture. An OWNER "
                         "decision: it declares the look change intended.")
    a = ap.parse_args(argv)

    assert not RB.switches(None)["grade"]
    assert RB.switches({"grade": True})["grade"]
    assert RB.switches(None, {"brightness": -0.05})["grade"]
    assert not RB.switches({"grade": False}, {"brightness": -0.05})["grade"]
    ok = True
    # One filter per line so a diff points at the stage that moved; the
    # emitted graph is a single ';'-joined line and would diff as "everything".
    checks = []
    for portrait, stem in ((False, "bars"), (True, "bars-portrait")):
        fc, args = build(portrait)
        checks += [(os.path.join(GOLDEN, stem + "-filtergraph.txt"), fc, ";",
                    stem + " filtergraph"),
                   (os.path.join(GOLDEN, stem + "-argv.txt"), args, "\n",
                    stem + " input argv")]
    for path, got, sep, what in checks:
        rel = os.path.relpath(path, ROOT)
        if a.bless:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(got + "\n")
            print("blessed %s (%d chars)" % (rel, len(got)))
            continue
        if not os.path.exists(path):
            ok = False
            print("FAIL  %s fixture %s is missing; record it with --bless."
                  % (what, rel), file=sys.stderr)
            continue
        want = open(path, encoding="utf-8").read().rstrip("\n")
        if got == want:
            print("OK  %s matches %s (%d chars)" % (what, rel, len(got)))
            continue
        ok = False
        print("FAIL  the emitted %s no longer matches %s.\n"
              "      If the change was intended, re-render a reel, check the "
              "PSNR, then --bless.\n" % (what, rel), file=sys.stderr)
        for ln in difflib.unified_diff(want.split(sep), got.split(sep),
                                       "fixture", "emitted", lineterm=""):
            print(ln, file=sys.stderr)
    return 0 if ok else 1

if __name__ == "__main__":
    sys.exit(main())
