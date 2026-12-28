"""Lyrics of the songs being cast (with -H --lyrics).

They come from LRCLIB (https://lrclib.net), a free and open lyrics database. They
are shown in one of two ways:

- As a subtitle track under the video, which can be turned on and off.
- Full screen, karaoke style (LyricsStream): the cover on one side and the lyrics
  scrolling on the other. For songs whose "video" is just a picture, or on demand.
"""

import colorsys
import json
import math
import os
import re
import subprocess
import time
import unicodedata
from pathlib import Path

import requests

from .error import FormatError
from .hq_stream import _die_with_parent
from .hq_stream import HQStream
from .hq_stream import SEGMENT_SECONDS

API_URL = "https://lrclib.net/api/search"
TIMEOUT = 8
ATTEMPTS = 3
MAX_WAIT = 5
# To fit the lyrics in a video of another length: seconds that a sung word takes, how
# much the lines may differ, and how many must agree.
WORD_TIME = 0.35
OFFSET_SPREAD = 1.5
MIN_LINES = 6
MIN_AGREEMENT = 0.4
MAX_RIVAL = 0.7
# What is heard isn't exact enough to correct less than this.
MIN_OFFSET = 2.5
MAX_CACHED = 500
# Lyrics are timed for one recording: another one is out of sync, or worse.
MAX_DURATION_DIFF = 3
# Longer than this it is a full album, a concert or a mix.
MAX_SONG = 15 * 60

# How much the storyboard of a video (the previews shown when seeking) changes at
# most, in brightness (0-255), for it to be a still picture. Measured: up to 7 in
# pictures (JPEG noise) and from 34 in videos.
STILL_THRESHOLD = 14
STORYBOARD_CELLS = 8


# --- finding them ---


def _norm(text):
    text = unicodedata.normalize("NFKD", text or "").casefold()
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.findall(r"\w+", text.replace("'", "").replace("’", "")))


def _contains(text, words):
    return bool(words) and " {} ".format(words) in " {} ".format(text)


def _strip_brackets(title):
    """'Song (feat. X) [Official Video]' -> 'Song'."""
    return re.sub(r"\s*[(\[【].*?[)\]】]", "", title or "").strip() or title or ""


def _artists(text):
    """The artists named in 'A, B & C feat. D'."""
    parts = re.split(
        r"\s*(?:,|&|;|/|\bx\b|\band\b|\bfeat\.?|\bft\.?)\s*", text or "", flags=re.I
    )
    return [a for a in (_norm(p) for p in parts) if a]


def _channel_artist(channel):
    return re.sub(r"(\s+-\s+Topic|\s*VEVO|\s+Official)$", "", channel or "", flags=re.I)


def queries(info):
    """(track, artist) pairs to look for, the most reliable first."""
    found = []

    def add(track, artist):
        track = _strip_brackets(track).strip(" \"'“”")
        artist = re.split(r",|&| x | feat| ft", artist or "", flags=re.I)[0].strip()
        if track and artist and (track, artist) not in found:
            found.append((track, artist))

    artist = info.get("artist") or ", ".join(info.get("artists") or [])
    if info.get("track") and artist:
        add(info["track"], artist)
    title = info.get("title") or ""
    parts = re.split(r"\s+[-–—|]\s+", _strip_brackets(title), maxsplit=1)
    if len(parts) == 2:
        add(parts[1], parts[0])
    channel = _channel_artist(info.get("channel") or info.get("uploader"))
    add(parts[0], channel)
    if len(parts) == 2:
        # "Song - Artist"
        add(parts[0], parts[1])
    return found


def _words(info):
    title = _strip_brackets(info.get("title"))
    if not re.search(r"\s[-–—|]\s", title):
        # It doesn't say whose it is.
        title += " " + _channel_artist(info.get("channel") or info.get("uploader"))
    title = re.split(r"\s[|/]{1,2}\s", title)[0]
    # Each word must be in the result.
    title = re.sub(
        r"\b(?:feat|ft|official|video|audio|lyrics?|x)\b\.?", " ", title, flags=re.I
    )
    return _norm(title).split()


