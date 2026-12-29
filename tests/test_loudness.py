import functools
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import SimpleHTTPRequestHandler
from http.server import ThreadingHTTPServer
from unittest import mock

from catt import hq_stream
from catt import loudness


class TestCorrection(unittest.TestCase):
    def test_loud(self):
        self.assertAlmostEqual(loudness.correction(-7.4, 2.2), -6.6)

    def test_quiet(self):
        self.assertAlmostEqual(loudness.correction(-17.1, -5.2), 3.1)

    def test_quiet_with_high_peaks(self):
        self.assertAlmostEqual(loudness.correction(-24, -1), 6)
        self.assertEqual(loudness.correction(-16, 5.5), 0)

    def test_left_alone(self):
        self.assertEqual(loudness.correction(-14.6, -1), 0)
        self.assertEqual(loudness.correction(-70, -60), 0)


class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is needed")
class TestStream(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        handler = functools.partial(Quiet, directory=self.folder)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.address = "http://127.0.0.1:{}/".format(server.server_address[1])

    def stream(self, volume, **options):
        """A song of 20 seconds, silent from 10 to 11 to know if it is in time."""
        sound = "sine=440:r=44100:d=20,volume={}dB,volume=0:enable='between(t,10,11)'"
        run = functools.partial(subprocess.run, check=True)
        ffmpeg = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i"]
        run([*ffmpeg, "testsrc=s=320x180:r=25:d=20", "-c:v", "libx264",
             "-preset", "ultrafast", self.folder + "/v.mp4"])  # fmt: skip
        run([*ffmpeg, sound.format(volume), "-ac", "2", "-c:a", "aac",
             self.folder + "/a.m4a"])  # fmt: skip
        formats = [
            {
                "url": self.address + name,
                "filesize": os.path.getsize(os.path.join(self.folder, name)),
            }
            for name in ("v.mp4", "a.m4a")
        ]
        stream = hq_stream.HQStream(*formats, "127.0.0.1", 0, duration=20, **options)
        self.addCleanup(stream.stop)
        with mock.patch.object(hq_stream, "_uses_range_param", return_value=False):
            with mock.patch.object(hq_stream._RangeProxyHandler, "do_GET", self.whole):
                stream.start()
                stream.wait_until_remuxed(30)
        return stream

    @staticmethod
    def whole(handler):
        """This server doesn't know about ranges."""
        url, _, size = handler.server.tracks[handler.path.strip("/")]
        data = handler.server.session.get(url).content
        handler.send_response(200)
        handler.send_header("Content-Length", str(size))
        handler.end_headers()
        try:
            handler.wfile.write(data)
        except OSError:
            pass

    def silence_starts(self, path):
        report = subprocess.run(
            ["ffmpeg", "-i", path, "-af", "silencedetect=n=-60dB:d=0.5", "-f", "null",
             "-"], capture_output=True, text=True,
        ).stderr  # fmt: skip
        return float(report.partition("silence_start: ")[2].split()[0])

    def test_quiet_and_loud_end_up_the_same(self):
        original = os.path.join(self.stream(-12).folder, "index.m3u8")
        beep = self.silence_starts(original)
        for volume in (-12, 14):
            with self.subTest(volume=volume):
                stream = self.stream(volume, level=True)
                path = os.path.join(stream.folder, "index.m3u8")
                self.assertAlmostEqual(loudness.measure(path)[0], loudness.TARGET, delta=0.6)
                self.assertLessEqual(loudness.measure(path)[1], 0)
                self.assertAlmostEqual(self.silence_starts(path), beep, delta=0.005)

    def test_untouched_by_default(self):
        stream = self.stream(-12)
        original = loudness.measure(self.folder + "/a.m4a")
        served = loudness.measure(os.path.join(stream.folder, "index.m3u8"))
        self.assertAlmostEqual(served[0], original[0], delta=0.2)

    def test_goes_on_if_the_audio_can_not_be_measured(self):
        with mock.patch.object(hq_stream.HQStream, "_download_audio", lambda *a: None):
            stream = self.stream(-12, level=True)
        self.assertTrue(stream.succeeded)


if __name__ == "__main__":
    unittest.main()
