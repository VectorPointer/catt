import array
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import requests
from pychromecast.error import RequestTimeout

from catt import captions
from catt import joined
from catt import queue_player
from catt.joined import JoinedCast
from catt.joined import Track
from catt.playqueue import PlayQueue
from catt.sponsorblock import Segment
from tests.test_playqueue import A
from tests.test_playqueue import B
from tests.test_playqueue import C
from tests.test_playqueue import FakePrepared
from tests.test_playqueue import entries


SPONSORS = [(20.3, 33.1, "sponsor", "auto")]


class Device:
    """Plays what it is told. The tests move its clock."""

    cc_name = "TV"
    app_active = is_connected = True
    other_app = False
    losses = 0

    def __init__(self):
        self.loaded, self.seeks = [], []
        self.stuck = self.slow = False
        self.url, self.state, self.now, self.reason = None, "UNKNOWN", 0, None

    @property
    def media_status(self):
        return SimpleNamespace(
            content_id=self.url,
            player_state=self.state,
            idle_reason=self.reason,
            adjusted_current_time=self.now,
            duration=-1,
            current_subtitle_tracks=[],
            subtitle_tracks=[
                {"trackId": i + 1, "name": "catt{}".format(i)} for i in range(9)
            ],
        )

    def add_media_listener(self, listener):
        pass

    def play_media_url(self, url, current_time=None, **kwargs):
        self.loaded.append((url, current_time))
        if self.slow:
            # Like the real one: it still says how the previous one is.
            return
        self.url, self.state, self.now = url, "PLAYING", current_time

    def seek(self, position):
        self.seeks.append(position)
        if not self.stuck:
            self.now = position

    def kill(self):
        pass

    def prep_app(self):
        self.app_active = True

    def close_app(self):
        self.app_active = False
        self.url, self.state, self.now = None, "UNKNOWN", 0


def stream(folder, name, lengths, segments=(), is_song=False):
    """A prepared video, with (empty) segments of those lengths."""
    path = os.path.join(folder, name)
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "index.m3u8"), "w") as f:
        for i, length in enumerate(lengths):
            f.write("#EXTINF:{:.6f},\ns{:05}.ts\n".format(length, i))
    return SimpleNamespace(
        hq=SimpleNamespace(folder=path, url="http://tv/{}/index.m3u8".format(name)),
        stream=SimpleNamespace(duration=sum(lengths), local_ip="127.0.0.1"),
        segments=[Segment(*s) for s in segments],
        tracks=[],
        is_song=is_song,
        stopped=False,
    )


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.device = Device()
        # The segments of `stream` are not there.
        patch = mock.patch("catt.joined._first_pts", return_value=(1.5, 1.5, 44100))
        patch.start()
        self.addCleanup(patch.stop)

    def wait(self, condition):
        deadline = time.monotonic() + 10
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)


