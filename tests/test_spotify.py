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

        def get(url, timeout):
            self.asked.append(url)
            text = next(t for name, t in pages.items() if name in url)
            return mock.Mock(url=url, text=text, status_code=200, ok=True)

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
