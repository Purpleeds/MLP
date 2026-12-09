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


class Screen(unittest.TestCase):
    def test_wrong_lyrics_are_caught(self):
        ja = "君の知らない物語を歌っている"
        ru = "План судьбы не раскусить но надеюсь что по сантиметру к тебе приближусь"
        r = mlp_tune.screen_score([(ru, ja, "ru")] * 3)
        self.assertTrue(mlp_tune.wrong_lyrics(r), r)

    def test_right_lyrics_with_mistakes_and_loops_stay(self):
        ref = "is this the real life is this just fantasy caught in a landslide no escape from reality"
        hyp = "is this the real life is this just a fantasy caught in landslide no escape from reality reality reality reality reality"
        r = mlp_tune.screen_score([(ref, hyp, "en")] * 2)
        self.assertGreater(r["hit"], 0.8)
        self.assertFalse(mlp_tune.wrong_lyrics(r))

    def test_little_text_is_kept(self):
        self.assertFalse(mlp_tune.wrong_lyrics(mlp_tune.screen_score([("la la", "oh", "en")])))

    def test_clips_spread_over_the_song(self):
        song = {"lines": [{"start": i * 30_000, "end": i * 30_000 + 4000, "text": f"line {i}", "trusted": True} for i in range(10)], "durationMs": 300_000, "covered": [[0, 300_000]], "songKey": "t"}
        ws = mlp_tune.windows(song)
        picked = mlp_tune.screen_windows(song)
        self.assertEqual(len(picked), 3)
        self.assertEqual([w["from"] for w in picked], [ws[0]["from"], ws[4]["from"], ws[9]["from"]])


class Augment(unittest.TestCase):
    def test_clips_stay_usable(self):
        import random

        import numpy as np

        rng = random.Random(1)
        for secs in (5, 29.5):
            a = (np.random.default_rng(0).standard_normal(int(secs * 16000)) * 0.1).astype(np.float32)
            for _ in range(30):
                b, sped = mlp_tune.augment(a, rng)
                self.assertEqual(b.dtype, np.float32)
                self.assertLessEqual(len(b), 30 * 16000 + 1)
                self.assertTrue(np.isfinite(b).all())
                if not sped:
                    self.assertEqual(len(b), len(a))


class Loops(unittest.TestCase):
    def test_word_loop_is_caught_and_cut(self):
        import mlp_train as base

        t = "I'm gonna " + "dance all night " * 12
        self.assertTrue(base.looped(t))
        self.assertEqual(base.trim_loops(t), "I'm gonna dance all night dance all night")

    def test_cjk_loop_is_caught_and_cut(self):
        import mlp_train as base

        t = "夜空に" + "誰か誰か" * 8
        self.assertTrue(base.looped(t, char=True))
        self.assertEqual(base.trim_loops(t, char=True), "夜空に誰か誰か")
        self.assertEqual(base.trim_loops("ああああああ", char=True), "あああ")

    def test_real_lyrics_stay(self):
        import mlp_train as base

        for t, char in (("Is this the real life? Is this just fantasy? Caught in a landslide", False),
                        ("la la la what a day", False),
                        ("夜空に光る紙の星を見上げて 君の声が聞こえた", True)):
            self.assertFalse(base.looped(t, char))
            self.assertEqual(base.trim_loops(t, char), " ".join(t.split()) if not char else t)


class EvalVersion(unittest.TestCase):
    def test_old_scores_are_not_compared_as_they_are(self):
        cur = {"base": "m", "heldOutSongs": 56, "tunedError": 0.357, "baseError": 0.371}
        self.assertFalse(mlp_tune.comparable(cur, "m", 56, 0.371))
        self.assertTrue(mlp_tune.comparable(cur, "m", 56, 0.371, version=1))
        self.assertTrue(mlp_tune.comparable({**cur, "evalVersion": 2}, "m", 56, 0.371))

    def test_old_score_is_scaled(self):
        cur = {"base": "m", "heldOutSongs": 56, "tunedError": 0.357, "baseError": 0.371}
        self.assertAlmostEqual(mlp_tune.scaled_current([cur], "m", 56, 0.33), 0.33 * 0.357 / 0.371)
        self.assertIsNone(mlp_tune.scaled_current([cur], "m", 50, 0.33))
        self.assertIsNone(mlp_tune.scaled_current([{**cur, "evalVersion": 2}], "m", 56, 0.33))


class FixNames(unittest.TestCase):
    def test_downloads_get_artist_title_and_lyrics_or_go(self):
        import numpy as np

        lrc = "[00:01.00]one\n[00:05.00]two\n[00:09.00]three\n[00:13.00]four\n"
        calls = []

        def fake_get(path, params):
            calls.append((path, params))
            t = params.get("track_name") or params.get("q") or ""
            if "Idol" in t or "アイドル" in t:
                rec = {"artistName": "YOASOBI", "trackName": "アイドル", "duration": 40, "syncedLyrics": lrc}
                return rec if path == "get" else [{"artistName": "Cover Girl", "trackName": "Idol", "duration": 40, "syncedLyrics": lrc}, rec]
            return None if path == "get" else []

        old_get, old_yt = mlp_tune.lrclib_get, mlp_tune.youtube_channel
        mlp_tune.lrclib_get = fake_get
        mlp_tune.youtube_channel = lambda name: "YOASOBI" if "m9SMT5ipbxk" in name else ""
        try:
            with tempfile.TemporaryDirectory() as d:
                d = Path(d)
                quiet = lambda secs: np.zeros(int(secs * 16000), dtype="int16")  # noqa: E731
                mlp_tune.write_wav(d / "Idol [m9SMT5ipbxk].wav", quiet(40))
                mlp_tune.write_wav(d / "Nothing Here [abcdefghijk].wav", quiet(40))
                mlp_tune.write_wav(d / "Short.wav", quiet(10))
                r = mlp_tune.fix_names(d)
                self.assertEqual([f["to"] for f in r["fixed"]], ["YOASOBI - アイドル.wav"])
                self.assertEqual(sorted(x["file"] for x in r["removed"]), ["Nothing Here [abcdefghijk].wav", "Short.wav"])
                self.assertEqual(sorted(p.name for p in d.iterdir()), ["YOASOBI - アイドル.lrc", "YOASOBI - アイドル.wav"])
                self.assertEqual(mlp_tune.fix_names(d)["alreadyFixed"], 1)
        finally:
            mlp_tune.lrclib_get, mlp_tune.youtube_channel = old_get, old_yt

    def test_channel_names(self):
        self.assertEqual(mlp_tune.clean_channel("Ado - Topic"), "Ado")
        self.assertEqual(mlp_tune.clean_channel("TaylorSwiftVEVO"), "TaylorSwift")
        self.assertEqual(mlp_tune.clean_channel("YOASOBI Official"), "YOASOBI")
        self.assertEqual(mlp_tune.clean_channel("Kenshi Yonezu 米津玄師"), "Kenshi Yonezu 米津玄師")
