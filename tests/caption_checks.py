"""Caption layout and building checks the frame goldens do not reach."""
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "pipeline"))
import generate as G
import render_text as RT
from PIL import Image

WORDS = G.spoken_words(G.fetch_verses(112, 1, 4))


class CaptionChecks(unittest.TestCase):
    def test_english_line_holds_across_ink_depths(self):
        # word 3 has no marks below its letters, word 6 does
        phrases = [{"text": WORDS[i]} for i in (3, 6)]
        english = [{"text": "One"}, {"text": "Two"}]
        for style, portrait in (("horizontal", False), ("vertical", False),
                                ("horizontal", True)):
            lay = RT.layout(style, phrases, english,
                            dict(G.DEFAULTS, style=style), None,
                            RT.geometry(style, portrait))
            depths = {p["ar_bbox"][3] for p in lay["phrases"]}
            self.assertGreater(len(depths), 1)
            self.assertEqual(len({p["english"][0][1]
                                  for p in lay["phrases"]}), 1, style)

    def test_ornaments_survive_a_suppressed_card(self):
        stamps = [{"start": float(i), "end": i + 0.8}
                  for i in range(len(WORDS))]
        arabic, english = G.apply_groups(
            stamps, WORDS, [{"n_words": n} for n in (4, 2, 4, 5)], 15.0,
            range(len(WORDS)))
        arabic, _ = G.suppress_windows(arabic, english, [[4.0, 6.0]])
        arabic = G.append_verse_numbers(arabic, G.fetch_verses(112, 1, 4))
        self.assertEqual([c["text"].split()[-1] for c in arabic],
                         [G.verse_end_marker(a) for a in (1, 3, 4)])

    def test_restart_keeps_ornaments_on_the_span(self):
        # he stops after word 12 of ayah 4 and restarts from word 11
        verses = G.fetch_verses(112, 1, 4)
        words, index = G.reel_words(
            verses, dict(G.DEFAULTS, recitation=[[0, 12], [11, 14]]))
        self.assertEqual(index, list(range(13)) + list(range(11, 15)))
        self.assertEqual(words, [WORDS[i] for i in index])
        stamps = [{"start": float(i), "end": i + 0.8}
                  for i in range(len(words))]
        arabic, _ = G.apply_groups(
            stamps, words, [{"n_words": n} for n in (4, 2, 4, 3, 4)], 17.0,
            index)
        arabic = G.append_verse_numbers(arabic, verses)
        mark = G.verse_end_marker
        self.assertEqual([c["text"].split()[-1] for c in arabic],
                         [mark(1), mark(2), mark(3), WORDS[12], mark(4)])

    def test_lead_keeps_fades_apart(self):
        # a breath, then a long rest
        phrases = [{"start": 0.5, "end": 1.8}, {"start": 2.0, "end": 3.0},
                   {"start": 9.0, "end": 10.0}]
        for lead in (0.0, 0.15, 0.3):
            sched = RT.schedule(phrases, 12.0, 0.6, lead)
            self.assertAlmostEqual(sched[1][0], 2.0 - 0.15 - lead)
            for (_, _, t_out, d_out), (t_in, _, _, _) in zip(sched,
                                                            sched[1:]):
                self.assertLessEqual(t_out + d_out, t_in + 1e-9, lead)

    def test_surah_header_offset(self):
        with tempfile.TemporaryDirectory(prefix="zzreva-header-") as tmp:
            path = str(pathlib.Path(tmp) / "plate.png")

            def box(offset):
                Image.new("RGBA", (1080, 1920), (0, 0, 0, 0)).save(path)
                RT.surah_header(path, 59, 1080, 1920, offset)
                with Image.open(path) as im:
                    return im.getbbox()
            x0, y0, x1, y1 = box(0)
            self.assertEqual(box(40), (x0, y0 + 40, x1, y1 + 40))
            self.assertEqual(box(-40), (x0, y0 - 40, x1, y1 - 40))
            for offset in (-400, 1900):
                with self.assertRaisesRegex(SystemExit, "off the frame"):
                    box(offset)


if __name__ == "__main__":
    unittest.main()
