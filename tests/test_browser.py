import unittest
from unittest import mock

from catt.browser import find_playing
from catt.browser import media_kind
from catt.browser import _Search

PAGE = "https://site.test/live"


class MediaKind(unittest.TestCase):
    def test_kinds(self):
        for url, mime, kind in (
            ("https://a.test/x.m3u8?t=1", "", "hls"),
            ("https://a.test/play", "application/vnd.apple.mpegurl", "hls"),
            ("https://a.test/v.mp4", "video/mp4", "file"),
            ("https://a.test/s1.m4s", "video/mp4", None),
            ("https://ad.doubleclick.net/v.mp4", "video/mp4", None),
            ("https://notdoubleclick.net.test/v.mp4", "", "file"),
            ("blob:https://a.test/1", "video/mp4", None),
            ("https://a.test/page", "text/html", None),
        ):
            with self.subTest(url):
                self.assertEqual(media_kind(url, mime), kind)


class Search(unittest.TestCase):
    def setUp(self):
        self.browser = mock.Mock()
        self.browser.send.side_effect = range(1, 100)
        self.search = _Search(self.browser, PAGE)
        self.attach("main", "page")

    def attach(self, session, kind):
        target = {"type": kind, "targetId": session}
        self.search.handle(
            {
                "method": "Target.attachedToTarget",
                "params": {"sessionId": session, "targetInfo": target},
            }
        )

    def load(self, url, mime="", referer=None, status=200):
        headers = {"Referer": referer} if referer else {}
        for event, params in (
            ("requestWillBeSent", {"request": {"headers": headers}}),
            (
                "responseReceived",
                {"response": {"url": url, "mimeType": mime, "status": status}},
            ),
        ):
            params["requestId"] = url
            self.search.handle({"method": "Network." + event, "params": params})

    def test_playlist_over_its_pieces(self):
        self.load("https://a.test/init.mp4", "video/mp4")
        self.load("https://a.test/m.m3u8", referer="https://player.test/")
        self.load("https://a.test/gone.m3u8", status=404)
        self.assertEqual(
            self.search.best(), [("https://a.test/m.m3u8", "https://player.test/")]
        )

    def test_embedded_player(self):
        self.attach("frame", "iframe")
        self.search.play()
        for check, session in list(self.search._checks.items()):
            value = {
                "url": "https://yt.test/embed/1",
                "playing": True,
                "title": session,
            }
            self.search.handle({"id": check, "result": {"result": {"value": value}}})
        self.assertEqual(self.search.best(), [("https://yt.test/embed/1", PAGE)])
        self.assertEqual(self.search.title, "main")

    def test_popups_are_closed(self):
        self.attach("popup", "page")
        self.browser.send.assert_called_with("Target.closeTarget", targetId="popup")
        self.assertEqual(self.search.page, "main")


class FindPlaying(unittest.TestCase):
    def test_only_websites(self):
        with mock.patch("catt.browser._Browser") as opened:
            self.assertEqual(find_playing("file:///etc/passwd"), (None, []))
        opened.assert_not_called()


if __name__ == "__main__":
    unittest.main()
