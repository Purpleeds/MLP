"""Quick checks of the file-name / lyrics parsing in mlp_tune.py: python -m unittest training/test_mlp_tune.py"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import json  # noqa: E402
import tempfile  # noqa: E402

import mlp_tune  # noqa: E402
from mlp_tune import merge_shared, parse_lrc, parse_subtitles, strip_ids  # noqa: E402


class Names(unittest.TestCase):
    def test_download_ids_are_removed(self):
        for raw, want in [
            ("Kenshi Yonezu - Lemon [31GFU3]", "Kenshi Yonezu - Lemon"),
            ("Kenshi Yonezu - Lemon [31GFU3] 1733456789", "Kenshi Yonezu - Lemon"),
            ("Kenshi Yonezu - Lemon [31GFU3]_123", "Kenshi Yonezu - Lemon"),
            ("YOASOBI - Idol [ZRtdQ81jPUQ]", "YOASOBI - Idol"),
            ("ピノキオピー - 神っぽいな [EHBFKhLUVig] 2", "ピノキオピー - 神っぽいな"),
            ("Artist - Song 20241206153000", "Artist - Song"),
        ]:
            self.assertEqual(strip_ids(raw), want)

    def test_real_parts_stay(self):
        for name in ["Artist - Song (feat. Someone)", "Prince - 1999", "Artist - Song (2019)", "Artist - Song [MV]", "Artist - Song (Remix)"]:
            self.assertEqual(strip_ids(name), name)


class Lyrics(unittest.TestCase):
    def test_lrc(self):
        lines = parse_lrc("[ti:x]\n[00:01.00]one two\n[00:03.50]<00:03.50>three\n[00:05.00]\n", 60_000)
        self.assertEqual([(l["start"], l["end"], l["text"]) for l in lines], [(1000, 3450, "one two"), (3500, 4950, "three")])

    def test_srt(self):
        srt = "1\n00:00:03,200 --> 00:00:06,950\n<i>♪ Hello there ♪</i>\n\n2\n00:00:07,000 --> 00:00:10,500\nsecond\nline\n"
        self.assertEqual([(l["start"], l["end"], l["text"]) for l in parse_subtitles(srt, 60_000)], [(3200, 6950, "Hello there"), (7000, 10500, "second line")])



class SharedSplit(unittest.TestCase):
    def test_a_song_never_changes_sides(self):
        with tempfile.TemporaryDirectory() as t:
            here, there = Path(t, "here"), Path(t, "there")
            here.mkdir(), there.mkdir()
            (here / "split.json").write_text(json.dumps({"heldOut": ["a"], "train": ["b"]}))
            (there / "split.json").write_text(json.dumps({"heldOut": ["b", "c"], "train": ["a", "d"]}))
            (here / "langs.json").write_text(json.dumps({"a": "ja"}))
            (there / "langs.json").write_text(json.dumps({"a": "en", "d": "ko"}))
            merge_shared(here, there)
            self.assertEqual(json.loads((here / "split.json").read_text()), {"heldOut": ["a", "c"], "train": ["b", "d"]})
            self.assertEqual(json.loads((here / "langs.json").read_text()), {"a": "ja", "d": "ko"})


class DuplicateSongs(unittest.TestCase):
    def test_same_title_and_length_is_a_duplicate(self):
        known = [(mlp_tune.norm_title("Gurenge"), 238_000, "Gurenge [13a62d28]")]
        self.assertEqual(mlp_tune.same_song(known, "Gurenge [TqyfmFaZlqw]", 241_000), "Gurenge [13a62d28]")
        self.assertEqual(mlp_tune.same_song(known, "GURENGE (Official Video)", 236_000), "Gurenge [13a62d28]")

    def test_other_length_or_title_is_not(self):
        known = [(mlp_tune.norm_title("Gurenge"), 238_000, "Gurenge [13a62d28]")]
        self.assertIsNone(mlp_tune.same_song(known, "Gurenge", 260_000))  # e.g. a longer live version
        self.assertIsNone(mlp_tune.same_song(known, "Homura", 238_000))
        self.assertIsNone(mlp_tune.same_song(known, "", 238_000))


if __name__ == "__main__":
    unittest.main()
