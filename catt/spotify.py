"""What songs a Spotify link points to, as its public pages say without an account.

Only their names: Spotify's audio is never used, the songs are looked for on YouTube.
"""

import json
import re
from collections import namedtuple

import requests

HOST = "open.spotify.com"
# Of the links that the phone app may share: a page that leads to the real one.
SHORT_HOSTS = ("spotify.link", "spotify.app.link")
_LINK = re.compile(
    r"https?://(?:open|play)\.spotify\.com/(?:intl-[\w-]+/)?(?:embed/)?(?:user/[^/?#]+/)?"
    r"(track|album|playlist|artist)/([0-9A-Za-z]{22})(?![0-9A-Za-z])"
)
_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_COUNT = re.compile(r'<meta name="music:song_count" content="(\d+)"')
# "Song - 2011 Remaster": the video is hardly ever called that.
_REMASTER = re.compile(r"\s+[-(\[]\s*(?:\d{4}\s+)?(?:digital\s+)?remaster.*$", re.I)
TIMEOUT = 10
# The page shows 100 songs at most, but local files among them are left out.
MANY = 90

Song = namedtuple("Song", "query duration")


class SpotifyError(Exception):
    """`reason`: "private" (or it doesn't exist) or "offline"."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _get(url):
    try:
        answer = requests.get(url, timeout=TIMEOUT)
    except requests.RequestException:
        raise SpotifyError("offline")
    if answer.status_code == 404:
        raise SpotifyError("private")
    if not answer.ok:
        raise SpotifyError("offline")
    return answer


def is_link(url):
    host = re.match(r"https?://([^/?#]+)", url, re.I)
    return bool(host) and host[1].lower() in (HOST, "play.spotify.com", *SHORT_HOSTS)


def _song(title, artist, milliseconds):
    title = _REMASTER.sub("", title)
    query = " - ".join(part for part in (artist, title) if part)
    return Song(query, milliseconds / 1000 if milliseconds else None)


def fetch_songs(url):
    """(songs, how many there are in the link: more than those if it is long)."""
    link = _LINK.match(url)
    if not link and not re.match(r"https?://[^/]*spotify\.com/", url, re.I):
        answer = _get(url)
        link = _LINK.match(answer.url) or _LINK.search(answer.text)
    if not link:
        raise SpotifyError("private")
    kind, identifier = link.groups()
    page = _get("https://{}/embed/{}/{}".format(HOST, kind, identifier)).text
    try:
        data = json.loads(_DATA.search(page)[1])["props"]["pageProps"]
        if data.get("status") == 404:
            raise SpotifyError("private")
        entity = data["state"]["data"]["entity"]
        if kind == "track":
            artist = entity["artists"][0]["name"] if entity.get("artists") else ""
            return [_song(entity["name"], artist, entity.get("duration"))], 1
        songs = [
            # Artists are separated with a comma and a no-break space; others are part
            # of their names.
            _song(
                track["title"],
                (track.get("subtitle") or "").split(",\xa0")[0],
                track.get("duration"),
            )
            for track in entity.get("trackList") or ()
            if track.get("title") and track.get("entityType", "track") == "track"
        ]
    except (TypeError, KeyError, IndexError, ValueError, AttributeError):
        # The page has changed.
        raise SpotifyError("offline")
    total = len(songs)
    if kind == "playlist" and total >= MANY:
        try:
            count = _COUNT.search(
                _get("https://{}/playlist/{}".format(HOST, identifier)).text
            )
            total = max(total, int(count[1]) if count else 0)
        except SpotifyError:
            pass
    return songs, total
