"""Where a video plays each part of a song.

Lyrics are timed for the recording of the album, and music videos have scenes before,
after and in the middle of it. The sound of both is compared: YouTube Music has the
recording. It is the usual way (as in the BBC's audio-offset-finder), by parts.
"""

import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import requests
import yt_dlp

from .hq_stream import _ranged_request

try:
    import numpy
except ImportError:
    numpy = None

RATE = 4000
PART = 10
# How alike the same sound is, at least. Measured: 0.9 or more, and different songs
# up to 0.06.
ALIKE = 0.5
# Parts that must be found, of all those of the song.
FOUND = 0.4
# Parts with this difference (seconds) go together.
SAME = 0.03
# How much better a change of offset must be than none.
CHANGE = 0.3
CANDIDATES = 2
WATCH = "https://www.youtube.com/watch?v="
ATTEMPTS = 4
MAX_SIZE = 10_000_000
TIMEOUT = 15
MAX_CACHED = 1000


class Alignment:
    """`parts`: for each PART seconds of the recording, how much later the video plays
    them (None: it doesn't)."""

    def __init__(self, duration, parts):
        self.duration = duration
        self.parts = parts

    def move(self, lines, duration):
        """Lines of lyrics, when the video sings them."""
        moved = []
        for start, end, text, words in lines:
            offset = self.parts[min(int(max(0, start) / PART), len(self.parts) - 1)]
            if offset is not None and 0 <= start + offset < duration:
                moved.append([start + offset, end + offset, text, words])
        moved.sort(key=lambda line: line[0])
        for line, following in zip(moved, moved[1:]):
            line[1] = min(line[1], following[0])
        if moved:
            moved[-1][1] = min(moved[-1][1], duration)
        return [tuple(line) for line in moved if line[1] > line[0]]


def _extract(url, flat=False):
    options = {
        "quiet": True, "no_warnings": True, "noprogress": True, "extract_flat": flat,
        "playlist_items": "1-{}".format(CANDIDATES), "socket_timeout": TIMEOUT,
    }  # fmt: skip
    with yt_dlp.YoutubeDL(options) as ydl:
        return ydl.extract_info(url, download=False) or {}


def _sound(info):
    """The samples of a video."""
    try:
        return _download(info)
    except requests.RequestException:
        # YouTube refuses some links at random: others may work.
        return _download(_extract(WATCH + info["id"]))


def _download(info):
    """The samples of a video, from its lightest audio."""
    formats = [
        f
        for f in info.get("formats") or []
        if f.get("vcodec") == "none"
        and f.get("acodec") not in (None, "none")
        and f.get("protocol") in ("https", "http")
        and "drc" not in str(f.get("format_id"))
    ]
    if not formats:
        raise ValueError("no audio")
    # Not another language's.
    best = max(f.get("language_preference") or -1 for f in formats)
    formats = [f for f in formats if (f.get("language_preference") or -1) == best]
    formats.sort(key=lambda f: f.get("abr") or f.get("tbr") or 1000)
    for audio in formats[:ATTEMPTS]:
        # Without a range, YouTube sends it at the speed it is played.
        url, headers = _ranged_request(
            audio["url"], audio.get("http_headers"), 0, MAX_SIZE - 1
        )
        resp = requests.get(url, headers=headers, timeout=TIMEOUT)
        if resp.ok:
            break
        # Some are refused at random.
    resp.raise_for_status()
    pcm = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", "-", "-ac", "1", "-ar", str(RATE),
         "-f", "s16le", "-"],
        input=resp.content, capture_output=True, timeout=60, check=True,
    ).stdout  # fmt: skip
    return numpy.frombuffer(pcm, "<i2").astype("float32")