class TestJoined(Base):
    def setUp(self):
        super().setUp()
        patch = mock.patch("catt.joined.PUMP_INTERVAL", 0.01)
        patch.start()
        self.addCleanup(patch.stop)
        self.cast = JoinedCast(self.device)
        self.addCleanup(self.cast.close)
        self.a = stream(self.folder, "a", [6] * 10)
        self.b = stream(
            self.folder, "b", [6] * 10,
            [(0, 13, "music_offtopic", "auto"), (47, 60, "music_offtopic", "auto")],
        )  # fmt: skip

    def read(self, kind="video"):
        """What the device gets when it asks for a playlist."""
        url = "{}-{}.m3u8".format(self.device.url.rpartition(".")[0], kind)
        return requests.get(url, timeout=5).text

    def at(self, moment):
        """Moves the clock, and gives time to publish what goes next."""
        self.device.now = moment
        time.sleep(0.1)

    def join(self, prepared):
        self.cast.join(prepared)
        self.wait(lambda: not self.cast._joining)

    def test_one_after_the_other(self):
        self.assertTrue(self.cast.load(self.a, 5, join=True, title="A"))
        self.assertEqual(self.device.loaded, [(self.device.url, 5)])
        # Little by little.
        self.assertEqual(self.read().count("EXTINF"), 5)
        self.assertEqual(self.cast.remaining, 55)
        self.assertFalse(self.cast.has(self.b))
        self.join(self.b)
        self.assertTrue(self.cast.has(self.b))
        self.assertIsNone(self.cast.remaining)
        status = self.cast.media_status
        self.assertEqual((status.content_id, status.duration), (self.a.hq.url, 60))
        self.at(45)

        self.at(61)
        status = self.cast.media_status
        self.assertEqual(
            (status.player_state, status.idle_reason), ("IDLE", "FINISHED")
        )
        self.assertFalse(self.cast.load(self.b, 13, join=True, title="B"))
        status = self.cast.media_status
        self.assertEqual(
            (status.content_id, status.player_state, status.adjusted_current_time),
            (self.b.hq.url, "PLAYING", 13),
        )
        self.assertEqual((len(self.device.loaded), self.device.seeks), (1, []))

        self.cast.seek(20)
        self.wait(lambda: self.device.seeks == [68])
        self.assertEqual(self.cast.media_status.adjusted_current_time, 20)
        # What was left out can't be reached.
        self.cast.seek(2)
        self.wait(lambda: self.device.seeks[-1] == 60)
        # Once the seek is over.
        self.wait(lambda: not self.cast._target)
        self.at(80)
        # Only the part with music, as far as segments allow.
        self.assertEqual(
            re.findall(r"tv/(b/s\d+)", self.read()),
            ["b/s0000{}".format(i) for i in range(2, 8)],
        )
        self.assertEqual(self.read().count("DISCONTINUITY"), 1)
        self.assertNotIn("ENDLIST", self.read())
        self.cast.finish()
        self.at(100)
        self.assertIn("ENDLIST", self.read())
        self.assertIn("ENDLIST", self.read("subs0"))
        self.device.state, self.device.reason, self.device.now = "IDLE", "FINISHED", 0
        self.assertEqual(self.cast.media_status.idle_reason, "FINISHED")

    def test_next_and_previous_do_not_load(self):
        self.cast.load(self.a, 40, join=True)
        self.join(self.b)
        self.at(48)
        self.cast.load(self.b, 0, join=True)
        self.wait(lambda: self.device.seeks == [60])
        self.cast.load(self.a, 0, join=True)
        self.wait(lambda: self.device.seeks == [60, 0])
        self.assertEqual(self.cast.media_status.content_id, self.a.hq.url)
        self.assertEqual(self.cast.media_status.player_state, "PLAYING")
        # Another one does.
        self.cast.load(stream(self.folder, "c", [6] * 9), 0, join=True)
        self.assertEqual(len(self.device.loaded), 2)
        # And one that the device doesn't know of yet.
        self.join(self.b)
        self.cast.load(self.b, 0, join=True)
        self.assertEqual(len(self.device.loaded), 3)

    def test_the_next_one_before_the_end(self):
        self.cast.load(self.a, 0, join=True)
        self.at(1.5)
        self.assertEqual(self.read().count("EXTINF"), 5)
        c = stream(self.folder, "c", [6] * 10)
        self.assertTrue(self.cast.hurry(c))
        self.assertTrue(self.cast.has(c))
        self.assertFalse(self.cast.hurry(c))
        self.wait(lambda: not self.cast._hurrying)
        self.at(2)
        # The device has just asked: it has until 11.5 and will ask in 5 seconds.
        self.assertEqual(
            re.findall(r"tv/(\w)/s0000(\d)", self.read()),
            [("a", "0"), ("a", "1"), ("a", "2"), ("c", "0"), ("c", "1")],
        )
        self.assertEqual(self.cast.media_status.content_id, self.a.hq.url)
        self.at(18.5)
        self.assertEqual(self.cast.media_status.idle_reason, "FINISHED")
        self.assertFalse(self.cast.load(c, 0, join=True))
        self.assertEqual(self.cast.media_status.adjusted_current_time, 0.5)
        self.assertEqual((len(self.device.loaded), self.device.seeks), (1, []))
        # The rest of the first one isn't there to go back to it.
        self.cast.load(self.a, 0, join=True)
        self.assertEqual(len(self.device.loaded), 2)

    def test_hurry_when_the_next_one_was_there(self):
        self.cast.load(self.a, 20, join=True)
        self.join(self.b)
        self.at(22)
        self.assertFalse(self.cast.hurry(self.a))
        self.assertTrue(self.cast.hurry(self.b))
        self.wait(lambda: not self.cast._hurrying)
        self.assertLess(self.cast._parts[1].start, 45)
        self.assertEqual(len(self.cast._parts), 2)
        # It is about to come anyway.
        self.at(self.cast._parts[1].start - 8)
        self.assertTrue(self.cast.hurry(self.b))
        self.assertIsNone(self.cast._hurrying)
        self.device.state = "PAUSED"
        self.assertFalse(self.cast.hurry(self.b))

    def test_hurry_instead_of_the_next_one(self):
        c = stream(self.folder, "c", [5] * 6)
        self.cast.load(self.a, 20, join=True)
        self.join(self.b)
        self.at(22)
        self.assertTrue(self.cast.hurry(c))
        self.wait(lambda: not self.cast._hurrying)
        self.assertFalse(self.cast.has(self.b))
        self.assertEqual([p.prepared for p in self.cast._parts], [self.a, c])
        self.assertLess(self.cast._parts[1].start, 45)
        # Too late for another.
        self.at(self.cast._parts[1].start - 8)
        self.assertFalse(self.cast.hurry(self.b))
        self.assertTrue(self.cast.has(c))

    def test_a_failed_hurry_changes_nothing(self):
        self.cast.load(self.a, 0, join=True)
        before = [item.url for item in self.cast._items + self.cast._plan]
        broken = stream(self.folder, "x", [])
        self.assertTrue(self.cast.hurry(broken))
        self.wait(lambda: not self.cast._hurrying)
        self.assertFalse(self.cast.has(broken))
        after = [item.url for item in self.cast._items + self.cast._plan]
        self.assertEqual(before, after)

    def test_seeks_that_need_to_load(self):
        self.cast.load(self.a, 0, join=True)
        self.cast.seek(40)
        self.assertEqual(self.device.loaded[-1][1], 40)
        self.assertEqual(self.device.seeks, [])
        self.device.stuck = True
        with mock.patch("catt.joined.SEEK_TIMEOUT", 1.2):
            self.cast.seek(20)
            # Meanwhile, it is where it is going to be.
            self.assertEqual(self.cast.media_status.adjusted_current_time, 20)
            self.wait(lambda: len(self.device.loaded) == 3)
        self.assertEqual(self.device.loaded[2][1], 20)

    def test_the_device_takes_a_while_to_load(self):
        """It isn't taken for another video, nor for the end of this one."""
        self.cast.load(self.a, 0, join=True)
        self.device.slow = True
        self.cast.seek(40)
        url = self.device.loaded[-1][0]
        self.assertNotEqual(self.device.url, url)

        def seen():
            status = self.cast.media_status
            self.assertEqual(status.content_id, self.a.hq.url)
            return status.player_state, status.adjusted_current_time

        self.assertEqual(seen(), ("BUFFERING", 40))
        self.device.state, self.device.reason = "IDLE", "INTERRUPTED"
        self.assertEqual(seen(), ("BUFFERING", 40))
        self.device.url = url
        self.assertEqual(seen(), ("BUFFERING", 40))
        self.device.state, self.device.reason, self.device.now = "PLAYING", None, 41
        self.assertEqual(seen(), ("PLAYING", 41))

        # It can't; and another video is not ours.
        self.device.slow = False
        self.cast.load(stream(self.folder, "c", [6] * 9), 0, join=True)
        self.cast.load(self.a, 0, join=True)
        self.device.slow = True
        self.cast.seek(40)
        self.assertEqual(seen(), ("BUFFERING", 40))
        self.cast.load_failed()
        self.assertEqual(seen()[0], "IDLE")
        self.assertEqual(self.cast.media_status.idle_reason, "ERROR")
        self.device.url = "http://other/"
        self.assertEqual(self.cast.media_status.content_id, "http://other/")

    def test_a_long_video(self):
        """The device has it all."""
        with mock.patch("catt.joined.LONG_VIDEO", 50):
            self.cast.load(self.a, 0, join=True)
            self.assertEqual(self.read().count("EXTINF"), 10)
            self.cast.seek(45)
            self.wait(lambda: self.device.seeks == [45])
        self.assertEqual(len(self.device.loaded), 1)

    def test_a_seek_without_answer(self):
        """The queue doesn't wait for it, nor fails: the video is loaded again."""
        answer = threading.Event()
        self.addCleanup(answer.set)

        def seek(position):
            self.device.seeks.append(position)
            answer.wait(20)
            raise RequestTimeout("seek", 10)

        self.cast.load(self.a, 30, join=True)
        with (
            mock.patch.object(self.device, "seek", seek),
            mock.patch("catt.joined.SEEK_TIMEOUT", 1.2),
        ):
            started = time.monotonic()
            self.cast.seek(0)
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertEqual(self.cast.media_status.adjusted_current_time, 0)
            self.wait(lambda: len(self.device.loaded) == 2)
            answer.set()
        self.assertEqual(self.device.loaded[1][1], 0)
        self.assertEqual(self.cast.media_status.player_state, "PLAYING")

    def test_another_version_of_the_video(self):
        other = stream(self.folder, "a2", [6] * 10)
        bridge = SimpleNamespace(
            segments=[(6, "bridge-00.ts")], pts=1.4, resume=5, origin=24
        )
        self.cast.load(self.a, 0, join=True)
        with mock.patch("catt.joined.Bridge", return_value=bridge) as made:
            self.assertTrue(self.cast.replace(self.a, other))
            self.wait(lambda: not self.cast.replacing)
        # Where the device didn't know what was next.
        self.assertEqual(made.call_args.args[1], 4)
        self.assertTrue(self.cast.has(other))
        self.at(23)
        self.assertFalse(self.cast.reached(other))
        self.at(25)
        # It is still the same one until the player notices.
        self.assertTrue(self.cast.reached(other))
        self.assertEqual(self.cast.media_status.player_state, "PLAYING")
        self.assertFalse(self.cast.load(other, 25, join=True))
        status = self.cast.media_status
        self.assertEqual(
            (status.content_id, status.adjusted_current_time), (other.hq.url, 25)
        )
        self.assertEqual(len(self.device.loaded), 1)
        self.assertEqual(
            re.findall(r"([\w-]+)\.ts", self.read()),
            ["s00000", "s00001", "s00002", "s00003", "bridge-00"]
            + ["s0000{}".format(i) for i in range(5, 9)],
        )
        self.assertEqual(self.read().count("DISCONTINUITY"), 2)
        self.assertEqual(self.cast.remaining, 35)

    def test_another_version_that_fails(self):
        self.cast.load(self.a, 0, join=True)
        # There is no video to make the clip with.
        self.cast.replace(self.a, stream(self.folder, "a2", [6] * 10))
        self.wait(lambda: not self.cast.replacing)
        self.assertEqual(self.cast.remaining, 60)
        self.at(50)
        self.assertEqual(self.read().count("EXTINF"), 10)

    def test_subtitles(self):
        text = "WEBVTT\n\n00:01.000 --> 00:02.000 align:start\n{}\n\n"
        text += "00:00:07.000 --> 00:00:13.000\nlong\n"
        for number, prepared in enumerate((self.a, self.b)):
            path = os.path.join(prepared.hq.folder, "lyrics.vtt")
            with open(path, "w") as f:
                f.write(text.format("hello"))
        served = {}

        def get(url, **kwargs):
            served[url] = served.get(url, 0) + 1
            return mock.Mock(text=text.format("hello"))

        self.a.tracks = [
            captions.text_track(1, "http://a/ja", "Japanese"),
            captions.text_track(captions.LYRICS_TRACK, "http://a/lyrics", "Lyrics"),
        ]
        self.b.tracks = [captions.text_track(1, "http://b/en", "English")]
        self.cast.load(self.a, 0, join=True)
        tracks, lyrics = self.cast.tracks_of(self.a)
        self.assertEqual([t["name"] for t in tracks], ["Japanese", "Lyrics"])
        self.assertEqual((tracks[1]["trackId"], lyrics), (1, 1))
        japanese = tracks[0]["trackId"]
        # Each language has its own track in the whole stream.
        (english,), none = self.cast.tracks_of(self.b)
        self.assertNotIn(english["trackId"], (1, japanese))
        self.assertIsNone(none)
        main = requests.get(self.device.url, timeout=5).text
        self.assertIn('NAME="catt0"', main)
        base = self.device.url.rpartition("/")[0] + "/"
        name = re.findall(r"\S+\.vtt", self.read("subs0"))[1]
        real = requests.get
        with mock.patch("catt.joined.requests.get", get):
            second = real(base + name, timeout=5).text
        # From 6 to 12 seconds, a bit earlier, for a segment that starts at 7.5.
        self.assertIn("MPEGTS:675000", second)
        self.assertIn("00:00:00.800 --> 00:00:06.000\nlong", second)
        self.assertNotIn("hello", second)
        self.assertEqual(served, {"http://a/lyrics": 1})

    def test_on_its_own(self):
        self.cast.load(self.a, 3)
        self.assertEqual(self.device.loaded, [(self.a.hq.url, 3)])
        self.assertIsNone(self.cast.remaining)
        self.cast.seek(9)
        self.assertEqual(self.device.seeks, [9])
        self.assertEqual(self.cast.media_status.content_id, self.a.hq.url)

    def test_the_next_one_goes_away(self):
        self.cast.load(self.a, 0, join=True)
        self.b.stopped = True
        self.join(self.b)
        self.at(50)
        self.assertIn("ENDLIST", self.read())
        self.assertNotIn("/b/", self.read())