def _matches(result, info):
    """Whether a search result is really the song in the video."""
    text = " ".join(
        _norm(info.get(k))
        for k in ("title", "track", "artist", "channel", "uploader")
        if info.get(k)
    )
    compact = text.replace(" ", "")
    return _contains(text, _norm(_strip_brackets(result.get("trackName")))) and any(
        _contains(text, a) or (len(a) > 3 and a.replace(" ", "") in compact)
        for a in _artists(result.get("artistName"))
    )


class Lyrics:
    """Lines of (start, end, text, words); without times if not `synced`. Words
    are (seconds from the start of the line, text), if their times are known."""

    def __init__(self, lines, synced, title="", artist=""):
        self.lines = lines
        self.synced = synced
        self.title = title
        self.artist = artist

    @property
    def kind(self):
        return "synced" if self.synced else "plain"


_TIME = r"(\d+):(\d+(?:[.:]\d+)?)"


def _seconds(match):
    return int(match[0]) * 60 + float(match[1].replace(":", "."))


def parse_lrc(text, duration):
    """Lines of a LRC file. Pauses are lines without text."""
    lines = []
    for raw in text.splitlines():
        tags = re.match(r"\s*((?:\[{}\]\s*)+)(.*)".format(_TIME), raw)
        if not tags:
            continue
        content = tags[4]
        words, plain = [], content
        marks = list(re.finditer(r"<{}>([^<]*)".format(_TIME), content))
        if marks:
            words = [(_seconds(m.groups()), m[3]) for m in marks if m[3].strip()]
            plain = "".join(w for _, w in words)
        for tag in re.findall(r"\[{}\]".format(_TIME), tags[1]):
            start = _seconds(tag)
            if start < duration:
                lines.append((start, " ".join(plain.split()), words))
    lines.sort(key=lambda line: line[0])
    ends = [line[0] for line in lines[1:]] + [duration]
    return [
        (start, end, text, [(max(0, t - start), w) for t, w in words])
        for (start, text, words), end in zip(lines, ends)
        if end > start
    ]


def _parse_captions(events):
    return [
        (
            (event.get("tStartMs", 0) + part.get("tOffsetMs", 0)) / 1000
            + k * WORD_TIME,
            word,
        )
        for event in events
        for part in event.get("segs") or ()
        for k, word in enumerate(_norm(part.get("utf8")).split())
    ]


def _cache_path(info):
    folder = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return folder / "catt" / "captions" / "{}.json".format(info["id"])


def caption_words(info):
    """What is sung in a video and when, as lists of (time, word): according to
    YouTube's speech recognition, and to its subtitles."""
    if not re.fullmatch(r"[\w-]{11}", info.get("id") or ""):
        return []
    path = _cache_path(info)
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        pass
    automatic = info.get("automatic_captions") or {}
    # The other automatic ones are translations.
    urls = [automatic[n] for n in automatic if n.endswith("-orig")][:1]
    subtitles = info.get("subtitles") or {}
    urls += [subtitles[n] for n in subtitles if n != "live_chat"][:2]
    heard = []
    for formats in urls:
        url = next((f["url"] for f in formats if f.get("ext") == "json3"), None)
        if not url:
            continue
        try:
            resp = requests.get(url, timeout=TIMEOUT)
            resp.raise_for_status()
            heard.append(_parse_captions(resp.json().get("events") or []))
        except (requests.RequestException, ValueError):
            # YouTube gives few of them in a short time: maybe the next time.
            return [words for words in heard if words]
    heard = [words for words in heard if words]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(heard))
        for old in sorted(path.parent.iterdir(), key=os.path.getmtime)[:-MAX_CACHED]:
            old.unlink(missing_ok=True)
    except OSError:
        pass
    return heard


