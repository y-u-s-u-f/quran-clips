"""Caption layout and building checks the frame goldens do not reach."""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "pipeline"))
import generate as G
import render_text as RT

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


if __name__ == "__main__":
    unittest.main()
