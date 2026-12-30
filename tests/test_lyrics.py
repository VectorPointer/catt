import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from catt import captions
from catt import align
from catt import lyrics
from catt.queue_player import Prepared
from catt.local_stream import LocalStream
from catt.local_stream import make_plan
from catt.local_stream import probe

LRC = """[ar:Someone]
[00:01.00]First line
[00:03.50]Second {line}
[00:05.00]
[00:20.00][00:25.00]Chorus"""

INFO = {
    "title": "Some One, Other - The Song (Official Video)",
    "channel": "SomeOneVEVO",
    "duration": 30,
    "categories": ["Music"],
}


def result(**extra):
    return {
        "trackName": "The Song", "artistName": "Some One", "duration": 30.0,
        "syncedLyrics": LRC, "plainLyrics": "First line\nSecond line", **extra,
    }  # fmt: skip


class TestFind(unittest.TestCase):
    def find(self, *results, info=INFO, cuts=()):
        resp = mock.Mock(status_code=200, json=lambda: list(results))
        with mock.patch.object(lyrics.requests, "get", return_value=resp):
            return lyrics.find(info, info["duration"], cuts)

    def test_queries(self):
        self.assertEqual(lyrics.queries(INFO)[0], ("The Song", "Some One"))
        info = {"title": "x", "track": "Song (feat. B)", "artist": "A, B"}
        self.assertEqual(lyrics.queries(info)[0], ("Song", "A"))
        info = {"title": "Song", "channel": "A - Topic"}
        self.assertEqual(lyrics.queries(info), [("Song", "A")])

    def test_several_artists(self):
        info = {
            "title": "Some One x B & C - The Song (Some One Remix)",
            "channel": "Some One",
        }
        self.assertEqual(lyrics.queries(info)[0], ("The Song", "Some One"))

    def test_busy_is_not_the_same_as_no_lyrics(self):
        busy = mock.Mock(status_code=429, headers={"Retry-After": "1"})
        busy.raise_for_status.side_effect = lyrics.requests.HTTPError
        good = mock.Mock(status_code=200, json=lambda: [result()])
        with mock.patch.object(lyrics.time, "sleep") as sleep:
            with mock.patch.object(lyrics.requests, "get", side_effect=[busy, good]):
                self.assertEqual(lyrics.find(INFO, INFO["duration"]).kind, "synced")
            sleep.assert_called_once_with(1)
            with mock.patch.object(lyrics.requests, "get", return_value=busy):
                with self.assertRaises(lyrics.requests.HTTPError):
                    lyrics.find(INFO, INFO["duration"])

    def test_fits_a_video_with_other_scenes(self):
        alignment = align.Alignment(30, [20, None, 25])
        info = {**INFO, "duration": 70}
        with mock.patch.object(align, "find", return_value=alignment):
            found = self.find(result(), result(duration=70), info=info)
        self.assertEqual(found.lines[0][:3], (21, 23.5, "First line"))
        self.assertEqual(found.lines[-1][:3], (50, 55, "Chorus"))

    def test_synced(self):
        found = self.find(result(duration=90), result())
        self.assertEqual(found.kind, "synced")
        self.assertEqual(found.lines[0], (1, 3.5, "First line", []))
        self.assertEqual(found.lines[-1][:3], (25, 30, "Chorus"))

    def test_the_times_that_most_agree_on(self):
        late = "[00:02.00]First line\n[00:04.50]Second line\n[00:21.00]Chorus"
        near = "[00:01.10]First line\n[00:03.60]Second line\n[00:20.10]Chorus"
        other = "[00:07.00]Something else"
        found = self.find(
            result(syncedLyrics=late), result(syncedLyrics=other), result(),
            result(syncedLyrics=near),
        )  # fmt: skip
        self.assertEqual(found.lines[0][0], 1)
        # With no agreement, the first one.
        found = self.find(result(syncedLyrics=late), result())
        self.assertEqual(found.lines[0][0], 2)

    def test_delayed(self):
        found = self.find(result())
        self.assertIs(found.delayed(0, 30), found)
        self.assertEqual(found.delayed(0.5, 30).lines[0][:2], (1.5, 4))
        self.assertEqual(found.delayed(0.5, 30).lines[-1][:2], (25.5, 30))
        # What would be before the start is left out.
        self.assertEqual(found.delayed(-3, 30).lines[0][:2], (0, 0.5))
        self.assertEqual(found.lines[0][:2], (1, 3.5))

    def test_other_songs_are_rejected(self):
        self.assertIsNone(self.find(result(trackName="Another")))
        self.assertIsNone(self.find(result(artistName="Nobody")))

    def test_another_recording_has_no_times(self):
        self.assertEqual(self.find(result(duration=50)).kind, "plain")

    def test_video_with_an_intro(self):
        info = {**INFO, "duration": 42}
        found = self.find(result(), info=info, cuts=[(0, 10), (13, 15)])
        self.assertEqual([line[0] for line in found.lines], [11, 15.5, 17, 32, 37])
        self.assertEqual(self.find(result(), info=info).kind, "plain")

    def test_word_times(self):
        lines = lyrics.parse_lrc("[00:01.00]<00:01.00>Two <00:02.00>words", 5)
        self.assertEqual(lines, [(1, 5, "Two words", [(0, "Two "), (1, "words")])])
        self.assertIn("\\kf100", lyrics._sung(["Two words"], 4, lines[0][3]))

    def test_official_audio_has_no_video(self):
        for title, expected in (
            ("A - B (Official Audio)", False),
            ("A - B [Audio]", False),
            ("Audio - B (Official Video)", True),
        ):
            self.assertEqual(lyrics.has_video({"title": title}), expected, title)
        cover = {"title": "B", "description": "Auto-generated by YouTube."}
        self.assertFalse(lyrics.has_video(cover))