def _agreement(votes):
    """The offset with more lines for it: its votes, and how many lines they are."""
    best, count, first = [], 0, 0
    for last in range(len(votes)):
        while votes[last][0] - votes[first][0] > OFFSET_SPREAD:
            first += 1
        lines = len({number for _, number, _ in votes[first : last + 1]})
        if lines > count:
            best, count = votes[first : last + 1], lines
    return best, count


def find_offset(lines, heard):
    """How much later a video sings the lines than the recording they are timed for,
    from the words heard in it. None if it isn't clear: they may be different."""
    pairs = {}
    for (at, word), (_, following) in zip(heard, heard[1:]):
        pairs.setdefault((word, following), []).append(at)
    votes, usable = [], 0
    for number, (start, _, text, _) in enumerate(lines):
        words = _norm(text).split()
        usable += len(words) > 1
        for k, pair in enumerate(zip(words, words[1:])):
            for at in pairs.get(pair, ()):
                votes.append((at - start - k * WORD_TIME, number, k))
    votes.sort()
    chosen, agree = _agreement(votes)
    # Choruses also agree with each other, but less.
    rivals = [v for v in votes if chosen and not (
        chosen[0][0] - OFFSET_SPREAD < v[0] < chosen[-1][0] + OFFSET_SPREAD
    )]  # fmt: skip
    if agree < MIN_LINES or _agreement(rivals)[1] > agree * MAX_RIVAL:
        return None
    # Of the lyrics, or of what was heard: singing is often not understood.
    explained = len({(number, k) for _, number, k in chosen}) / len(heard)
    if agree < usable * MIN_AGREEMENT and explained < MIN_AGREEMENT:
        return None
    # The first words of the lines are the ones whose time is known.
    exact = [offset for offset, _, k in chosen if k == 0]
    exact = exact if len(exact) >= MIN_LINES else [offset for offset, _, _ in chosen]
    return exact[len(exact) // 2]


def _fit(result, heard, duration):
    """Lines moved to when they are sung in this video: (lines, offset), or None."""
    lines = parse_lrc(result["syncedLyrics"], result["duration"])
    for words in heard:
        offset = find_offset(lines, words)
        if offset is not None:
            moved = [
                (max(0, start + offset), min(duration, end + offset), text, words)
                for start, end, text, words in lines
            ]
            return [line for line in moved if line[1] > line[0]], offset
    return None


def _search(params):
    for attempt in range(ATTEMPTS):
        resp = requests.get(
            API_URL, params=params, headers={"User-Agent": "catt"}, timeout=TIMEOUT
        )
        if resp.status_code not in (429, 502, 503, 504) or attempt == ATTEMPTS - 1:
            break
        # Too many requests, or busy.
        wait = resp.headers.get("Retry-After") or ""
        time.sleep(min(int(wait) if wait.isdigit() else 2, MAX_WAIT))
    resp.raise_for_status()
    return resp.json()


def find(info, duration, cuts=()):
    """The lyrics of a video's song, or None.

    `cuts` are the parts of the video without music, as (start, end): a music
    video with an intro is longer than the recording the lyrics are timed for, so
    they are moved around those parts, or by what is heard in it. Fails if the
    database can't be asked.
    """
    if not duration or duration > MAX_SONG:
        return None
    cuts = sorted(cuts)
    music = duration - sum(end - start for start, end in cuts)
    plain = heard = None
    searches = [{"track_name": t, "artist_name": a} for t, a in queries(info)[:3]]
    # At last, by any of the words: for titles written in another way.
    searches.append({"q": " ".join(_words(info))})
    for params in searches:
        results = [
            r for r in _search(params) if r.get("duration") and _matches(r, info)
        ]
        timed = [r for r in results if r.get("syncedLyrics")]
        if timed and heard is None:
            # A picture with the recording has nothing to correct.
            cover = "Auto-generated by YouTube" in (info.get("description") or "")
            heard = [] if cover else caption_words(info)
        for length, moved in ((duration, ()), (music, cuts)):
            near = sorted(
                (r for r in timed if abs(r["duration"] - length) <= MAX_DURATION_DIFF),
                key=lambda r: abs(r["duration"] - length),
            )
            for result in near:
                lines = parse_lrc(result["syncedLyrics"], length)
                if any(line[2] for line in lines):
                    # The length may be the video's, and the times the album's.
                    fitted = None if moved else _fit(result, heard, duration)
                    if fitted and abs(fitted[1]) > MIN_OFFSET:
                        lines = fitted[0]
                    return Lyrics(
                        _move(lines, moved), True,
                        result["trackName"], result["artistName"],
                    )  # fmt: skip
        # Other cuts of the song, the nearest in length first.
        lengths = {round(r["duration"]): r for r in timed}
        for length in sorted(lengths, key=lambda length: abs(length - duration))[:3]:
            result = lengths[length]
            fitted = _fit(result, heard, duration)
            if fitted:
                return Lyrics(
                    fitted[0], True, result["trackName"], result["artistName"]
                )
        plain = plain or next((r for r in results if r.get("plainLyrics")), None)
    if plain:
        return Lyrics(
            [(None, None, t.strip(), []) for t in plain["plainLyrics"].splitlines()],
            False, plain["trackName"], plain["artistName"],
        )  # fmt: skip
    return None


def _move(lines, cuts):
    def at(time):
        for start, end in cuts:
            if time >= start:
                time += end - start
        return time

    return [(at(start), at(end), text, words) for start, end, text, words in lines]


def is_song(info):
    # Not every song is in the music category.
    return (
        bool(info.get("track"))
        or "Music" in (info.get("categories") or [])
        or bool(
            re.search(
                r"[(\[|].*\b(audio|lyrics?|visuali[sz]er|music video)\b",
                info.get("title") or "",
                re.I,
            )
        )
    )


def has_video(info):
    """Whether a song has a video, or just its cover (or something as still)."""
    if re.search(r"[(\[|][^)\]|]*\baudio\b", info.get("title") or "", re.I):
        # "(Official Audio)": at most, a moving background.
        return False
    try:
        still = _is_still(info)
    except (requests.RequestException, subprocess.SubprocessError, OSError, KeyError):
        still = None
    if still is None:
        return "Auto-generated by YouTube" not in (info.get("description") or "")
    return not still


def _is_still(info):
    """Whether the video's storyboard never changes; None if it can't be known."""
    boards = [
        f
        for f in info.get("formats") or []
        if str(f.get("format_id")).startswith("sb") and f.get("fragments")
    ]
    if not boards:
        return None
    # The smallest one: a single picture for the whole video.
    board = min(boards, key=lambda f: f["width"])
    rows, columns, cells = board["rows"], board["columns"], STORYBOARD_CELLS
    count = min(rows * columns, int(info["duration"] * (board.get("fps") or 0)))
    if count < 10:
        return None
    resp = requests.get(board["fragments"][0]["url"], timeout=TIMEOUT)
    resp.raise_for_status()
    width = columns * cells
    gray = subprocess.run(
        [
            "ffmpeg", "-loglevel", "error", "-i", "-", "-f", "rawvideo", "-vf",
            "scale={}:{}:flags=area,format=gray".format(width, rows * cells), "-",
        ],
        input=resp.content, capture_output=True, timeout=TIMEOUT, check=True,
    ).stdout  # fmt: skip
    # Without the edges, which mix with the previews around.
    inner = range(1, cells - 1)
    previews = [
        [
            gray[(n // columns * cells + y) * width + n % columns * cells + x]
            for y in inner
            for x in inner
        ]
        for n in range(count)
    ]
    middle = previews[count // 2]
    changes = sorted(
        max(abs(a - b) for a, b in zip(preview, middle)) for preview in previews[2:-3]
    )
    return changes[int(len(changes) * 0.9)] <= STILL_THRESHOLD


# --- as subtitles ---


def _vtt_time(seconds):
    ms = round(seconds * 1000)
    return "{:02}:{:02}:{:02}.{:03}".format(
        ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000
    )


def to_vtt(lyrics):
    cues = ["WEBVTT"]
    for start, end, text, _ in lyrics.lines:
        if text:
            text = text.replace("&", "&amp;").replace("<", "&lt;")
            end = min(end, start + 10)
            cues.append("{} --> {}\n{}".format(_vtt_time(start), _vtt_time(end), text))
    return "\n\n".join(cues) + "\n"


# --- full screen ---

WIDTH, HEIGHT, FPS = 1920, 1080, 20
RENDERERS = 4
# It is encoded with this height: on a TV the text looks the same, in half the time.
ENCODED_HEIGHT = 720
FONT = "Noto Sans"
SIZE, ROW, GAP = 78, 82, 34
LEFT, COVER, COVER_TOP = 130, 600, 170
TEXT_LEFT, TEXT_WIDTH = 850, 950
CENTRE = 500
SCROLL_MS = 350
PAUSE = "♪"
# Shorter pauses are not shown.
MIN_PAUSE = 4
# Widths of the characters from " " to "~" in Noto Sans Bold, in thousandths of
# the font size as libass counts it.
_WIDTHS = (
    171, 186, 315, 425, 377, 594, 494, 175, 223, 223, 357, 377, 188, 211, 185, 273,
    377, 377, 377, 377, 377, 377, 377, 377, 377, 377, 185, 188, 377, 377, 377, 314,
    591, 456, 438, 423, 482, 369, 361, 477, 504, 256, 218, 437, 368, 621, 535, 521,
    409, 521, 432, 363, 380, 498, 428, 637, 441, 412, 381, 218, 273, 218, 377, 271,
    240, 394, 416, 340, 416, 393, 255, 416, 428, 197, 196, 408, 196, 642, 428, 411,
    416, 416, 294, 330, 286, 428, 376, 564, 381, 376, 325, 259, 363, 259, 377,
)  # fmt: skip


def _text_width(text, size):
    total = 0
    for c in unicodedata.normalize("NFKD", text):
        if unicodedata.combining(c):
            continue
        if " " <= c <= "~":
            total += _WIDTHS[ord(c) - 32]
        else:
            total += 660 if unicodedata.east_asian_width(c) in "WF" else 430
    return total * size / 1000


def _fill(text, size, width):
    rows, row = [], ""
    for word in re.findall(r"\s*\S+", text):
        if row and _text_width(row + word, size) > width:
            rows.append(row)
            row = ""
        row += word if row else word.lstrip()
        # Texts without spaces (Japanese...) can be split at any point.
        while _text_width(row, size) > width and len(row) > 1:
            cut = len(row) - 1
            while cut > 1 and _text_width(row[:cut], size) > width:
                cut -= 1
            rows.append(row[:cut])
            row = row[cut:]
    return rows + [row] if row or not rows else rows


def _wrap(text, size, width):
    """Split a text in as few rows as possible, of similar widths."""
    rows = _fill(text, size, width)
    while len(rows) > 1:
        width *= 0.95
        narrower = _fill(text, size, width)
        if len(narrower) > len(rows):
            break
        rows = narrower
    return rows


def _escape(text):
    return text.replace("\\", "/").replace("{", "(").replace("}", ")")


def _ass_time(seconds):
    cs = max(0, round(seconds * 100))
    return "{}:{:02}:{:02}.{:02}".format(
        cs // 360000, cs // 6000 % 60, cs // 100 % 60, cs % 100
    )


def _event(start, end, tags, text, style="Lyrics"):
    return "Dialogue: 0,{},{},{},,0,0,0,,{{{}}}{}".format(
        _ass_time(start), _ass_time(end), style, tags, text
    )


def _sung(rows, seconds, words):
    """The rows of a line, coloured as they are sung.

    Lyrics seldom have the time of each word: it is estimated from their lengths,
    within the time of the line (which is exact).
    """
    total = sum(len(row) for row in rows)
    singing = min(seconds * 0.95, 0.6 + total * 0.13)
    times = []
    if words:
        position = 0
        for (at, word), (until, _) in zip(words, words[1:] + [(singing, "")]):
            length = len(word)
            times += [
                at + max(0, until - at) * i / max(1, length) for i in range(length)
            ]
            position += length
    pieces, position, elapsed = [], 0, 0
    for row in rows:
        parts = []
        for word in re.findall(r"\s*\S+\s*", row) or [row]:
            position += len(word)
            if words:
                until = times[position] if position < len(times) else singing
            else:
                until = singing * position / max(1, total)
            cs = max(0, round((until - elapsed) * 100))
            elapsed += cs / 100
            parts.append("{{\\kf{}}}{}".format(cs, _escape(word)))
        pieces.append("".join(parts))
    return "\\N".join(pieces)


def _alpha(distance):
    """Transparency (hex) of a line, by its distance to the current one."""
    levels = (0x00, 0x60, 0x88, 0xA8, 0xC0)
    return "&H{:02X}&".format(levels[min(abs(distance), len(levels) - 1)])


def _screen_lines(lyrics):
    """The lines to show: with the long pauses marked, and without the others."""
    lines = []
    first = lyrics.lines[0][0]
    if first >= MIN_PAUSE:
        lines.append((0, first, PAUSE, []))
    for start, end, text, words in lyrics.lines:
        if text:
            lines.append((start, end, text, words))
        elif end - start >= MIN_PAUSE:
            lines.append((start, end, PAUSE, []))
    return lines


def _synced_events(lyrics, duration, accent):
    lines = _screen_lines(lyrics)
    rows = [_wrap(text, SIZE, TEXT_WIDTH) for _, _, text, _ in lines]
    centres, y = [], 0
    for row in rows:
        height = len(row) * ROW
        centres.append(y + height / 2)
        y += height + GAP
    events = []
    for now, (start, end, _, words) in enumerate(lines):
        previous = max(0, now - 1)
        # Until the next one: the end of the line may come before.
        until = lines[now + 1][0] if now + 1 < len(lines) else duration
        begin = 0 if now == 0 else start
        if until <= begin:
            continue
        for i, row in enumerate(rows):
            y = CENTRE + centres[i] - centres[now]
            before = CENTRE + centres[i] - centres[previous]
            if not any(-ROW * 2 < p < HEIGHT + ROW * 2 for p in (y, before)):
                continue
            tags = "\\move({0},{1:.0f},{0},{2:.0f},0,{3})\\alpha{4}\\t(0,{3},\\alpha{5})".format(
                TEXT_LEFT, before, y, SCROLL_MS, _alpha(i - previous), _alpha(i - now)
            )
            if i == now:
                tags += "\\1c{}".format(accent)
                wait = max(0, start - begin)
                text = "{{\\k{}}}".format(round(wait * 100)) if wait else ""
                text += _sung(row, end - start, words)
            else:
                text = "\\N".join(_escape(r) for r in row)
            events.append(_event(begin, until, tags, text))
    return events


def _plain_events(lyrics, duration):
    """Without times: the whole text goes up slowly along the song."""
    y, placed = 0, []
    for _, _, text, _ in lyrics.lines:
        if not text:
            y += GAP * 1.5
            continue
        rows = _wrap(text, SIZE, TEXT_WIDTH)
        placed.append((y + len(rows) * ROW / 2, "\\N".join(map(_escape, rows))))
        y += len(rows) * ROW + GAP
    events = []
    for centre, text in placed:
        top = CENTRE + centre - ROW / 2
        # One event per line, only while it is on screen (for speed).
        speed = max(1, y - ROW) / duration
        begin = max(0, (top - HEIGHT - ROW * 2) / speed)
        end = min(duration, (top + ROW * 2) / speed)
        if end <= begin:
            continue
        tags = "\\move({0},{1:.1f},{0},{2:.1f})\\alpha&H28&".format(
            TEXT_LEFT, top - speed * begin, top - speed * end
        )
        events.append(_event(begin, end, tags, text))
    return events


def to_ass(lyrics, title, artist, duration, accent="&H4AD5FF&", cover_height=COVER):
    """The whole screen's text, as an ASS subtitles file."""
    top = COVER_TOP + (COVER + cover_height) / 2 + 40
    heading = "\\N".join(_escape(r) for r in _wrap(title, 62, COVER + 40)[:3])
    artist = "\\N".join(_escape(r) for r in _wrap(artist, 48, COVER + 40)[:1])
    events = [
        _event(
            0, duration, "\\pos({},{:.0f})".format(LEFT, top),
            heading + "\\N{\\fs48\\b0\\alpha&H50&}" + artist, "Heading",
        )
    ]  # fmt: skip
    if lyrics.synced:
        events += _synced_events(lyrics, duration, accent)
    else:
        events += _plain_events(lyrics, duration)
    style = (
        "Style: {},{},{},&H00FFFFFF,&H00FFFFFF,&H00000000,&H90000000,"
        "-1,0,0,0,100,100,0,0,1,0,2,{},0,0,0,1"
    )
    return "\n".join(
        [
            "[Script Info]",
            "ScriptType: v4.00+",
            "PlayResX: {}".format(WIDTH),
            "PlayResY: {}".format(HEIGHT),
            "WrapStyle: 2",
            "ScaledBorderAndShadow: yes",
            "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
            "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
            "MarginL, MarginR, MarginV, Encoding",
            style.format("Lyrics", FONT, SIZE, 4),
            style.format("Heading", FONT, 62, 7),
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
            "Effect, Text",
            *events,
            "",
        ]
    )


def _accent(pixels):
    """A bright version of the most vivid colour (of RGB bytes), in ASS format."""
    best = max(
        (
            colorsys.rgb_to_hsv(*(c / 255 for c in pixels[i : i + 3]))
            for i in range(0, len(pixels) - 2, 3)
        ),
        key=lambda hsv: hsv[1] * hsv[2],
        default=(0, 0, 0),
    )
    if best[1] * best[2] < 0.15:
        return "&H4AD5FF&"
    r, g, b = colorsys.hsv_to_rgb(best[0], min(0.65, max(0.45, best[1])), 1)
    return "&H{:02X}{:02X}{:02X}&".format(
        round(b * 255), round(g * 255), round(r * 255)
    )


def _low_priority_child():
    # It is often done for the next song, while the computer is used.
    os.nice(15)
    _die_with_parent()


class LyricsStream(HQStream):
    """A song with its cover and lyrics as the video, served as HLS."""

    def __init__(self, lyrics, info, audio_format, local_ip, port, square=False):
        super().__init__(None, audio_format, local_ip, port, duration=info["duration"])
        self.lyrics = lyrics
        self.info = info
        self.square = square
        self._renderers = []
        self._cancelled = False

    def cancel(self):
        """Stop drawing, from another thread: `start` fails then."""
        self._cancelled = True
        for renderer in list(self._renderers):
            renderer.kill()

    @property
    def description(self):
        audio = self.audio_format
        return "lyrics + {} kbps AAC".format(
            int(audio.get("abr") or audio.get("tbr") or 0)
        )

    @staticmethod
    def _run(args):
        try:
            return subprocess.run(
                ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", *args],
                capture_output=True, timeout=30, check=True,
            ).stdout  # fmt: skip
        except subprocess.SubprocessError as e:
            detail = (getattr(e, "stderr", None) or b"").decode(errors="replace")
            raise FormatError("could not draw the cover: " + (detail.strip() or str(e)))

    def _draw(self):
        """The background with the cover, and the text."""
        picture = os.path.join(self._dir, "cover")
        background = os.path.join(self._dir, "background.png")
        resp = requests.get(self.info["thumbnail"], timeout=TIMEOUT)
        resp.raise_for_status()
        with open(picture, "wb") as f:
            f.write(resp.content)
        # Covers come in the middle of a 16:9 picture.
        crop = "crop='min(iw,ih)':'min(iw,ih)'," if self.square else ""
        height = COVER if self.square else round(COVER * 9 / 16 / 2) * 2
        self._run(
            [
                "-i", picture, "-filter_complex",
                "[0]{crop}split[a][b];"
                "[a]scale=480:270:force_original_aspect_ratio=increase,crop=480:270,"
                "gblur=sigma=28,scale={w}:{h}:flags=bicubic,"
                "lutrgb=r=val*0.38:g=val*0.38:b=val*0.38[back];"
                "[b]scale={c}:{ch}:force_original_aspect_ratio=increase:flags=lanczos,"
                "crop={c}:{ch}[cover];[back][cover]overlay={x}:{y}".format(
                    crop=crop, w=WIDTH, h=HEIGHT, c=COVER, ch=height,
                    x=LEFT, y=COVER_TOP + (COVER - height) // 2,
                ),
                "-frames:v", "1", background,
            ]
        )  # fmt: skip
        pixels = self._run(
            [
                "-i", picture, "-vf", crop + "scale=12:12:flags=area",
                "-frames:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
            ]
        )  # fmt: skip
        text = os.path.join(self._dir, "lyrics.ass")
        with open(text, "w", encoding="utf-8") as f:
            f.write(
                to_ass(
                    self.lyrics, self.lyrics.title, self.lyrics.artist, self.duration,
                    _accent(pixels), height,
                )
            )  # fmt: skip
        return background, text

    def _render(self, background, text):
        """Encode the video in several parts at once: drawing text uses one core.
        Returns a list of the parts for ffmpeg."""
        frames = math.ceil(self.duration * FPS)
        gop = FPS * SEGMENT_SECONDS
        size = math.ceil(frames / RENDERERS / gop) * gop
        names, renderers = [], self._renderers
        for start in range(0, frames, size):
            names.append("part{}.mp4".format(start))
            cmd = [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-i", background, "-filter_complex",
                # The picture is decoded only once.
                "scale=-2:{height},format=yuv420p,"
                "loop=loop=-1:size=1,setpts=(N+{start})/{fps}/TB,"
                "ass='{text}',setpts=N/{fps}/TB,fps={fps}".format(
                    start=start, fps=FPS, text=text, height=ENCODED_HEIGHT
                ),
                "-frames:v", str(min(size, frames - start)),
                "-c:v", "libx264", "-preset", "superfast", "-tune", "animation",
                "-crf", "20", "-maxrate", "5M", "-bufsize", "10M", "-bf", "0",
                "-profile:v", "high", "-level:v", "4.1", "-threads", "2",
                "-g", str(gop), "-sc_threshold", "0",
                os.path.join(self._dir, names[-1]),
            ]  # fmt: skip
            renderers.append(
                subprocess.Popen(
                    cmd, stderr=subprocess.PIPE, preexec_fn=_low_priority_child
                )
            )
        if self._cancelled:
            # Perhaps before all of them were there to be killed.
            self.cancel()
        error = None
        for renderer in renderers:
            _, stderr = renderer.communicate()
            if renderer.returncode != 0:
                error = stderr.decode(errors="replace").strip()[-500:]
                error = error or "exit code {}".format(renderer.returncode)
        if error:
            raise FormatError("could not draw the lyrics: " + error)
        parts = os.path.join(self._dir, "parts.txt")
        with open(parts, "w") as f:
            f.writelines("file '{}'\n".format(name) for name in names)
        return parts

    def _wait_until_available(self):
        # There is something to do meanwhile: see _ffmpeg_args.
        pass

    def _ffmpeg_args(self):
        try:
            parts = self._render(*self._draw())
        except (requests.RequestException, OSError) as e:
            raise FormatError("could not get the cover: {}".format(e))
        super()._wait_until_available()
        return [
            "-f", "concat", "-i", parts, *self._proxy_inputs("audio"),
            "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
            "-bsf:v", "h264_mp4toannexb,dump_extra=freq=keyframe",
        ]  # fmt: skip