class TestQueue(Base):
    def player(self, parts, slow=()):
        folder = self.folder

        class Streamed(FakePrepared):
            def start(self):
                super().start()
                if self.entry:
                    made = stream(folder, self.entry.video_id, [5] * parts)
                    self.hq = made.hq
                    self.hq.succeeded, self.hq.description = True, "HD"
                    self.hq.wait_until_remuxed = lambda *args: True
                    self.stream.local_ip = "127.0.0.1"
                    self.stream.duration = 5 * parts
                    if self.entry.video_id in slow:
                        self.ready.clear()
                        threading.Thread(target=self.wait, daemon=True).start()

            def stop(self):
                super().stop()
                self.stopped = True

            def wait(self):
                slow[self.entry.video_id].wait(5)
                self.ready.set()

        store = mock.Mock()
        store.get_position.return_value = None
        titles = []
        for name, value in (
            ("Prepared", Streamed), ("MprisBridge", mock.Mock()),
            ("resume_store", store), ("captions.Captions", mock.Mock()),
            ("POLL_INTERVAL", 0.01),
        ):  # fmt: skip
            patch = mock.patch("catt.queue_player." + name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.store = store
        over = [None]
        player = queue_player.QueuePlayer(
            self.device, None, PlayQueue(entries(A, B, C)), lambda: over[0], 0,
            on_playing=lambda s: titles.append(s.video_id),
        )  # fmt: skip
        thread = threading.Thread(target=player.run, daemon=True)
        thread.start()

        def end():
            # Or it would go on during the next tests.
            over[0] = -1
            thread.join(5)

        self.addCleanup(end)
        return player, thread, titles

    def test_next(self):
        player, thread, titles = self.player(12)
        self.wait(lambda: titles == [A] and player._preload)
        self.wait(lambda: player._preload.ready.is_set())
        player.request("next")
        self.wait(lambda: player.mixing and len(player.cst._parts) > 1)
        self.assertEqual((titles, len(self.device.loaded)), ([A], 1))
        # It isn't prepared again.
        time.sleep(0.1)
        self.assertIsNone(player._preload)
        self.device.now = player.cst._parts[1].start + 0.1
        self.wait(lambda: titles == [A, B] and player._preload)
        self.assertFalse(player.mixing)
        self.assertEqual((len(self.device.loaded), self.device.seeks), (1, []))
        # Again, twice: it doesn't wait.
        self.wait(lambda: player._preload.ready.is_set())
        player.request("next")
        self.wait(lambda: player.mixing)
        player.request("next")
        self.wait(lambda: titles == [A, B, C])
        self.assertEqual(len(self.device.loaded) + len(self.device.seeks), 2)
        self.device.state, self.device.reason = "IDLE", "CANCELLED"
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_skipping_a_long_segment(self):
        """The device doesn't have what goes after it: it has to load it."""
        with mock.patch.object(
            FakePrepared, "segments_of", {A: [(10, 50, "sponsor", "auto")]}
        ):
            player, thread, titles = self.player(12)
            self.wait(lambda: titles == [A])
        self.device.slow = True
        self.device.now = 11
        self.wait(lambda: len(self.device.loaded) == 2)
        url, position = self.device.loaded[-1]
        self.assertEqual(position, 50)
        # Closing everything takes a while.
        thread.join(1.5)
        self.assertTrue(thread.is_alive())
        self.device.slow = False
        self.device.url, self.device.now = url, 51
        time.sleep(0.2)
        self.assertTrue(thread.is_alive())
        self.assertEqual((titles, len(self.device.loaded)), ([A], 2))
        self.device.state, self.device.reason = "IDLE", "CANCELLED"
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_previous_shows_what_was_skipped(self):
        def cut(track, seg, folder, name):
            """12 seconds instead of those from 15 to 55."""
            return SimpleNamespace(
                segments=[(10, name + ".ts")], pts=1.4, switch=5, origin=45,
                first=3, resume=11,
            )  # fmt: skip

        seg = [(20, 50, "sponsor", "auto")]
        with (
            mock.patch.object(FakePrepared, "segments_of", {A: seg}),
            mock.patch("catt.joined.Cut", cut),
        ):
            player, thread, titles = self.player(12)
            self.wait(lambda: titles == [A] and player.cst._parts[0].cuts)
            self.device.now = 21
            self.wait(lambda: player.cst.left_out)
            self.assertEqual(player.cst.media_status.adjusted_current_time, 51)
            time.sleep(0.1)
            self.assertEqual((len(self.device.loaded), self.device.seeks), (1, []))
            player.request("previous")
            self.wait(lambda: len(self.device.loaded) == 2)
            self.assertEqual(self.device.loaded[1][1], 20)
            # It is not skipped again, but offered.
            self.device.now = 22
            time.sleep(1.2)
            self.wait(lambda: player._skipper.active)
            self.assertEqual(len(self.device.loaded), 2)
            self.device.state, self.device.reason = "IDLE", "CANCELLED"
            thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_choosing_another(self):
        ready = threading.Event()
        player, thread, titles = self.player(12, slow={C: ready})
        self.wait(lambda: titles == [A] and player._preload)
        a, b, c = player.queue.entries
        self.wait(lambda: player._preload.ready.is_set())
        player.jump(c)
        # It goes on as it was while the other gets ready.
        self.wait(lambda: player.coming is c)
        time.sleep(0.1)
        self.assertFalse(player.mixing)
        self.assertEqual((player.playing.entry, titles), (a, [A]))
        ready.set()
        self.wait(lambda: player.mixing and len(player.cst._parts) > 1)
        # Another, too late to replace it: it goes after it.
        player.jump(b)
        self.wait(lambda: player.coming is b)
        self.device.now = player.cst._parts[1].start + 0.1
        self.wait(lambda: titles == [A, C])
        self.assertIs(player.queue.current, c)
        self.wait(lambda: player.mixing and len(player.cst._parts) > 2)
        self.device.now = player.cst._parts[2].start + 0.1
        self.wait(lambda: titles == [A, C, B])
        self.assertIs(player.queue.current, b)
        self.assertIsNone(player.coming)
        self.assertEqual((len(self.device.loaded), self.device.seeks), (1, []))
        # Twice: at once.
        player.jump(a)
        self.wait(lambda: player.coming is a)
        player.jump(a)
        self.wait(lambda: titles == [A, C, B, A])
        self.assertEqual(len(self.device.loaded) + len(self.device.seeks), 2)
        self.device.state, self.device.reason = "IDLE", "CANCELLED"
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_choosing_one_that_is_not_ready_in_time(self):
        ready = threading.Event()
        player, thread, titles = self.player(12, slow={C: ready})
        self.wait(lambda: titles == [A] and player._preload)
        c = player.queue.entries[2]
        self.wait(lambda: player._preload.ready.is_set())
        self.device.now = 25
        player.jump(c)
        self.wait(lambda: player.coming is c)
        # The next one fills in.
        self.device.now = 41
        self.wait(lambda: len(player.cst._parts) == 2)
        self.device.now = player.cst._parts[1].start + 0.1
        self.wait(lambda: titles == [A, B])
        self.assertIs(player.coming, c)
        ready.set()
        self.wait(lambda: player.mixing and len(player.cst._parts) > 2)
        self.device.now = player.cst._parts[2].start + 0.1
        self.wait(lambda: titles == [A, B, C])
        self.assertEqual((len(self.device.loaded), self.device.seeks), (1, []))
        self.device.state, self.device.reason = "IDLE", "CANCELLED"
        thread.join(5)

    def test_choosing_one_that_fails(self):
        player, thread, titles = self.player(12)
        self.wait(lambda: titles == [A] and player._preload)
        a, b, c = player.queue.entries
        self.wait(lambda: player._preload.ready.is_set())
        with mock.patch.object(FakePrepared, "broken", (C,)):
            player.jump(c)
            self.wait(lambda: player._preload_failures)
        self.wait(lambda: player.coming is None)
        self.assertEqual((player.playing.entry, titles), (a, [A]))
        self.device.state, self.device.reason = "IDLE", "CANCELLED"
        thread.join(5)

    def test_joins_the_queue(self):
        player, thread, titles = self.player(2)
        for count, moment in ((1, 11), (2, 21), (3, 29)):
            self.wait(lambda: len(titles) == count)
            self.wait(lambda: player.cst._closing or len(player.cst._parts) > count)
            self.device.now = moment
        self.assertEqual((titles, len(self.device.loaded)), ([A, B, C], 1))
        self.device.state, self.device.reason = "IDLE", "FINISHED"
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(player.cst._folder)

    def pause(self, player, titles, at, minutes):
        """Pause for a while, until the device closes it."""
        now = [1000.0]
        patch = mock.patch("catt.queue_player.clock", lambda: now[0])
        patch.start()
        self.addCleanup(patch.stop)
        self.wait(lambda: titles == [A] and player._preload)
        self.wait(lambda: player._preload.ready.is_set())
        self.device.now, self.device.state = at, "PAUSED"
        time.sleep(0.1)
        now[0] += minutes * 60
        self.device.close_app()

    def test_a_long_pause(self):
        player, thread, titles = self.player(12)
        self.pause(player, titles, 20, 21)
        self.wait(lambda: player.cst._asleep)
        time.sleep(0.1)
        status = player.cst.media_status
        self.assertEqual(
            (status.player_state, player.cst._asleep.duration), ("PAUSED", 60)
        )
        self.assertEqual(status.adjusted_current_time, 20)
        self.assertEqual(len(self.device.loaded), 1)
        player.cst.seek(25)
        player.cst.play()
        self.wait(lambda: len(self.device.loaded) == 2)
        self.assertEqual(self.device.loaded[1][1], 25)
        self.assertTrue(self.device.app_active)
        self.assertIsNone(player.cst._asleep)
        # It is the same one: it isn't announced again, and the queue goes on.
        self.assertEqual(titles, [A])
        self.wait(lambda: player._preload and player._preload.ready.is_set())
        player.request("next")
        self.wait(lambda: player.mixing)
        self.device.now = player.cst._parts[1].start + 0.1
        self.wait(lambda: titles == [A, B])

    def test_next_after_a_long_pause(self):
        player, thread, titles = self.player(12)
        self.pause(player, titles, 20, 21)
        self.wait(lambda: player.cst._asleep)
        time.sleep(0.1)
        player.request("next")
        self.wait(lambda: titles == [A, B])
        self.assertEqual(self.device.loaded[1][1], 0)

    def test_previous_after_a_long_pause(self):
        player, thread, titles = self.player(12)
        self.pause(player, titles, 20, 21)
        self.wait(lambda: player.cst._asleep)
        time.sleep(0.1)
        player.request("previous")
        self.wait(lambda: len(self.device.loaded) == 2)
        self.assertEqual((self.device.loaded[1][1], titles), (0, [A]))

    def test_prepared_again_after_a_long_pause(self):
        with mock.patch("catt.queue_player.LONG_VIDEO", 50):
            player, thread, titles = self.player(12)
            first = None
            self.pause(player, titles, 20, 21)
            self.wait(lambda: player.cst._asleep)
            first = player._playing
            self.wait(lambda: first.stopped)
            player.cst.play()
            self.wait(lambda: len(self.device.loaded) == 2)
            self.wait(lambda: player._playing is not first)
        self.assertEqual(self.device.loaded[1][1], 20)
        self.assertEqual(player._playing.entry.video_id, A)

    def test_stopped_after_a_pause(self):
        player, thread, titles = self.player(12)
        self.pause(player, titles, 20, 21)
        self.wait(lambda: player.cst._asleep)
        player.cst.kill()
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_stopped_in_a_short_pause(self):
        player, thread, titles = self.player(12)
        self.pause(player, titles, 20, 3)
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_the_queue_is_kept_at_the_end_of_a_video(self):
        player, thread, titles = self.player(12)
        self.pause(player, titles, 45, 3)
        thread.join(5)
        args, options = self.store.save.call_args
        self.assertEqual((args[0], args[3]), ("youtube:" + B, 0))
        self.assertEqual(options["queue"], player._queue_id)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is needed")
class TestMix(Base):
    def setUp(self):
        super().setUp()
        mock.patch.stopall()

    def song(self, name, tone, size, rate, silence):
        """60 seconds of a tone, part of them silent."""
        path = os.path.join(self.folder, name)
        os.makedirs(path)
        whole = os.path.join(path, "whole.mp4")
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                "testsrc=s={}:r={}".format(size, rate), "-f", "lavfi", "-i",
                "sine=f={}:r=44100,volume=enable='{}':volume=0".format(tone, silence),
                "-t", "60", "-c:v", "libx264", "-preset", "ultrafast", "-g", "100",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2", whole,
            ],
            check=True,
        )  # fmt: skip
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-i", whole, "-c", "copy", "-f", "hls",
                "-bsf:v", "h264_mp4toannexb", "-hls_time", "6",
                "-hls_playlist_type", "event",
                "-hls_segment_filename", os.path.join(path, "s%05d.ts"),
                os.path.join(path, "index.m3u8"),
            ],
            check=True,
        )  # fmt: skip
        return SimpleNamespace(
            hq=SimpleNamespace(folder=path, url="http://tv/{}/i".format(name)),
            segments=[],
            tracks=[],
        )

    def test_the_sound_goes_on(self):
        old = Track(self.song("a", 440, "640x360", 24, "gt(t,57)"), 5)
        new = Track(self.song("b", 660, "320x240", 30, "lt(t,2)"), 5)
        self.assertAlmostEqual(old.end, 57, delta=0.1)
        self.assertAlmostEqual(new.start, 2, delta=0.1)
        mix = joined.Transition(old, new, self.folder, "mix")
        # Half of the mix: 2.5 seconds after the start of the new one.
        self.assertAlmostEqual(mix.switch + mix.origin, new.start + 2.5, delta=0.05)
        total = sum(duration for duration, _ in mix.segments)
        self.assertAlmostEqual(
            total + mix.origin, new.segments[mix.resume][0], delta=0.05
        )
        self.assert_continuous(old, old.tail, mix, new)

    def test_a_mix_before_the_end(self):
        song = self.song("a", 440, "640x360", 24, "0")
        old, new = Track(song, 5), Track(self.song("b", 660, "320x240", 30, "0"), 5)
        old.tail, old.end = 4, old.segments[4][0] + 5
        old.segments = old.segments[: joined._at(old.segments, old.end) + 2]
        mix = joined.Transition(old, new, self.folder, "mix")
        self.assertLess(mix.switch, 4)
        self.assert_continuous(old, 4, mix, new)

    def test_a_bridge(self):
        song = self.song("a", 440, "640x360", 24, "0")
        other = self.song("b", 440, "1280x720", 30, "0")
        old, new = Track(song), Track(other)
        bridge = joined.Bridge(old, 3, new, self.folder, "bridge")
        total = sum(duration for duration, _ in bridge.segments)
        self.assertAlmostEqual(
            old.segments[3][0] + total, new.segments[bridge.resume][0], delta=0.05
        )
        self.assert_continuous(old, 3, bridge, new)

    def test_without_a_sponsor(self):
        song = self.song("a", 440, "640x360", 24, "0")
        song.stream = SimpleNamespace(duration=60, local_ip="127.0.0.1")
        song.is_song = song.stopped = False
        song.segments = [Segment(*x) for x in SPONSORS]
        track = Track(song)
        clip = joined.Cut(track, song.segments[0], self.folder, "cut")
        # Up to where it starts, and from where it ends.
        self.assertAlmostEqual(
            track.segments[clip.first][0] + clip.switch, 20.3 - 0.2, delta=0.05
        )
        self.assertAlmostEqual(clip.switch + clip.origin, 33.1 + 0.2, delta=0.05)
        self.assert_continuous(track, clip.first, clip, track)

        cast = JoinedCast(self.device)
        self.addCleanup(cast.close)
        cast.load(song, 0, join=True)
        self.wait(lambda: not cast._held)
        self.assertAlmostEqual(cast._planned, 60 - 12.8 - 0.4, delta=0.1)
        self.assertIsNone(cast.left_out)
        self.device.now = 20
        self.assertAlmostEqual(cast.media_status.adjusted_current_time, 20)
        self.device.now = 21
        now = cast.media_status.adjusted_current_time
        self.assertAlmostEqual(now, 21 + 12.8 + 0.4, delta=0.1)
        self.assertIs(cast.left_out, song.segments[0])
        self.assertEqual(len(self.device.loaded), 1)
        # Seeks take it into account; and it is there if they ask for it.
        self.wait(lambda: cast._published > 40)
        cast.seek(34)
        self.wait(lambda: self.device.seeks)
        self.assertAlmostEqual(self.device.seeks[0], 34 - 12.8 - 0.4, delta=0.1)
        cast.seek(20.3)
        self.assertEqual(self.device.loaded[-1][1], 20.3)
        self.assertTrue(song.segments[0].skipped)
        self.assertFalse(cast._held)
        self.device.now = 50
        self.assertEqual(cast.media_status.adjusted_current_time, 50)

    def assert_continuous(self, old, cut, clip, new):
        # As a player hears it: one stream of AAC frames, from the three of them.
        files = [os.path.join(self.folder, name) for _, name in clip.segments]
        files = [old.segments[cut - 1][2], *files, new.segments[clip.resume][2]]
        sound, joins = b"", []
        for path in files:
            args = ["ffmpeg", "-v", "error", "-i", path, "-map", "0:a", "-c", "copy"]
            sound += subprocess.run(
                [*args, "-f", "adts", "-"], capture_output=True, check=True
            ).stdout
            joins.append(sound)
        samples = array.array("h")
        samples.frombytes(
            subprocess.run(
                ["ffmpeg", "-v", "error", "-i", "-", "-f", "s16le", "-ac", "1", "-"],
                input=sound, capture_output=True, check=True,
            ).stdout
        )  # fmt: skip
        # A cut in a tone would be a jump: far from what a sine can bend.
        peak = max(samples)
        bend = peak * (2 * math.pi * 660 / 44100) ** 2
        middle = samples[4096:-4096]
        worst = max(
            abs(middle[i + 1] - 2 * middle[i] + middle[i - 1])
            for i in range(1, len(middle) - 1)
        )
        self.assertLess(worst, 2.5 * bend)


if __name__ == "__main__":
    unittest.main()
