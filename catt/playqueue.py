"""Queue of YouTube videos to cast one after another with -H.

The YouTube app on the Chromecast can play playlists by itself, but with ads and
without catt's stream. Here catt keeps the queue: it reads the playlist, casts
each video like a single one and prepares the next while one plays. When the
playlist ends it can go on with YouTube's "mix" (its recommendations for a video).
"""

import itertools
import random
import re
import threading
from urllib.parse import parse_qs
from urllib.parse import urlencode
from urllib.parse import urlparse

import yt_dlp

from . import watched

YOUTUBE_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com")
MUSIC_HOST = "music.youtube.com"
VIDEO_ID = re.compile(r"^[\w-]{11}$")
PLAYLIST_ID = re.compile(r"[\w-]+", re.A)
# YouTube's own limit is 5000: reading that many takes minutes.
MAX_ENTRIES = 500
# What a queue can grow to.
MAX_QUEUE = 2000
# Mixes are endless: read a bit, and ask for another one when they run out.
MIX_ENTRIES = 25
# Going back further than this into a song restarts it, instead of going to the
# previous one.
RESTART_AFTER = 5

_UNAVAILABLE = ("[Private video]", "[Deleted video]")


class PlaylistLink:
    """What a YouTube link points to: a video, a playlist, or one within the other."""

    def __init__(self, video_id, playlist_id, music, url):
        self.video_id = video_id
        self.playlist_id = playlist_id
        self.music = music
        self.url = url

    @classmethod
    def parse(cls, url, single=False):
        """The link's parts, or None if it isn't a YouTube playlist or a
        YouTube Music song (or, with `single`, any YouTube video)."""
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if host == "youtu.be":
            video_id = parsed.path.strip("/")
        elif host in YOUTUBE_HOSTS or host == MUSIC_HOST:
            if parsed.path not in ("/watch", "/playlist"):
                return None
            video_id = query.get("v") if parsed.path == "/watch" else None
        else:
            return None
        if video_id and not VIDEO_ID.fullmatch(video_id):
            return None
        if not PLAYLIST_ID.fullmatch(query.get("list", "x")):
            return None
        playlist_id, music = query.get("list"), host == MUSIC_HOST
        if not playlist_id and not ((music or single) and video_id):
            return None
        return cls(video_id, playlist_id, music, url)

    @property
    def video_url(self):
        """The link without its playlist (it may carry a &t= start time)."""
        parsed = urlparse(self.url)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        params = {"v": self.video_id}
        if "t" in query:
            params["t"] = query["t"]
        return "https://www.youtube.com/watch?" + urlencode(params)


class Entry:
    _keys = itertools.count(1)

    def __init__(self, video_id, title=None, duration=None, playlist_id=None, url=None,
                 channel=None, guest=False):  # fmt: skip
        # The same video may be several times in a queue.
        self.key = next(self._keys)
        self.video_id = video_id
        self.title = title
        self.duration = duration
        self.channel = channel
        # Added through a tunnel, maybe by somebody else (or recommended because of
        # that): it isn't marked as watched.
        self.guest = guest
        # Where it comes from, so `catt resume` can go on with the rest.
        self.playlist_id = playlist_id
        self.url = url or "https://www.youtube.com/watch?v={}".format(video_id)

    def to_dict(self):
        fields = ("video_id", "title", "duration", "playlist_id", "channel", "guest")
        return {name: getattr(self, name) for name in fields}

    @property
    def queue_url(self):
        """Link to this video within its playlist."""
        url = "https://www.youtube.com/watch?v={}".format(self.video_id)
        return url + "&list=" + self.playlist_id if self.playlist_id else url


def fetch_entries(playlist_id, video_id=None, browser=None, limit=MAX_ENTRIES):
    """(title, entries) of a playlist, without the videos that can't be played.

    With `browser` (a watched.parse_browser() tuple) it is read as the account
    signed in there, for private playlists and personal mixes; if that fails,
    signed out. Raises RuntimeError saying why it can't be read.
    """
    if video_id:
        url = "https://www.youtube.com/watch?v={}&list={}".format(video_id, playlist_id)
    else:
        url = "https://www.youtube.com/playlist?list={}".format(playlist_id)
    options = {"extract_flat": "in_playlist", "playlistend": limit}
    data = error = None
    for account in (browser, None) if browser else (None,):
        try:
            if account:
                ydl, _, signed_in = watched.open_session(account, **options)
                if not signed_in:
                    ydl.close()
                    continue
            else:
                ydl = yt_dlp.YoutubeDL(
                    {"quiet": True, "no_warnings": True, "logger": _Quiet(), **options}
                )
            with ydl:
                data = ydl.extract_info(url, download=False)
        except (yt_dlp.utils.DownloadError, RuntimeError, OSError) as e:
            error = error or e
            continue
        if data and data.get("entries"):
            break
    if not data or not data.get("entries"):
        reason = str(error).removeprefix("ERROR: ") if error else "it is empty"
        raise RuntimeError(reason)
    entries = [
        Entry(
            e["id"],
            e.get("title"),
            e.get("duration"),
            playlist_id,
            channel=e.get("channel") or e.get("uploader"),
        )
        for e in data["entries"]
        if e
        and e.get("id")
        and e.get("title") not in _UNAVAILABLE
        and e.get("live_status") not in ("is_live", "is_upcoming")
    ]
    return data.get("title"), entries


