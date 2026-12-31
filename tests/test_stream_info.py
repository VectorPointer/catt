import contextlib
import io
import unittest
from unittest import mock

from catt.error import ExtractionError
from catt.stream_info import StreamInfo

THUMBNAILS = {"format_id": "sb0", "vcodec": "none", "acodec": "none", "url": "x"}
VIDEO = {"format_id": "18", "vcodec": "avc1", "acodec": "mp4a", "url": "http://v/"}


class TestNothingPlayable(unittest.TestCase):
    """YouTube sometimes answers with nothing but thumbnails."""

    def get(self, *answers):
        self.asked = 0

        def extract(ydl, url, process):
            formats = answers[self.asked]
            self.asked += 1
            if formats == [THUMBNAILS]:
                ydl.report_warning("Some formats may be missing")
            return {"id": "a", "title": "a", "extractor": "youtube", "duration": 9,
                    "formats": formats}  # fmt: skip

        with (
            mock.patch("yt_dlp.YoutubeDL.YoutubeDL.extract_info", extract),
            mock.patch(
                "yt_dlp.YoutubeDL.YoutubeDL.process_ie_result", lambda s, i, **k: i
            ),
        ):
            return StreamInfo("http://youtube/")

    def test_asks_again(self):
        self.assertEqual(self.get([THUMBNAILS], [VIDEO]).video_url, "http://v/")
        self.assertEqual(self.asked, 2)

    def test_only_once_and_says_why(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ExtractionError, "may be missing"):
                self.get([THUMBNAILS], [THUMBNAILS])
        self.assertEqual(self.asked, 2)

    def test_the_usual(self):
        self.get([THUMBNAILS, VIDEO])
        self.assertEqual(self.asked, 1)


if __name__ == "__main__":
    unittest.main()
