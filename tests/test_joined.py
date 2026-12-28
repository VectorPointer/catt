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


class Device:
    """Plays what it is told. The tests move its clock."""

    cc_name = "TV"
    app_active = True

    def __init__(self):
        self.loaded, self.seeks = [], []
        self.stuck = False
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
        )

    def add_media_listener(self, listener):
        pass

    def play_media_url(self, url, current_time=None, **kwargs):
        self.loaded.append((url, current_time))
        self.url, self.state, self.now = url, "PLAYING", current_time

    def seek(self, position):
        self.seeks.append(position)
        if not self.stuck:
            self.now = position

    def kill(self):
        pass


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
        is_song=is_song,
        stopped=False,
    )


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.device = Device()

    def wait(self, condition):
        deadline = time.monotonic() + 10
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)


class TestJoined(Base):
    def setUp(self):
        super().setUp()
        self.cast = JoinedCast(self.device)
        self.addCleanup(self.cast.close)
        self.a = stream(self.folder, "a", [6] * 10)
        self.b = stream(
            self.folder, "b", [6] * 10,
            [(0, 13, "music_offtopic", "auto"), (47, 60, "music_offtopic", "auto")],
        )  # fmt: skip

    def playlist(self):
        name = self.device.url.rpartition("/")[2]
        with open(os.path.join(self.cast._folder, name)) as f:
            return f.read()

    def join(self, prepared):
        self.cast.join(prepared)
        self.wait(lambda: not self.cast._joining)

    def test_one_after_the_other(self):
        self.cast.load(self.a, 5, join=True, title="A")
        self.assertEqual(self.device.loaded, [(self.device.url, 5)])
        self.assertNotIn("ENDLIST", self.playlist())
        self.assertEqual(self.cast.remaining, 55)
        self.assertFalse(self.cast.has(self.b))
        self.join(self.b)
        self.assertTrue(self.cast.has(self.b))
        self.assertIsNone(self.cast.remaining)
        # Only the part with music, as far as segments allow.
        self.assertEqual(
            re.findall(r"tv/(b/s\d+)", self.playlist()),
            ["b/s0000{}".format(i) for i in range(2, 8)],
        )
        status = self.cast.media_status
        self.assertEqual((status.content_id, status.duration), (self.a.hq.url, 60))

        self.device.now = 61
        status = self.cast.media_status
        self.assertEqual(
            (status.player_state, status.idle_reason), ("IDLE", "FINISHED")
        )
        self.cast.load(self.b, 13, join=True, title="B")
        status = self.cast.media_status
        self.assertEqual(
            (status.content_id, status.player_state, status.adjusted_current_time),
            (self.b.hq.url, "PLAYING", 13),
        )
        self.assertEqual((len(self.device.loaded), self.device.seeks), (1, []))
        self.assertFalse(self.cast.shows_tracks_of(self.b))

        self.cast.seek(30)
        self.assertEqual(self.device.seeks, [78])
        self.assertEqual(self.cast.media_status.adjusted_current_time, 30)
        # What was left out can't be reached.
        self.cast.seek(2)
        self.assertEqual(self.device.seeks[-1], 60)
        self.assertEqual(self.playlist().count("DISCONTINUITY"), 1)
        self.cast.finish()
        self.assertIn("ENDLIST", self.playlist())
        self.device.state, self.device.reason, self.device.now = "IDLE", "FINISHED", 0
        self.assertEqual(self.cast.media_status.idle_reason, "FINISHED")

    def test_next_and_previous_do_not_load(self):
        self.cast.load(self.a, 0, join=True)
        self.join(self.b)
        self.cast.load(self.b, 0, join=True)
        self.assertEqual(self.device.seeks, [60])
        self.cast.load(self.a, 0, join=True)
        self.assertEqual(self.device.seeks, [60, 0])
        self.assertEqual(self.cast.media_status.content_id, self.a.hq.url)
        self.assertEqual(self.cast.media_status.player_state, "PLAYING")
        # Another one does.
        self.cast.load(stream(self.folder, "c", [6] * 9), 0, join=True)
        self.assertEqual(len(self.device.loaded), 2)

    def test_a_seek_that_does_not_work(self):
        self.cast.load(self.a, 0, join=True)
        self.device.stuck = True
        with mock.patch("catt.joined.SEEK_TIMEOUT", 1.2):
            self.cast.seek(40)
            # Meanwhile, it is where it is going to be.
            self.assertEqual(self.cast.media_status.adjusted_current_time, 40)
            self.wait(lambda: len(self.device.loaded) == 2)
        self.assertEqual(self.device.loaded[1][1], 40)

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
        self.assertIn("ENDLIST", self.playlist())
        self.assertNotIn("/b/", self.playlist())


class TestQueue(Base):
    def test_joins_the_queue(self):
        folder = self.folder

        class Streamed(FakePrepared):
            def start(self):
                super().start()
                if self.entry:
                    made = stream(folder, self.entry.video_id, [5, 5])
                    self.hq = made.hq
                    self.hq.succeeded, self.hq.description = True, "HD"
                    self.hq.wait_until_remuxed = lambda timeout: True
                    self.stream.local_ip = "127.0.0.1"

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
        player = queue_player.QueuePlayer(
            self.device, None, PlayQueue(entries(A, B, C)), lambda: None, 1,
            on_playing=lambda s: titles.append(s.video_id),
        )  # fmt: skip
        thread = threading.Thread(target=player.run, daemon=True)
        thread.start()
        for count, moment in ((1, 11), (2, 21), (3, 29)):
            self.wait(lambda: len(titles) == count)
            self.wait(lambda: player.cst._ended or len(player.cst._parts) > count)
            self.device.now = moment
        self.assertEqual((titles, len(self.device.loaded)), ([A, B, C], 1))
        self.device.state, self.device.reason = "IDLE", "FINISHED"
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(player.cst._folder)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is needed")
class TestMix(Base):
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
        # As a player hears it: one stream of AAC frames, from the three of them.
        files = [os.path.join(self.folder, name) for _, name in mix.segments]
        files = [old.segments[old.tail - 1][2], *files, new.segments[mix.resume][2]]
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