class _Quiet:
    def debug(self, msg):
        pass

    info = warning = error = debug


class PlayQueue:
    """The videos to play and which one is being played.

    `more(entry)` returns entries to go on with after the last one (a mix); it is
    asked for when the queue is about to run out, if autoplay is on.
    """

    def __init__(self, entries, index=0, more=None):
        self.entries = entries
        self.index = index
        self._more = more
        self._lock = threading.RLock()
        # Changes with the queue, for whoever shows or saves it.
        self.version = 0
        # The next one, once the device has it: it can't be another anymore.
        self._given = None

    @classmethod
    def from_playlist(cls, entries, link, shuffle=False, more=None):
        """Start at the link's video, or else at the beginning."""
        entries, index = list(entries), 0
        if link.video_id:
            found = [i for i, e in enumerate(entries) if e.video_id == link.video_id]
            if found:
                index = found[0]
            else:
                # Beyond the limit, or a mix that changed since.
                entries.insert(0, Entry(link.video_id, playlist_id=link.playlist_id))
            entries[index].url = link.video_url
        if shuffle:
            first = [entries.pop(index)] if link.video_id else []
            random.shuffle(entries)
            entries, index = first + entries, 0
        return cls(entries, index, more)

    @property
    def current(self):
        return self.entries[self.index]

    @property
    def position(self):
        return "{}/{}".format(self.index + 1, len(self.entries))

    @property
    def has_next(self):
        return self._more is not None or self.index + 1 < len(self.entries)

    @property
    def has_previous(self):
        return self.index > 0

    @property
    def upcoming(self):
        """The entry after the current one, if already known (never blocks)."""
        following = self.entries[self.index + 1 : self.index + 2]
        return following[0] if following else None

    @property
    def preceding(self):
        return self.entries[self.index - 1] if self.index else None

    def drop(self, entry):
        """Remove an upcoming entry that can't be played."""
        with self._lock:
            if entry in self.entries[self.index + 1 :]:
                self.entries.remove(entry)
                self.version += 1

    def peek(self):
        """The entry after the current one, or None. May block, to get more."""
        with self._lock:
            if self.index + 1 >= len(self.entries) and self._more:
                known = {e.video_id for e in self.entries}
                new = []
                last = self.entries[-1]
                for entry in self._more(last):
                    if entry.video_id not in known:
                        entry.guest = last.guest
                        known.add(entry.video_id)
                        new.append(entry)
                if new:
                    self.entries.extend(new)
                    self.version += 1
                else:
                    self._more = None
            if self.index + 1 < len(self.entries):
                return self.entries[self.index + 1]
            return None

    def advance(self):
        with self._lock:
            if self.peek() is None:
                return False
            self.index += 1
            self.version += 1
            return True

    def back(self):
        with self._lock:
            if self.index == 0:
                return False
            self.index -= 1
            self.version += 1
            return True

    # --- changes while it plays. The current one and those before stay where they are,
    # so its index is still valid for whoever is using it. ---

    def give(self, entry):
        """Settle the next one, because the device is being told of it. False if it
        isn't the next one anymore."""
        with self._lock:
            if self.upcoming is not entry:
                return False
            if self._given is not entry:
                self._given = entry
                self.version += 1
            return True

    @property
    def settled(self):
        """The next one if it can't be changed anymore, or None."""
        upcoming = self.upcoming
        return upcoming if upcoming and upcoming is self._given else None

    @property
    def _free(self):
        """Index of the first one that can be changed."""
        return self.index + (2 if self.settled else 1)

    def find(self, key):
        return next((e for e in list(self.entries) if e.key == key), None)

    def describe(self, entry, title, channel, duration):
        """Fill in what the link didn't tell."""
        with self._lock:
            if not entry.title:
                entry.title = title
                entry.channel = entry.channel or channel
                entry.duration = entry.duration or duration
                self.version += 1

    def jump(self, entry):
        """Go to any of them."""
        with self._lock:
            if entry not in self.entries:
                return False
            self.index = self.entries.index(entry)
            self.version += 1
            return True

    def add(self, entries, following=False, after=None):
        """Add videos after the current one, after a given one (if it is still there)
        or at the end. Returns how many."""
        with self._lock:
            entries = entries[: max(0, MAX_QUEUE - len(self.entries))]
            at = self._free if following else len(self.entries)
            if after in self.entries:
                at = max(self._free, self.entries.index(after) + 1)
            self.entries[at:at] = entries
            self.version += 1
            return len(entries)

    def move(self, entry, before=None):
        """Put one that is yet to be played before another, or at the end."""
        with self._lock:
            free = self.entries[self._free :]
            if entry not in free or (before and before not in free) or entry is before:
                return False
            free.remove(entry)
            free.insert(free.index(before) if before else len(free), entry)
            self.entries[self._free :] = free
            self.version += 1
            return True

    def remove(self, entry):
        with self._lock:
            if entry not in self.entries[self._free :]:
                return False
            self.entries.remove(entry)
            self.version += 1
            return True

    def clear(self):
        """Leave nothing after the current one."""
        with self._lock:
            del self.entries[self._free :]
            self.version += 1

    def shuffle(self):
        with self._lock:
            free = self.entries[self._free :]
            random.shuffle(free)
            self.entries[self._free :] = free
            self.version += 1
