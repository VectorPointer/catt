import unittest

from catt import captions
from catt.queue_player import _tidy_auto


def auto(*langs):
    return {
        lang: [{"ext": e, "url": lang + "." + e, "name": lang} for e in ("vtt", "srt")]
        for lang in langs
    }


class TestAutoTracks(unittest.TestCase):
    def names(self, **info):
        return [t["name"] for t in captions.auto_tracks(info)]

    def test_original_first(self):
        formats = [
            {"language": "es-US", "language_preference": -1},
            {"language": "ja", "language_preference": 10},
            {"language": None},
        ]
        found = self.names(
            formats=formats,
            automatic_captions=auto("ar-orig", "en-orig", "es-orig", "ja-orig", "es"),
        )
        self.assertEqual(found, ["ja-orig (auto)", "en-orig (auto)", "es-orig (auto)"])

    def test_without_translations(self):
        self.assertEqual(
            self.names(automatic_captions=auto("fr-orig", "en", "es")),
            ["fr-orig (auto)"],
        )

    def test_proper_subtitles_win(self):
        self.assertEqual(
            self.names(subtitles={"en-GB": []}, automatic_captions=auto("en-orig")), []
        )

    def test_none(self):
        self.assertEqual(captions.auto_tracks({}), [])
        self.assertEqual(captions.auto_tracks({"automatic_captions": None}), [])


class TestTidy(unittest.TestCase):
    def test_pairs(self):
        cues = [(0, 5, "a"), (2.5, 8, "b"), (5, 10, "c"), (20, 22, "d"), (30, 31, "e")]
        self.assertEqual(
            captions.pair_lines(cues),
            [(0, 5, "a\nb"), (5, 10, "c"), (20, 22, "d"), (30, 31, "e")],
        )
        self.assertEqual(captions.pair_lines([]), [])

    def test_from_srt(self):
        srt = (
            "1\n00:00:00,100 --> 00:00:04,000\nTom & Jerry\n\n"
            "2\n00:00:02,000 --> 00:00:06,000\n>> hello\n"
        )
        self.assertEqual(
            _tidy_auto(srt),
            "WEBVTT\n\n00:00:00.100 --> 00:00:06.000\nTom &amp; Jerry\n>> hello\n",
        )
