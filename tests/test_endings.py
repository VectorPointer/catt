import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from catt import cli
from catt.error import CastError
from catt.hq_stream import HQStream


def served(problem=None):
    return SimpleNamespace(problem=problem)


class Endings(unittest.TestCase):
    def track(self, reason, stream=None):
        status = SimpleNamespace(
            content_id="x",
            player_state="IDLE",
            idle_reason=reason,
            adjusted_current_time=1,
            duration=100,
        )
        cst = SimpleNamespace(
            losses=0,
            is_connected=True,
            other_app=False,
            media_status=status,
            wait_for=lambda *a, **k: True,
        )
        info = SimpleNamespace(video_title="t", duration=100)
        with (
            mock.patch.object(cli.resume_store, "save") as save,
            mock.patch.object(cli.resume_store, "forget") as forget,
            mock.patch.dict(cli._RUN, {"superseded_at": None}),
        ):
            try:
                cli._track_position(
                    cst, info, "k", "u", "t", True, 0, "x", served=stream
                )
            finally:
                self.saved, self.forgotten = save.called, forget.called

    def test_error_of_the_device(self):
        with self.assertRaisesRegex(CastError, "with an error: it can't play"):
            self.track("ERROR", served())
        self.assertTrue(self.saved)

    def test_direct_file(self):
        with self.assertRaises(CastError):
            self.track("ERROR")

    def test_cause_of_the_stream(self):
        with self.assertRaisesRegex(CastError, "with an error: HTTP error 403"):
            self.track("ERROR", served("HTTP error 403"))
        with self.assertRaisesRegex(CastError, "too early: cut"):
            self.track("FINISHED", served("cut"))
        self.assertFalse(self.forgotten)

    def test_normal_ends(self):
        self.track("FINISHED", served())
        self.assertTrue(self.forgotten)
        self.track("CANCELLED", served("cut"))
        self.track(None, served())


class Starting(unittest.TestCase):
    def wait(self, state, reason=None):
        status = SimpleNamespace(content_id="x", player_state=state, idle_reason=reason)
        cst = SimpleNamespace(media_status=status, wait_for=lambda *a, **k: False)
        with mock.patch.object(cli, "LOAD_ERROR_GRACE", 0.3):
            started = time.monotonic()
            return cli._wait_until_playing(cst, "x", 1), time.monotonic() - started

    def test_starts(self):
        self.assertTrue(self.wait("PLAYING")[0])

    def test_an_error_does_not_wait_for_the_timeout(self):
        result, seconds = self.wait("IDLE", "ERROR")
        self.assertFalse(result)
        self.assertLess(seconds, 0.9)


class Problem(unittest.TestCase):
    def problem(self, code, seconds, stderr=b"", live=False):
        stream = HQStream(None, None, "127.0.0.1", 1, duration=100)
        stream.live = live
        stream._ffmpeg = mock.Mock(poll=lambda: code)
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryFile() as err:
            stream._dir, stream._stderr = folder, err
            err.write(stderr)
            with open(folder + "/index.m3u8", "w") as f:
                f.write("#EXTINF:10.0,\ns.ts\n" * (seconds // 10))
            return stream.problem

    def test_whole(self):
        self.assertIsNone(self.problem(0, 100))
        self.assertIsNone(self.problem(None, 10))

    def test_cut(self):
        error = (
            b"[https @ 0x55d] HTTP error 403 Forbidden\n"
            b"[hls @ 0x55d] Failed to open segment 3 of playlist 0\n"
        )
        self.assertEqual(
            self.problem(0, 20, error), "the video was cut: HTTP error 403 Forbidden"
        )
        self.assertEqual(self.problem(1, 100), "the video was cut")
        self.assertEqual(self.problem(0, 20, live=True), "the video was cut")


if __name__ == "__main__":
    unittest.main()