def compare(video, song):
    """The parts of the song in the video (see Alignment), or None if it isn't there."""
    length = PART * RATE
    starts = range(0, len(song) - length + 1, length)
    if len(video) <= length or not starts:
        return None
    size = 1 << (len(video) + length).bit_length()
    spectrum = numpy.fft.rfft(video, size)
    energy = numpy.concatenate([[0], numpy.cumsum(video.astype("float64") ** 2)])
    loud = numpy.sqrt(numpy.maximum(energy[length:] - energy[:-length], 1))

    def alike(start):
        """How much this part is like the video at each moment."""
        part = song[start : start + length]
        both = numpy.fft.irfft(spectrum * numpy.fft.rfft(part, size).conj(), size)
        return numpy.abs(both[: len(loud)]) / loud / (numpy.linalg.norm(part) + 1)

    scores = [alike(start).astype("float32") for start in starts]
    offsets = set()
    for start, score in zip(starts, scores):
        at = int(numpy.argmax(score))
        if score[at] >= ALIKE and all(
            abs(at - start - o) > SAME * RATE for o in offsets
        ):
            offsets.add(at - start)
    # What each part scores at each of the offsets.
    near = int(SAME * RATE)
    table = []
    for start, score in zip(starts, scores):
        row = {}
        for offset in offsets:
            at = start + offset
            value = float(score[max(0, at - near) : max(0, at + near)].max(initial=0))
            if value >= ALIKE:
                row[offset / RATE] = value
        table.append(row)
    parts = _in_order(table)
    if sum(part is not None for part in parts) < max(2, len(parts) * FOUND):
        return None
    return _fill(parts)


def _in_order(table):
    """The offset of each part, so that the video plays them in order: a chorus is
    also like the other ones."""
    # The best way to get to each part with each offset: (score, the previous one).
    ways = []
    for i, row in enumerate(table):
        ways.append({})
        for offset, value in row.items():
            best = value - CHANGE, None
            for k in range(i):
                for before, (score, _) in ways[k].items():
                    if (i - k) * PART + offset - before < PART * 0.7:
                        continue
                    score += value - (CHANGE if before != offset else 0)
                    if score > best[0]:
                        best = score, (k, before)
            ways[i][offset] = best
    parts = [None] * len(table)
    ends = [
        (way[0], i, offset) for i, row in enumerate(ways) for offset, way in row.items()
    ]
    last = max(ends)[1:] if ends else None
    while last:
        i, offset = last
        parts[i] = offset
        last = ways[i][offset][1]
    return parts


def _fill(parts):
    """Parts that sound different (someone talks over them) between two that agree."""
    known = [i for i, part in enumerate(parts) if part is not None]
    result = list(parts)
    for i in range(len(parts)):
        if parts[i] is None:
            before = next((parts[k] for k in reversed(known) if k < i), None)
            after = next((parts[k] for k in known if k > i), None)
            if before is None or after is None or abs(before - after) <= SAME:
                result[i] = after if before is None else before
    return result


def _cache_path(video_id):
    folder = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return folder / "catt" / "alignments" / (video_id + ".json")


def _remember(path, alignment):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        known = alignment and [alignment.duration, alignment.parts]
        path.write_text(json.dumps(known))
        for old in sorted(path.parent.iterdir(), key=os.path.getmtime)[:-MAX_CACHED]:
            old.unlink(missing_ok=True)
    except OSError:
        pass


def find(info, track, artist):
    """The Alignment of a YouTube video with the recording of its song, or None."""
    video_id = info.get("id") or ""
    if numpy is None or not re.fullmatch(r"[\w-]{11}", video_id):
        return None
    path = _cache_path(video_id)
    try:
        known = json.loads(path.read_text())
        return known and Alignment(*known)
    except (OSError, ValueError, TypeError):
        pass
    url = "https://music.youtube.com/search?q={}#songs"
    track = re.sub(r"\s(?:ft|feat)\b.*", "", track, flags=re.I)
    try:
        with ThreadPoolExecutor(1) as pool:
            video = pool.submit(_sound, info)
            songs = _extract(url.format(quote(artist + " " + track)), flat=True)
            songs = [e["id"] for e in songs.get("entries") or () if e.get("id")]
            for song_id in songs[:CANDIDATES]:
                if song_id == video_id:
                    continue
                song = _extract(WATCH + song_id)
                parts = compare(video.result(), _sound(song))
                if parts:
                    alignment = Alignment(song["duration"], parts)
                    _remember(path, alignment)
                    return alignment
    except (
        yt_dlp.utils.YoutubeDLError, requests.RequestException,
        subprocess.SubprocessError, OSError, ValueError,
    ):  # fmt: skip
        # Maybe the next time.
        return None
    _remember(path, None)
    return None
