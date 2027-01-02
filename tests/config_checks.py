"""Authoring checks that must fail before backend imports or config writes."""
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "pipeline"))
import align
import generate as G


class ConfigChecks(unittest.TestCase):
    def test_discovered_group_total_before_write(self):
        raw = ("input: /unused.mp4\ntrim: [0, 1]\n"
               "groups: [{n_words: 1}]\n")
        with tempfile.TemporaryDirectory(prefix="zzreva-config-") as tmp:
            path = pathlib.Path(tmp) / "zzreva-discovered.yaml"
            path.write_text(raw)
            with patch.object(G, "load_whisper_window", return_value=([], None)), \
                 patch.object(G, "require_whisper", return_value="unused"), \
                 patch.object(G, "identify_verse_span", return_value={
                     "surah": 49, "ayah_start": 4, "ayah_end": 5}), \
                 patch.object(align, "aligner", side_effect=AssertionError(
                     "validation must precede backend loading")):
                with self.assertRaisesRegex(ValueError, "groups cover"):
                    align.align(str(path))
            self.assertEqual(path.read_text(), raw)

    def test_reel_keys_refused_at_load(self):
        span = "surah: 112\nayah_end: 4\n"
        rec = span + "recitation: [[0, 6], [5, 14]]\n"
        with tempfile.TemporaryDirectory(prefix="zzreva-config-") as tmp:
            path = pathlib.Path(tmp) / "zzreva-keys.yaml"
            for raw, msg in (
                    ("backing: 'false'\n", "backing must be true or false"),
                    ("surah_header: 59\n", "surah_header must be true or"),
                    ("style: horizontal\nsurah_header: true\n",
                     "surah_header is for vertical"),
                    ("surah_header_offset: low\n",
                     "surah_header_offset must be px"),
                    ("style: horizontal\nsurah_header_offset: 40\n",
                     "surah_header_offset is for vertical"),
                    ("caption_lead: .inf\n", "caption_lead must be"),
                    ("signature_scale: 0\n", "signature_scale must be"),
                    (rec, "recitation needs groups"),
                    (span + "recitation: [[0, 15]]\ngroups: [{n_words: 16}]\n",
                     "runs past the span's 15 words"),
                    (span + "recitation: [[0, 5], [7, 14]]\n"
                     "groups: [{n_words: 14}]\n", r"never says word\(s\) 6"),
                    (rec + "groups: [{n_words: 4}, {n_words: 4}, "
                     "{n_words: 9}]\n", r"after recitation run\(s\) 0")):
                path.write_text(raw)
                with self.subTest(msg), self.assertRaisesRegex(SystemExit,
                                                               msg):
                    G.load_config(str(path))
            path.write_text(rec + "groups: [{n_words: 7}, {n_words: 10}]\n")
            self.assertEqual(G.load_config(str(path))["recitation"],
                             [[0, 6], [5, 14]])


if __name__ == "__main__":
    unittest.main()
