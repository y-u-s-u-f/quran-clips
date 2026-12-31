"""tests/window_checks.py -- a transcript of part of a source, and its readers.

    tools/render-venv/bin/python tests/window_checks.py

No model: the ASR is a stub that reports where the audio is loud, so the times
a windowed transcript carries are checked against the sound itself.
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "pipeline"))
import align  # noqa: E402
import generate as G  # noqa: E402
import transcribe as T  # noqa: E402

LENGTH = 40           # seconds of source, silent but for one tone
TONE = 12.0, 13.0

STUB = r"""
import array, json, sys, wave
wav, out, model = sys.argv[1:]
with wave.open(wav) as f:
    rate, pcm = f.getframerate(), array.array("h", f.readframes(f.getnframes()))
loud = [i / rate for i, s in enumerate(pcm) if abs(s) > 1000]
said = [{"t0": loud[0], "t1": loud[-1]}] if loud else []
json.dump({"words": [{"w": "x", "p": 1.0, **s} for s in said],
           "backend": "stub", "model": model,
           "segments": [{"text": "x", **s} for s in said]}, open(out, "w"))
"""


class Reached(Exception):
    """align.py got as far as loading its model."""


class Window(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.media = tempfile.TemporaryDirectory()
        cls.src = os.path.join(cls.media.name, "source.wav")
        subprocess.run([G.FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                        "aevalsrc='between(t,%s,%s)*sin(2500*t)':s=16000:d=%d"
                        % (*TONE, LENGTH), cls.src], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.media.cleanup()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        shutil.copy(self.src, self.dir)
        self.json = os.path.join(self.dir, "whisper.json")
        self.out = io.StringIO()
        extract = patch.object(T, "extract_wav", wraps=T.extract_wav)
        for p in (patch.object(T, "ROOT", self.dir),
                  patch.object(T, "_SNIPPETS", {"stub": STUB}),
                  patch.object(T, "backend", lambda: "stub"),
                  patch.object(T, "model_for", lambda name: "stub"),
                  patch.object(T, "interpreter", lambda name: sys.executable),
                  contextlib.redirect_stdout(self.out)):
            p.__enter__()
            self.addCleanup(p.__exit__, None, None, None)
        self.heard = extract.start()
        self.addCleanup(extract.stop)

    def run_it(self, *args):
        """transcribe.py's own command line -> (whisper.json, whether the ASR
        ran for it)."""
        before = self.heard.call_count
        T.main([self.dir, *args])
        with open(self.json, encoding="utf-8") as f:
            return json.load(f), self.heard.call_count > before

    def raw(self):
        with open(self.json, "rb") as f:
            return f.read()

    # --- what a window writes

    def test_stamp_and_source_clock(self):
        whole, _ = self.run_it()
        self.assertNotIn("window", whole)
        os.remove(self.json)
        part, _ = self.run_it("--window", "0:10-0:14")
        self.assertEqual(part["window"], [5.0, 19.0])
        for data in (whole, part):
            for x in data["words"] + data["segments"]:
                self.assertAlmostEqual(x["t0"], TONE[0], delta=0.01)
                self.assertAlmostEqual(x["t1"], TONE[1], delta=0.01)
        with open(os.path.join(self.dir, "whisper.srt"),
                  encoding="utf-8") as f:
            self.assertIn("00:00:12,", f.read())
        self.assertIn("recitation:", self.out.getvalue())

    def test_a_segment_stays_inside_the_trim_it_opens(self):
        with open(self.json, "w", encoding="utf-8") as f:
            json.dump({"words": [{"t0": 0.07, "t1": 1.0}], "segments": []}, f)
        T.stamp_window(self.json, 5.14 - 5.0, None)
        with open(self.json, encoding="utf-8") as f:
            self.assertGreaterEqual(json.load(f)["words"][0]["t0"], 0.21)

    def test_window_at_the_ends(self):
        self.run_it()
        whole = self.raw()
        os.remove(self.json)
        self.run_it("--window", "3-300")   # with its padding, all of it
        self.assertEqual(self.raw(), whole)
        os.remove(self.json)
        data, _ = self.run_it("--window", "11-36")
        self.assertEqual(data["window"], [6.0, None])
        self.assertTrue(G.transcript_covers(data, 11.0, None))
        self.assertFalse(G.transcript_covers(data, 5.0, 30.0))

    def test_past_the_end_or_silent(self):
        self.run_it("--window", "10-14")
        kept = self.raw()
        for window, msg in (("41-50", r"starts at 41\.00s .* ends at 40\.00s"),
                            ("25-30", r"no words heard in \[20\.00, 35\.00\]")):
            with self.subTest(window), self.assertRaisesRegex(SystemExit, msg):
                self.run_it("--window", window)
            self.assertEqual(self.raw(), kept)
            self.assertEqual(sorted(os.listdir(self.dir)),
                             ["source.wav", "whisper.json", "whisper.srt"])

    def test_bad_window(self):
        for spec, want in (("90-100.5", (90.0, 100.5)),
                           ("1:30-1:02:03", (90.0, 3723.0))):
            self.assertEqual(T.parse_window(spec), want)
        for spec in ("10", "14-10", "10-10", "a-b", "1-2-3", "10-", "nan-5",
                     "1:x-2:00"):
            err = io.StringIO()
            with self.subTest(spec), contextlib.redirect_stderr(err), \
                    self.assertRaises(SystemExit):
                self.run_it("--window", spec)
            self.assertIn("is not A-B", err.getvalue())
        self.assertFalse(os.path.exists(self.json))

    # --- what an existing transcript answers

    def test_reuse(self):
        for args, ran, window in (
                (("--window", "10-14"), True, [5.0, 19.0]),
                (("--window", "10-14"), False, [5.0, 19.0]),
                (("--window", "7-18"), False, [5.0, 19.0]),
                (("--window", "10-14", "--force"), True, [5.0, 19.0]),
                (("--window", "10-20"), True, [5.0, 25.0]),
                ((), True, None),
                ((), False, None),
                (("--window", "10-14"), False, None),
                (("--force",), True, None)):
            with self.subTest(args):
                data, did = self.run_it(*args)
                self.assertEqual((did, data.get("window")), (ran, window))

    def test_force_keeps_a_whole_transcript(self):
        self.run_it()
        whole = self.raw()
        with self.assertRaisesRegex(SystemExit, "move it aside"):
            self.run_it("--window", "10-14", "--force")
        self.assertEqual(self.raw(), whole)

    # --- who may read it

    def config(self, **keys):
        path = os.path.join(self.dir, "zzreva-window.yaml")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"output": os.path.join(self.dir, "out.mp4"), **keys}, f)
        return path

    def align(self, **keys):
        with patch.object(G, "ROOT", self.dir), \
             patch.object(align, "aligner", side_effect=Reached), \
             patch.dict(sys.modules, ctc_forced_aligner=unittest.mock.Mock()):
            align.align(self.config(**keys))

    def generate(self, **keys):
        with patch.object(G, "trim_media", return_value="unused"), \
             patch.object(G, "get_video_info", return_value={
                 "width": 16, "height": 16, "duration": 6.0}):
            G.run_config(self.config(**keys), verify_only=True)

    def test_a_reel_outside_the_window_is_refused(self):
        span = {"surah": 112, "ayah_end": 1}
        for name, read, keys, args in (
                ("restart repair", self.align, {**span, "trim": [22, 28]},
                 ["--window", "22.00-28.00"]),
                ("one edge out", self.align, {**span, "trim": [10, 19.5]},
                 ["--window", "10.00-19.50"]),
                ("whole source", self.align, span, []),
                ("open end", self.align, {**span, "trim": [10]}, []),
                ("span discovery", self.align, {"trim": [22, 28]},
                 ["--window", "22.00-28.00"]),
                ("no align.json", self.generate, {**span, "trim": [22, 28]},
                 ["--window", "22.00-28.00"])):
            with self.subTest(name):
                self.run_it("--window", "10-14", "--force")
                with self.assertRaisesRegex(SystemExit, "heard only") as e:
                    read(**keys)
                self.assertTrue(str(e.exception).endswith(" ".join(
                    ["python3 pipeline/transcribe.py", self.dir, *args])))

    def test_the_command_it_names_is_enough(self):
        reel = {"surah": 112, "ayah_end": 1, "trim": [11, 20]}
        self.run_it("--window", "10-14")
        with self.assertRaises(SystemExit) as e:
            self.align(**reel)
        self.run_it(*str(e.exception).split(self.dir)[-1].split())
        with self.assertRaises(Reached):
            self.align(**reel)

    def test_a_named_restart_needs_no_transcript(self):
        self.run_it("--window", "10-14")
        with self.assertRaises(Reached):
            self.align(surah=112, ayah_end=1, trim=[22, 28],
                       recitation=[[0, 3], [2, 3]],
                       groups=[{"n_words": 4, "english": "a"},
                               {"n_words": 2, "english": "b"}])


class Restarts(unittest.TestCase):
    """The words are sliced from the mushaf, as Whisper would say them."""

    def repeats(self, *cuts, ayah=(20, 52)):
        """find_repeats over segments holding words [a, b) of the ayah, one
        every 10s."""
        words = G.spoken_words(G.fetch_verses(*ayah, ayah[1]))
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "whisper.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"segments": [
                    {"t0": 10.0 * i, "t1": 10.0 * i + 9,
                     "text": " ".join(words[a:b])}
                    for i, (a, b) in enumerate(cuts)]}, f)
            return words, align.find_repeats(path, 0.0)

    def times(self, *cuts):
        return [r[:2] for r in self.repeats(*cuts)[1]]

    def test_utterances_cut_at_different_words(self):
        self.assertEqual(self.times((0, 3), (3, 8), (0, 8), (8, 11)),
                         [(0.0, 20.0)])
        self.assertEqual(self.times((0, 8), (0, 3), (3, 8)), [(0.0, 10.0)])
        self.assertEqual(self.times((0, 3), (3, 8), (0, 5), (5, 8)),
                         [(0.0, 20.0)])
        words, found = self.repeats((0, 3), (3, 8), (0, 8))
        timed = [{"start": 20.0 + i, "end": 21.0 + i} for i in range(11)]
        self.assertEqual(align.apply_repeats(timed, found, words),
                         [(0, 20.0, 0.0)])

    def test_one_segment_each(self):
        self.assertEqual(self.times((0, 1), (0, 1)), [(0.0, 10.0)])

    def test_a_segment_with_no_words_starts_no_utterance(self):
        none = (0, 0)
        for cuts, want in (
                ((none, (0, 8), (0, 8)), (10.0, 20.0)),
                ((none, none, none, (0, 8), (0, 8)), (30.0, 40.0)),
                (((0, 8), none, (0, 8)), (0.0, 20.0)),
                (((0, 3), none, (3, 8), none, (0, 8)), (0.0, 40.0))):
            with self.subTest(cuts):
                self.assertEqual(self.times(*cuts), [want])

    def test_each_restart_matches_once(self):
        half = (0, 3), (3, 8)
        self.assertEqual(self.times(*half, *half, (0, 3)), [(0.0, 20.0)])
        self.assertEqual(self.times(*half, *half, *half),
                         [(0.0, 20.0), (20.0, 40.0)])
        self.assertEqual(self.times((0, 8), (0, 8), (0, 8)),
                         [(0.0, 10.0), (10.0, 20.0)])

    def test_short_loops_and_near_misses(self):
        self.assertEqual(self.times((0, 1), (1, 3), (0, 3)), [])
        self.assertEqual(self.times((0, 3), (3, 8), (0, 7)), [])
        self.assertEqual(self.times((0, 8), (8, 11), (0, 8)), [])

    def test_a_repeat_the_mushaf_holds_moves_nothing(self):
        # 4:137 is the one ayah that says four words twice running.
        words, found = self.repeats((2, 4), (4, 6), (6, 10), ayah=(4, 137))
        self.assertEqual([r[:2] for r in found], [(0.0, 20.0)])
        timed = [{"start": 5.0 * i, "end": 5.0 * i + 4} for i in range(18)]
        self.assertEqual(align.apply_repeats(timed, found, words[2:]), [])


if __name__ == "__main__":
    unittest.main(warnings="ignore")
