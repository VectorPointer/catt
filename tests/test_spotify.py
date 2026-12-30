import json
import unittest
from unittest import mock

from catt import spotify

ID = "5" * 22


def page(**data):
    return '<script id="__NEXT_DATA__" type="application/json">{}</script>'.format(
        json.dumps({"props": {"pageProps": data}})
    )


def entity(**data):
    return page(state={"data": {"entity": data}})


class TestSpotify(unittest.TestCase):
    def fetch(self, url, **pages):
        """`pages`: the text of each one, by the kind in its address."""
        self.asked = []

        def get(url, timeout, allow_redirects, stream):
            self.assertFalse(allow_redirects)
            self.asked.append(url)
            text = next(t for name, t in pages.items() if name in url)
            answer = mock.MagicMock(status_code=200, ok=True, is_redirect=False)
            answer.__enter__.return_value = answer
            if text.startswith("to "):
                answer.is_redirect = True
                answer.headers = {"Location": text[3:]}
            answer.iter_content = lambda _: iter([text.encode()])
            return answer

        with mock.patch("catt.spotify.requests.get", get):
            return spotify.fetch_songs(url)

    def test_links(self):
        for url in (
            "https://open.spotify.com/track/x",
            "https://spotify.link/x",
            "https://OPEN.spotify.com/track/x",
        ):
            self.assertTrue(spotify.is_link(url))
        for url in ("https://youtu.be/x", "https://spotify.com.example.com/", ""):
            self.assertFalse(spotify.is_link(url))

    def test_song(self):
        text = entity(
            name="Song - 2011 Remaster", artists=[{"name": "A"}, {"name": "B"}],
            duration=200000,
        )  # fmt: skip
        url = "https://open.spotify.com/intl-es/track/{}?si=x".format(ID)
        self.assertEqual(self.fetch(url, embed=text), ([("A - Song", 200.0)], 1))
        self.assertEqual(self.asked, ["https://open.spotify.com/embed/track/" + ID])

    def test_list(self):
        tracks = [
            {"title": "S", "subtitle": "Tyler, The Creator,\xa0B", "duration": 1000},
            {"title": "episode", "entityType": "episode"},
        ]
        url = "https://open.spotify.com/album/" + ID
        songs, total = self.fetch(url, embed=entity(trackList=tracks))
        self.assertEqual((songs, total), ([("Tyler, The Creator - S", 1.0)], 1))
        count = '<meta name="music:song_count" content="250"/>'
        url = "https://open.spotify.com/playlist/" + ID
        songs, total = self.fetch(
            url, embed=entity(trackList=tracks[:1] * 100), playlist=count
        )
        self.assertEqual((len(songs), total), (100, 250))

    def test_short_link(self):
        real = '<a href="https://open.spotify.com/track/{}?x">'.format(ID)
        text = entity(name="S", artists=[], duration=0)
        songs, _ = self.fetch("https://spotify.link/abc", embed=text, link=real)
        self.assertEqual(songs, [("S", None)])

    def test_redirects_only_within_spotify(self):
        text = entity(name="S", artists=[], duration=0)
        real = "https://open.spotify.com/track/" + ID
        songs, _ = self.fetch("http://spotify.link/a", embed=text, link="to " + real)
        self.assertEqual(songs, [("S", None)])
        self.assertEqual(self.asked[0], "https://spotify.link/a")
        self.assertEqual(len(self.asked), 2)
        for target in (
            "http://127.0.0.1:47800/",
            "http://192.168.0.1/track",
            "https://192.168.0.1/",
            "//169.254.169.254/latest",
            "http://open.spotify.com/x",
            "https://open.spotify.com@127.0.0.1/",
            "https://open.spotify.com:22/",
            "https://open.spotify.com.example.com/",
            "file:///etc/passwd",
            "https://spotify.link/again",
        ):
            with self.subTest(target=target):
                with self.assertRaises(spotify.SpotifyError):
                    self.fetch("https://spotify.link/a", link="to " + target)
                self.assertEqual(
                    {url.split("/")[2] for url in self.asked}, {"spotify.link"}
                )

    def test_huge_page(self):
        with mock.patch.object(spotify, "MAX_PAGE", 10):
            with self.assertRaises(spotify.SpotifyError):
                self.fetch("https://spotify.link/a", link="x" * 20)

    def test_errors(self):
        url = "https://open.spotify.com/playlist/" + ID
        for text, reason in (
            (page(status=404), "private"),
            (page(other=1), "offline"),
            ("nothing", "offline"),
        ):
            with self.assertRaises(spotify.SpotifyError) as raised:
                self.fetch(url, embed=text)
            self.assertEqual(raised.exception.reason, reason)