class TestDrawing(unittest.TestCase):
    song = lyrics.Lyrics(lyrics.parse_lrc(LRC, 30), True, "The Song", "Some One")

    def test_vtt(self):
        cues = lyrics.to_vtt(self.song).split("\n\n")
        self.assertEqual(cues[1], "00:00:01.000 --> 00:00:03.500\nFirst line")
        # The pause is not a cue.
        self.assertEqual(len(cues), 5)

    def test_ass(self):
        text = lyrics.to_ass(self.song, "The Song", "Some One", 30)
        self.assertNotIn("{line}", text)
        self.assertIn(lyrics.PAUSE, text)
        # The current line of each moment is the only one being coloured.
        sung = [e for e in text.splitlines() if "\\kf" in e]
        starts = [e.split(",")[1] for e in sung]
        self.assertEqual(len(starts), len(set(starts)))

    def test_rows_fit(self):
        for text in ("word " * 40, "歌" * 60, "x" * 200, "short", ""):
            rows = lyrics._wrap(text, lyrics.SIZE, lyrics.TEXT_WIDTH)
            self.assertEqual(
                "".join(rows).replace(" ", ""), text.replace(" ", ""), text
            )
            for row in rows:
                width = lyrics._text_width(row, lyrics.SIZE)
                self.assertLessEqual(width, lyrics.TEXT_WIDTH)

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_parts_make_the_whole_song(self):
        with tempfile.TemporaryDirectory() as folder:
            background = folder + "/back.png"
            subprocess.run(
                ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                 "color=red:s=1920x1080", "-frames:v", "1", background], check=True,
            )  # fmt: skip
            text = Path(folder, "lyrics.ass")
            text.write_text(lyrics.to_ass(self.song, "a", "b", 30))
            info = {"duration": 30, "thumbnail": None}
            stream = lyrics.LyricsStream(self.song, info, {}, "127.0.0.1", 0)
            stream._dir = folder
            parts = stream._render(background, str(text))
            self.assertGreater(len(Path(parts).read_text().splitlines()), 1)
            frames = subprocess.run(
                ["ffprobe", "-v", "error", "-f", "concat", "-count_packets",
                 "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", parts],
                capture_output=True, text=True, check=True,
            ).stdout  # fmt: skip
            self.assertEqual(int(frames), 30 * lyrics.FPS)


class TestCaptions(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = {"XDG_STATE_HOME": folder.name, "XDG_RUNTIME_DIR": folder.name}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)

    def test_mode(self):
        self.assertEqual(captions.get_mode(), "auto")
        captions.set_mode("karaoke")
        self.assertEqual(captions.get_mode(), "karaoke")
        captions.set_mode("off")
        self.assertEqual(captions.get_mode(), "video")

    def test_lyrics_as_subtitles_keep_the_mode(self):
        for mode, under in (("auto", "under"), ("video", "video-under")):
            self.assertEqual(captions.with_lyrics(mode, True), under)
            self.assertEqual(captions.with_lyrics(under, True), under)
            self.assertEqual(captions.with_lyrics(under, False), mode)
            self.assertTrue(captions.is_under(under))
        self.assertEqual(captions.with_lyrics("karaoke", False), "karaoke")

    def test_when_full_screen(self):
        prepared = Prepared.__new__(Prepared)
        for synced in (True, False):
            prepared.lyrics = lyrics.Lyrics([(0, 1, "a", [])], synced)
            for has_video, wanted in (
                (True, {"karaoke"}),
                (False, {"karaoke", "auto", "under"}),
            ):
                prepared.has_video = has_video
                found = {m for m in captions.MODES if prepared.wants_full_screen(m)}
                self.assertEqual(found, wanted)
        prepared.lyrics = None
        self.assertFalse(prepared.wants_full_screen("karaoke"))

    def test_from_subtitles(self):
        cues = [(0, 5, "[Music]"), (6, 9, "♪ one\n<i>two</i> ♪"), (8, 10, "three")]
        cues += [
            (10, 12, "a &amp; b"),
            (10, 12, "(yeah) c"),
            (20, 22, "d"),
            (22, 23, "e"),
        ]
        found = lyrics.from_subtitles(cues)
        self.assertTrue(found.synced)
        self.assertEqual(
            [line[:3] for line in found.lines],
            [(6, 8, "one two"), (8, 10, "three"), (10, 12, "a & b (yeah) c")]
            + [(12, 20, ""), (20, 22, "d"), (22, 23, "e")],
        )
        self.assertIsNone(lyrics.from_subtitles(cues[:3]))

    def test_the_device_does_not_choose_the_track(self):
        status = SimpleNamespace(content_id="u", current_subtitle_tracks=[1])
        cst = mock.Mock(cc_name="TV", media_status=status)
        shown = captions.Captions(cst)

        def disable():
            status.current_subtitle_tracks = []
            shown.new_media_status(status)

        cst.disable_subtitle.side_effect = disable
        with mock.patch.object(captions, "SETTLE_TIME", 0.8):
            shown.show("u", [captions.text_track(1, "u", "x")])
            shown.settle(None)
            time.sleep(0.9)
        cst.disable_subtitle.assert_called_once_with()
        self.assertEqual(json.loads(captions.info_path().read_text())["active"], [])

    def test_track_names(self):
        for name, expected in (
            ("[ja-8yztapuhZMQ] Japanese - Japanese", "Japanese"),
            ("[es] Spanish - Forced", "Spanish - Forced"),
            ("[es] ", "es"),
            ("Lyrics", "Lyrics"),
        ):
            self.assertEqual(captions.track_name(name), expected)

    def test_published(self):
        def read():
            return json.loads(captions.info_path().read_text())

        status = SimpleNamespace(content_id="u", current_subtitle_tracks=[])
        cst = mock.Mock(cc_name="TV", media_status=status)
        shown = captions.Captions(cst)
        track = captions.text_track(captions.LYRICS_TRACK, "u", "Lyrics")
        shown.show("u", [track], "synced", lyrics_track=captions.LYRICS_TRACK)
        shown.show_lyrics(True)
        cst.enable_subtitle.assert_called_once_with(captions.LYRICS_TRACK)
        status.current_subtitle_tracks = [captions.LYRICS_TRACK]
        shown.new_media_status(status)
        self.assertEqual(read()["active"], [captions.LYRICS_TRACK])
        shown.show_lyrics(False)
        cst.disable_subtitle.assert_called_once_with()
        shown.clear()
        self.assertEqual(read(), {})


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class TestLocalSubtitles(unittest.TestCase):
    def test_every_text_track_is_offered(self):
        with tempfile.TemporaryDirectory() as folder:
            args = ["ffmpeg", "-loglevel", "error"]
            args += ["-f", "lavfi", "-i", "testsrc=s=320x180:d=14"]
            for lang in ("spa", "eng"):
                srt = Path(folder, lang + ".srt")
                srt.write_text("1\n00:00:01,000 --> 00:00:03,000\nin {}\n".format(lang))
                args += ["-i", str(srt)]
            path = folder + "/film.mkv"
            args += ["-map", "0", "-map", "1", "-map", "2", "-pix_fmt", "yuv420p"]
            args += ["-metadata:s:s:0", "language=spa", "-metadata:s:s:1"]
            args += ["language=eng", "-disposition:s:0", "0", path]
            subprocess.run(args, check=True)
            for pref, active in (("en", 2), ("off", None)):
                stream = LocalStream(
                    make_plan(path, probe(path), subs_pref=pref), "127.0.0.1", 45981
                )
                stream.start()
                try:
                    self.assertEqual(stream.active_track, active)
                    texts = [
                        urllib.request.urlopen(t["trackContentId"], timeout=20).read()
                        for t in stream.tracks
                    ]
                    self.assertIn(b"in spa", texts[0])
                    self.assertIn(b"in eng", texts[1])
                finally:
                    stream.stop()
                time.sleep(0.1)


if __name__ == "__main__":
    unittest.main()
