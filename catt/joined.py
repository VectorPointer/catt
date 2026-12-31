"""Casts the videos of a queue as a single stream, so there is no gap between them.

Loading a video takes a Chromecast about 5 seconds. Here the device only loads a
playlist that keeps growing: before a video ends, the next one is added to it,
optionally mixed with the end of the current one (see Transition).

JoinedCast stands between the QueuePlayer and the device, and makes each video look
like it was loaded on its own: its URL, its position and its end.

It is told of what comes next only half a minute before (see AHEAD), so until then it
can still change: a video can be replaced by another version of itself, e.g. with the
lyrics, without stopping.

Subtitles are part of the stream too, for the same reason: the device only accepts
separate subtitle files when it loads something.

The playlist has no known duration, so the device treats it as a live stream, and
other apps (Google Home...) can't show how much is left.
"""

import array
import copy
import functools
import itertools
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import requests

from pychromecast.error import PyChromecastError

from . import captions
from .error import CattUserError
from .error import FormatError
from .hq_stream import HLS_CONTENT_TYPE
from .hq_stream import HLS_MEDIA_INFO
from .hq_stream import _die_with_parent
from .hq_stream import _HLSFileHandler

# A seek is only trusted to have worked if it lands this close, this soon.
SEEK_TOLERANCE = 8
SEEK_TIMEOUT = 5
# What a seek that has to load the video again may take.
RELOAD_TIMEOUT = 20
# How much of the stream the device is given in advance. It downloads some 10 seconds
# ahead, and looks for news every few seconds.
AHEAD = 24
# The same, while something is about to change: what it has can't be changed.
AHEAD_OF_CHANGE = 18
# Of longer videos (in seconds) it is given all, to seek without loading: they are
# not likely to change.
LONG_VIDEO = 20 * 60
# To mix the next one before the end: how much of the stream the device already has,
# measured (it can be told that the rest is different), and what it takes, at least, to
# prepare the mix and for the device to know of it.
DOWNLOADED = 10
HURRY = 14
POLL = 5
# It can't jump to the very end of what it has been given.
SEEK_EDGE = 10
PUMP_INTERVAL = 0.5
# Subtitle tracks of the stream: the lyrics, and as many languages as this.
LYRICS_SLOT = 0
SUBTITLE_SLOTS = 8
SLOT_NAME = "catt{}"
# The device shows them a bit late.
SUBTITLE_LEAD = 0.2
BUSY = ("PLAYING", "PAUSED", "BUFFERING")

AAC_FRAME = 1024
# Encoded before the part that is kept, for the encoder to be up to speed.
PREROLL_FRAMES = 2
MIX_FPS = 30
MIX_SIZE = (1280, 720)
MIX_TIMEOUT = 40
# Quieter than this, compared to the loudest part, is the silence around a song.
SILENCE = 0.02
MAX_CROSSFADE = 12
# How much of the silence at the ends of a song may be left out.
MAX_SILENCE = 12
# Where a sponsor is left out: how long both sides are mixed, and how long before it the
# device can be left without knowing what follows (or else it is skipped once it plays).
CUT_FADE = 0.4
CUT_AFTER = 12


def read_playlist(folder, name="index.m3u8"):
    """The segments of an HLS stream: [(start, duration, path)]."""
    segments, start, duration = [], 0.0, None
    with open(os.path.join(folder, name)) as f:
        for line in f:
            line = line.strip()
            if line.startswith("#EXTINF:"):
                duration = float(line[8:].split(",")[0])
            elif line and not line.startswith("#"):
                segments.append((start, duration, os.path.join(folder, line)))
                start += duration
    return segments


def _run(cmd, timeout=MIX_TIMEOUT):
    try:
        return subprocess.run(
            [str(arg) for arg in cmd], capture_output=True, timeout=timeout, check=True,
            stdin=subprocess.DEVNULL, preexec_fn=_low_priority_child,
        ).stdout  # fmt: skip
    except subprocess.SubprocessError as e:
        detail = (getattr(e, "stderr", None) or b"").decode(errors="replace")
        raise FormatError(detail.strip()[:500] or str(e))


def _low_priority_child():
    _die_with_parent()
    os.nice(10)


def _first_pts(path):
    """When the video and the audio of a segment start, and the audio's rate."""
    result = {}
    for kind in ("v", "a"):
        out = _run(
            [
                "ffprobe", "-v", "error", "-select_streams", kind + ":0",
                "-read_intervals", "%+#1", "-show_entries",
                "packet=pts_time:stream=sample_rate", "-of", "flat", path,
            ]
        ).decode()  # fmt: skip
        for line in out.splitlines():
            name, _, value = line.partition("=")
            if name.endswith("pts_time"):
                result.setdefault(kind, float(value.strip('"')))
            elif name.endswith("sample_rate") and kind == "a":
                result["rate"] = int(value.strip('"'))
    try:
        return result["v"], result["a"], result["rate"]
    except KeyError:
        raise FormatError("a segment lacks video or audio")


def _concat(segments):
    return "concat:" + "|".join(path for _, _, path in segments)


def _decode_audio(segments, rate):
    """Stereo samples of some segments."""
    samples = array.array("h")
    samples.frombytes(
        _run(
            [
                "ffmpeg", "-nostdin", "-loglevel", "error", "-i", _concat(segments),
                "-map", "0:a:0", "-f", "s16le", "-ac", 2, "-ar", rate, "-",
            ]
        )
    )  # fmt: skip
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def _loud_span(samples, rate):
    """First and last sample (per channel) that are not silence."""
    block = rate // 20 * 2
    peaks = []
    for i in range(0, len(samples), block):
        part = samples[i : i + block]
        peaks.append(max(max(part), -min(part)))
    limit = max(peaks, default=0) * SILENCE
    loud = [i for i, peak in enumerate(peaks) if peak > limit]
    if not loud:
        return 0, len(samples) // 2
    return loud[0] * block // 2, min(len(samples), (loud[-1] + 1) * block) // 2


def _at(segments, position):
    """Index of the segment that is playing at a position."""
    index = 0
    for i, (start, _, _) in enumerate(segments):
        if start <= position:
            index = i
    return index


class Track:
    """The part of a video that is worth playing: without the ends that
    SponsorBlock would skip nor, if it is to be mixed, silence."""

    def __init__(self, prepared, mix=0):
        self.prepared = prepared
        self.segments = read_playlist(prepared.hq.folder)
        if not self.segments:
            raise FormatError("the stream is empty")
        self.length = sum(self.segments[-1][:2])
        self.start, self.end = 0.0, self.length
        for seg in prepared.segments:
            if seg.action != "auto":
                continue
            if seg.start < 1:
                self.start = max(self.start, min(seg.end, self.length))
            elif seg.end >= self.length - 3:
                self.end = min(self.end, seg.start)
        if self.end - self.start < 20:
            # Nothing would be left of it.
            self.start, self.end = 0.0, self.length
        self.rate = self.pts = None
        # The segments from this one on are held back until there is a transition.
        self.tail = _at(self.segments, max(0, self.end - 0.05)) + 1
        self.mix = 0
        if mix and self.end - self.start > 4 * mix + 2 * MAX_SILENCE:
            self._trim_silence()
            self.mix = mix
            self.tail = max(1, _at(self.segments, self.end - mix))

    def add_to(self, items, first, last, new=False):
        """Add its segments to a list of items, after a discontinuity if `new`."""
        if self.pts is None:
            self.pts = _first_pts(self.segments[0][2])[0]
        base = self.prepared.hq.url.rpartition("/")[0]
        for start, duration, path in self.segments[first:last]:
            url = "{}/{}".format(base, os.path.basename(path))
            shown = [(self.prepared, start, 0, duration)]
            items.append(_Item(duration, url, new, self.pts + start, shown))
            new = False

    def _trim_silence(self):
        first = _at(self.segments, self.start)
        nearby = self.segments[first : _at(self.segments, self.start + MAX_SILENCE) + 1]
        _, _, self.rate = _first_pts(nearby[0][2])
        loud, _ = _loud_span(_decode_audio(nearby, self.rate), self.rate)
        found = nearby[0][0] + loud / self.rate
        self.start = max(self.start, min(found, self.start + MAX_SILENCE))
        first = _at(self.segments, self.end - MAX_SILENCE)
        nearby = self.segments[first : _at(self.segments, self.end) + 1]
        _, loud = _loud_span(_decode_audio(nearby, self.rate), self.rate)
        found = nearby[0][0] + loud / self.rate
        self.end = min(self.end, max(found, self.end - MAX_SILENCE))


class _Clip:
    """A few seconds encoded to go from a stream to another, as HLS segments.

    It replaces the segments of both that it covers. Those before and after are
    left as they are, so the sound must go on exactly where they cut it: it is
    aligned to their AAC frames.
    """

    SIZE = MIX_SIZE

    def __init__(self, folder, name):
        self._folder = folder
        self._name = name
        # [(duration, file name)], and when the first one starts, for the decoder.
        self.segments = []
        self.pts = None
        # Of the new stream: the first segment that is played as it is, and the
        # position it has when the clip begins.
        self.resume = None
        self.origin = None

    def _encode(self, tail, head, sound, rate, lead, frames, enters, fade, from_b,
                duration):  # fmt: skip
        """`tail`, `head`: segments with the video of each one. `sound`: samples,
        from PREROLL_FRAMES before the start. `lead`: how much later than the video
        the sound starts. `enters`: when the second video starts to be seen, from
        its second `from_b`."""
        pcm = os.path.join(self._folder, self._name + ".pcm")
        if sys.byteorder == "big":
            sound.byteswap()
        with open(pcm, "wb") as f:
            sound.tofile(f)
        scale = (
            "setpts=PTS-STARTPTS,fps={fps},scale={w}:{h}:force_original_aspect_ratio="
            "decrease,pad={w}:{h}:-1:-1,setsar=1,format=yuv420p,settb=1/{fps}"
        ).format(fps=MIX_FPS, w=self.SIZE[0], h=self.SIZE[1])
        graph = (
            "[0:v]{scale},tpad=stop_mode=clone:stop_duration=10,"
            "trim=duration={until:.4f},fps={fps},settb=1/{fps}[a];"
            "[1:v]{scale},trim=start={from_b:.4f},setpts=PTS-STARTPTS,"
            "tpad=stop_mode=clone:stop_duration=2,fps={fps},settb=1/{fps}[b];"
            "[a][b]xfade=transition=fade:duration={fade:.4f}:offset={enters:.4f},"
            "trim=duration={duration:.4f},format=yuv420p[v]"
        ).format(
            scale=scale, fps=MIX_FPS, until=enters + fade + 0.1, from_b=max(0, from_b),
            fade=fade, enters=max(0, enters), duration=duration,
        )  # fmt: skip
        path = os.path.join(self._folder, self._name)
        _run(
            [
                "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                "-i", _concat(tail), "-i", _concat(head),
                "-itsoffset", "{:.6f}".format(lead - PREROLL_FRAMES * AAC_FRAME / rate),
                "-f", "s16le", "-ar", rate, "-ac", 2, "-i", pcm,
                "-filter_complex", graph, "-map", "[v]", "-map", "2:a",
                "-c:v", "libx264", "-preset", "superfast", "-crf", 20,
                "-maxrate", "5M", "-bufsize", "10M", "-bf", 0,
                "-profile:v", "high", "-level:v", "4.1",
                "-g", MIX_FPS * 2, "-sc_threshold", 0,
                "-c:a", "aac", "-b:a", "256k",
                # The encoder's own delay is a frame more.
                "-bsf:a", "noise=drop='lt(n,{0})+gte(n,{1})'".format(
                    PREROLL_FRAMES + 1, PREROLL_FRAMES + 1 + frames
                ),
                "-f", "hls", "-hls_time", 6, "-hls_list_size", 0,
                "-hls_segment_filename", path + "-%02d.ts", path + ".m3u8",
            ]
        )  # fmt: skip
        os.unlink(pcm)
        self.segments = [
            (duration, os.path.basename(name))
            for _, duration, name in read_playlist(self._folder, self._name + ".m3u8")
        ]
        self.pts = _first_pts(os.path.join(self._folder, self.segments[0][1]))[0]


class Transition(_Clip):
    """The end of a track mixed with the start of the next one."""

    def __init__(self, old, new, folder, name):
        super().__init__(folder, name)
        seconds = min(old.mix, new.mix)
        tail = old.segments[old.tail :]
        self.resume = _at(new.segments, new.start + seconds) + 1
        if self.resume >= new.tail:
            raise FormatError("the next one is too short to be mixed")
        first = _at(new.segments, new.start)
        head = new.segments[first : self.resume]

        rate = old.rate
        before = old.segments[old.tail - 1 :]
        before_video, before_audio, _ = _first_pts(before[0][2])
        video_a, audio_a, _ = _first_pts(tail[0][2])
        video_b, audio_b, _ = _first_pts(head[0][2])
        video_c, audio_c, _ = _first_pts(new.segments[self.resume][2])
        a = _decode_audio(before, rate)
        # The one after goes along, to have what follows the last frame.
        b = _decode_audio(new.segments[first : self.resume + 1], rate)

        # In samples. a_start and b_end: where the segments around it are cut.
        a_start = round((audio_a - before_audio) * rate / AAC_FRAME) * AAC_FRAME
        a_end = round((old.end - before[0][0] + before_video - before_audio) * rate)
        a_end = min(a_end, len(a) // 2)
        b_start = round((new.start - head[0][0] + video_b - audio_b) * rate)
        b_start = max(0, b_start)
        b_end = round((audio_c - audio_b) * rate)
        overlap = min(round(seconds * rate), a_end - a_start)
        length = a_end - a_start + b_end - b_start - overlap
        b_start += length % AAC_FRAME
        length -= length % AAC_FRAME
        preroll = PREROLL_FRAMES * AAC_FRAME
        if a_start < preroll or overlap <= 0 or b_end - b_start <= overlap:
            raise FormatError("too short to be mixed")

        mix = a[2 * (a_start - preroll) : 2 * (a_end - overlap)]
        mix.extend(self._fade(a, a_end - overlap, b, b_start, overlap))
        mix.extend(b[2 * (b_start + overlap) : 2 * (b_end + preroll)])
        lead = audio_a - video_a
        # When the next one starts to be heard, and to be the one playing.
        enters = lead + (a_end - overlap - a_start) / rate
        self.switch = enters + overlap / rate / 2
        self.origin = head[0][0] + audio_b - video_b + b_start / rate - enters
        self._encode(
            tail, head, mix, rate, lead, length // AAC_FRAME, enters, overlap / rate,
            audio_b + b_start / rate - video_b,
            length / rate + lead - (audio_c - video_c),
        )  # fmt: skip

    @staticmethod
    def _fade(a, a_from, b, b_from, length):
        """Both at once, one fading out and the other in, with constant power."""
        result = array.array("h", bytes(4 * length))
        step = 64
        a_from, b_from = 2 * a_from, 2 * b_from
        for i in range(0, 2 * length, 2 * step):
            angle = math.pi / 2 * i / (2 * length)
            down, up = math.cos(angle), math.sin(angle)
            stop = min(i + 2 * step, 2 * length)
            result[i:stop] = array.array(
                "h",
                [
                    max(-32768, min(32767, round(x * down + y * up)))
                    for x, y in zip(
                        a[a_from + i : a_from + stop], b[b_from + i : b_from + stop]
                    )
                ],
            )
        return result


class Cut(Transition):
    """From where a segment of a video starts to where it ends, without it."""

    SIZE = (1920, 1080)

    def __init__(self, track, seg, folder, name):
        old, new = copy.copy(track), copy.copy(track)
        old.end, new.start = seg.start, seg.end
        old.mix = new.mix = CUT_FADE
        self.first = old.tail = cut_index(track, seg)
        old.segments = old.segments[: _at(old.segments, old.end) + 2]
        old.rate = _first_pts(old.segments[old.tail][2])[2]
        super().__init__(old, new, folder, name)


def cut_index(track, seg):
    """The first segment of the stream that changes to leave out one of a video."""
    return max(1, _at(track.segments, seg.start - CUT_FADE))


class Bridge(_Clip):
    """From a video to another version of itself, at one of its segments. Their
    sound is the same."""

    FADE = 0.6

    def __init__(self, old, cut, new, folder, name):
        super().__init__(folder, name)
        position = old.segments[cut][0]
        self.origin = position
        self.resume = _at(new.segments, position + 2 * self.FADE) + 1
        if self.resume >= len(new.segments):
            raise FormatError("too late to change it")
        first = _at(new.segments, position)
        before = max(0, first - 1)
        video_a, audio_a, rate = _first_pts(old.segments[cut][2])
        video_b, audio_b, _ = _first_pts(new.segments[before][2])
        video_c, audio_c, _ = _first_pts(new.segments[self.resume][2])
        sound = _decode_audio(new.segments[before : self.resume + 1], rate)
        lead = audio_a - video_a
        start = position + lead - new.segments[before][0] - (audio_b - video_b)
        start = round(start * rate / AAC_FRAME) * AAC_FRAME
        end = round((audio_c - audio_b) * rate / AAC_FRAME) * AAC_FRAME
        preroll = PREROLL_FRAMES * AAC_FRAME
        if start < preroll or end <= start:
            raise FormatError("too early to change it")
        self._encode(
            old.segments[cut : cut + 2], new.segments[first : self.resume],
            sound[2 * (start - preroll) : 2 * (end + preroll)],
            rate, lead, (end - start) // AAC_FRAME, 0, self.FADE,
            position - new.segments[first][0],
            (end - start) / rate + lead - (audio_c - video_c),
        )  # fmt: skip


class _Item:
    """A segment of the stream."""

    _keys = itertools.count()

    def __init__(self, duration, url, new, pts, shown):
        # In the names of its subtitles.
        self.key = next(self._keys)
        self.duration = duration
        self.url = url
        # Whether it doesn't follow the previous one, for the decoder.
        self.new = new
        self.pts = pts
        # What is on screen, for the subtitles: [(prepared, its position when the
        # segment starts, from, to)], these in seconds since the segment starts.
        self.shown = shown


def _seconds(text):
    result = 0.0
    for part in text.replace(",", ".").split(":"):
        result = result * 60 + float(part)
    return result


def parse_subtitles(text):
    """The cues of a WebVTT or SRT file: [(start, end, text)]."""
    cues = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n")):
        match = re.search(r"([\d:.,]+) --> ([\d:.,]+)[^\n]*\n(.+)", block, re.S)
        if match:
            cues.append((_seconds(match[1]), _seconds(match[2]), match[3].strip()))
    return cues


class _Subtitles:
    """The subtitles of the stream. Each track of the device (a slot) is for the
    lyrics or for a language, whatever the video."""

    def __init__(self):
        self._slots = {}
        self._cues = {}
        self._lock = threading.Lock()

    @staticmethod
    def tracks(prepared):
        for track in prepared.tracks:
            if track["trackId"] == captions.LYRICS_TRACK:
                yield track, track["name"]
            elif track.get("trackContentType") == "text/vtt":
                yield track, track["name"]

    def slot(self, track):
        if track["trackId"] == captions.LYRICS_TRACK:
            return LYRICS_SLOT
        name = track["name"]
        if name not in self._slots:
            if len(self._slots) >= SUBTITLE_SLOTS:
                return None
            self._slots[name] = len(self._slots) + 1
        return self._slots[name]

    def _of(self, prepared, slot):
        key = (id(prepared), slot)
        with self._lock:
            if key not in self._cues:
                self._cues[key] = []
                for track, _ in self.tracks(prepared):
                    if self.slot(track) == slot:
                        try:
                            resp = requests.get(track["trackContentId"], timeout=10)
                            resp.raise_for_status()
                            resp.encoding = "utf-8"
                            self._cues[key] = parse_subtitles(resp.text)
                        except requests.RequestException:
                            pass
            return self._cues[key]

    def forget(self, prepared, slot):
        with self._lock:
            self._cues.pop((id(prepared), slot), None)

    def vtt(self, item, slot):
        lines = [
            "WEBVTT",
            "X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:{}".format(
                round(item.pts * 90000)
            ),
        ]
        for prepared, position, since, until in item.shown:
            for start, end, text in self._of(prepared, slot):
                start = max(since, start - position - SUBTITLE_LEAD)
                end = min(until, end - position - SUBTITLE_LEAD)
                if end - start > 0.05:
                    times = "00:00:{:06.3f} --> 00:00:{:06.3f}".format(start, end)
                    lines += ["", times, text]
        return "\n".join(lines) + "\n"


class _Files(dict):
    """Files that are made when the device asks for them (see _HLSFileHandler)."""

    def __init__(self, make):
        super().__init__()
        self._make = make
        # When it asked for the playlist.
        self.polled = float("-inf")

    def get(self, name, default=None):
        if name.endswith("-video.m3u8"):
            self.polled = time.monotonic()
        return functools.partial(self._make, name) if name.endswith(".vtt") else default


class _Part:
    """A track in the stream."""

    def __init__(self, track, start, origin, replaces=False):
        self.track = track
        self.prepared = track.prepared
        self.url = track.prepared.hq.url
        # When it becomes the one playing, and the moment of its position 0.
        self.start = start
        self.origin = origin
        # Until when it plays, once the next one is there.
        self.end = None
        # It is the previous one, in another version.
        self.replaces = replaces
        # The rest of it is not in the stream any more.
        self.cut = False
        # What was left out: [(segment, when, the moment of position 0 from then on)].
        self.cuts = []

    def position(self, moment):
        origin = self.origin
        for _, since, following in self.cuts:
            if moment >= since:
                origin = following
        return max(0, moment - origin)

    def moment(self, position):
        """When a position plays, or None if it was left out."""
        origin = self.origin
        for seg, _, following in self.cuts:
            if position < seg.start:
                break
            if position < seg.end:
                return None
            origin = following
        return position + origin

    def delay(self, seconds):
        """Something before it has changed."""
        self.start += seconds
        self.origin += seconds
        self.cuts = [(seg, t + seconds, o + seconds) for seg, t, o in self.cuts]
        if self.end is not None:
            self.end += seconds


class _Listener:
    def __init__(self, joined, listener):
        self._joined = joined
        self._listener = listener

    def new_media_status(self, status):
        self._listener.new_media_status(self._joined.translate(status))

    def load_media_failed(self, queue_item_id, error_code):
        self._joined.load_failed()
        self._listener.load_media_failed(queue_item_id, error_code)


class JoinedCast:
    """A CastController (it has all it has) that can join videos."""

    def __init__(self, cst, mix=0):
        self._cst = cst
        self._mix = mix
        self._lock = threading.RLock()
        self._server = None
        self._folder = None
        self._base_url = None
        self._loads = 0
        self._mixes = 0
        self._subtitles = _Subtitles()
        # Whether another version of the video is being prepared.
        self.expects_change = False
        # What is shown while the device has nothing of ours (see `sleep`), and what is
        # asked for then: "play" or "stop".
        self._asleep = None
        self.wanted = None
        self._forget()

    def __getattr__(self, name):
        return getattr(self._cst, name)

    def _forget(self):
        self._url = self._name = None
        self._parts = []
        self._current = 0
        # What the device has been told of, and what it will be told later.
        self._items = []
        self._plan = []
        self._published = 0.0
        # Not to be told yet: something is being left out there.
        self._held = []
        # Nothing else will be added; and the device knows.
        self._closing = self._ended = False
        self._joining = None
        self._replacing = None
        self._hurrying = None
        # Where a seek should land, until it does.
        self._target = None
        # Where it is being loaded again, and until when to wait for it.
        self._reloading = None
        self._load_options = {}

    def add_media_listener(self, listener):
        self._cst.add_media_listener(_Listener(self, listener))

    # --- what the device says, as if the current video was all there is ---

    @property
    def media_status(self):
        return self._asleep or self.device_status

    @property
    def device_status(self):
        return self.translate(self._cst.media_status)

    # --- when the device closes what was paused for too long ---

    def sleep(self, content_id, position, duration):
        """Look paused there, and only take note of what is asked for."""
        self.wanted = None
        self._asleep = SimpleNamespace(
            content_id=content_id,
            player_state="PAUSED",
            idle_reason=None,
            adjusted_current_time=position,
            duration=duration,
            current_subtitle_tracks=[],
        )

    def wake(self):
        """Returns the position, that may have been changed."""
        asleep, self._asleep = self._asleep, None
        return asleep.adjusted_current_time

    def play(self):
        if self._asleep:
            self.wanted = "play"
        else:
            self._cst.play()

    def pause(self):
        if not self._asleep:
            self._cst.pause()

    def kill(self, **options):
        if self._asleep:
            self.wanted = "stop"
        else:
            self._cst.kill(**options)

    def translate(self, status):
        with self._lock:
            if self._reloading and status is not None:
                state = self._reload_state(status)
                if state:
                    return state
            if not self._url or status is None or status.content_id != self._url:
                return status
            part = self._parts[self._current]
            state, reason = status.player_state, status.idle_reason
            now = self._time(status)
            ended = part.end is not None and now >= part.end
            if ended and self._parts[self._current + 1].replaces:
                # It goes on as before until the other one is loaded.
                ended = False
            if state in BUSY and ended:
                state, reason = "IDLE", "FINISHED"
            return SimpleNamespace(
                content_id=part.url,
                player_state=state,
                idle_reason=reason,
                adjusted_current_time=part.position(now),
                duration=part.prepared.stream.duration or part.track.length,
                current_subtitle_tracks=getattr(status, "current_subtitle_tracks", []),
            )

    def _reload_state(self, status):
        """What to say while the video is loaded again to seek: at first, the device
        still tells how the previous load is, or how it ended. None if it is over."""
        position, deadline = self._reloading
        url, state = status.content_id, status.player_state
        if url == self._url:
            old = state not in BUSY and status.idle_reason not in ("ERROR", "CANCELLED")
        else:
            old = url is None or url.startswith(self._base_url)
        if not old:
            self._reloading = None
            return None
        failed = time.monotonic() > deadline
        part = self._parts[self._current]
        return SimpleNamespace(
            content_id=part.url,
            player_state="IDLE" if failed else "BUFFERING",
            idle_reason="ERROR" if failed else None,
            adjusted_current_time=position,
            duration=part.prepared.stream.duration or part.track.length,
            current_subtitle_tracks=getattr(status, "current_subtitle_tracks", []),
        )

    def load_failed(self):
        with self._lock:
            if self._reloading:
                self._reloading = self._reloading[0], 0

    def _time(self, status):
        now = status.adjusted_current_time or 0
        if self._target:
            target, since = self._target
            waited = time.monotonic() - since
            if abs(now - target - waited) > SEEK_TOLERANCE and waited < SEEK_TIMEOUT:
                return target
        return now

    def forget_lyrics(self, prepared):
        """They have just been found: read them again."""
        self._subtitles.forget(prepared, LYRICS_SLOT)

    def tracks_of(self, prepared):
        """Its subtitles, with the ids the device knows them by, and the lyrics' id."""
        with self._lock:
            if not self._url:
                return prepared.tracks, captions.LYRICS_TRACK
            ids = {}
            for track in self._cst.media_status.subtitle_tracks or []:
                ids[track.get("name")] = track.get("trackId")
            result, lyrics = [], None
            for track, name in self._subtitles.tracks(prepared):
                slot = self._subtitles.slot(track)
                number = ids.get(SLOT_NAME.format(slot))
                if number is None:
                    continue
                if slot == LYRICS_SLOT:
                    lyrics = number
                result.append({**track, "trackId": number, "name": name})
            return result, lyrics

    # --- playing ---

    def load(self, prepared, position, join=False, **options):
        """Play a video: at once if it is already in the stream (returns False)."""
        with self._lock:
            if self._go_to(prepared):
                return False
            self._load(prepared, position, join, options)
            return True

    def _go_to(self, prepared):
        if not self._url:
            return False
        for index in (self._current + 1, self._current - 1):
            if not 0 <= index < len(self._parts):
                continue
            part = self._parts[index]
            if part.prepared is not prepared or (index < self._current and part.cut):
                continue
            status = self._cst.media_status
            if status.content_id != self._url or status.player_state not in BUSY:
                return False
            now = self._time(status)
            if index > self._current and now >= part.start:
                self._current = index
            elif not self._reaches(part.start):
                return False
            else:
                self._current = index
                self._seek(part.start)
            return True
        return False

    def _reaches(self, moment):
        return self._ended or moment <= self._published - SEEK_EDGE

    def _load(self, prepared, position, join, options):
        self._forget()
        track = None
        if join:
            try:
                track = Track(prepared, self._mix if prepared.is_song else 0)
                self._serve(prepared.stream.local_ip)
            except (FormatError, OSError):
                # It is just loaded on its own.
                track = None
        if track is None:
            url = prepared.hq.url if prepared.hq else prepared.stream.video_url
            self._cst.play_media_url(url, current_time=position, **options)
            return
        self._loads += 1
        self._name = "joined{}".format(self._loads)
        self._url = "{}{}.m3u8".format(self._base_url, self._name)
        self._load_options = options
        self._parts = [_Part(track, 0.0, 0.0)]
        if position >= sum(track.segments[track.tail - 1][:2]) - 1:
            # It starts in the part that is held back.
            track.tail, track.mix = len(track.segments), 0
        track.add_to(self._plan, 0, track.tail)
        self._leave_out(self._parts[0], position)
        self._write_main()
        self._publish(position + self._ahead)
        self._cst.play_media_url(
            self._url,
            current_time=position,
            **{
                **options,
                "content_type": HLS_CONTENT_TYPE,
                "stream_type": "BUFFERED",
                "media_info": {
                    **HLS_MEDIA_INFO,
                    "textTrackStyle": captions.TEXT_STYLE,
                },
            },
        )

    def _reload(self, part, position):
        """Seek by loading the video again."""
        self._load(part.prepared, position, True, self._load_options)
        if self._url:
            self._reloading = position, time.monotonic() + RELOAD_TIMEOUT

    def seek(self, position):
        with self._lock:
            asleep = self._asleep
            if asleep:
                asleep.adjusted_current_time = max(
                    0, min(position, (asleep.duration or position + 1) - 1)
                )
                return
            if not self._url:
                self._cst.seek(position)
                return
            part = self._parts[self._current]
            end = part.end if part.end is not None else self._planned
            target = part.moment(position)
            if target is None:
                # They want to see it.
                for seg, _, _ in part.cuts:
                    if seg.start <= position < seg.end:
                        seg.skipped = True
                self._reload(part, position)
                return
            target = max(part.start, min(target, end - 1))
            if self._reaches(target):
                self._seek(target)
                return
            self._reload(part, max(part.position(part.start), position))

    def _seek(self, target):
        since = time.monotonic()
        self._target = (target, since)
        # Sometimes the device doesn't answer for a long time, or ever: nothing can
        # wait for it. _check_seek sees whether it worked.
        threading.Thread(
            target=self._send_seek, args=(self._url, self._target), daemon=True
        ).start()
        threading.Thread(
            target=self._check_seek, args=(self._url, self._target), daemon=True
        ).start()

    def _send_seek(self, url, target):
        with self._lock:
            if self._url != url or self._target is not target:
                return
        try:
            self._cst.seek(target[0])
        except (CattUserError, PyChromecastError):
            pass

    def _check_seek(self, url, target):
        """The device may not reach what was added lately: load it again then."""
        moment, since = target
        while True:
            time.sleep(0.5)
            with self._lock:
                if self._url != url or self._target is not target:
                    return
                status = self._cst.media_status
                if status.content_id != url or status.player_state == "IDLE":
                    return
                waited = time.monotonic() - since
                now = status.adjusted_current_time or 0
                if status.player_state == "PLAYING" and waited > 1:
                    if moment - 1 <= now <= moment + waited + SEEK_TOLERANCE:
                        self._target = None
                        return
                if waited < SEEK_TIMEOUT or status.player_state == "PAUSED":
                    if waited >= SEEK_TIMEOUT:
                        self._target = None
                        return
                    continue
                part = self._parts[self._current]
                self._reload(part, part.position(moment))
                return

    # --- the playlist ---

    def _serve(self, address):
        if self._server:
            return
        self._folder = tempfile.mkdtemp(prefix="catt-hq-")
        with open(os.path.join(self._folder, "catt.pid"), "w") as f:
            f.write(str(os.getpid()))
        self._server = ThreadingHTTPServer(
            (address, 0), functools.partial(_HLSFileHandler, directory=self._folder)
        )
        self._server.daemon_threads = True
        self._server.on_request = _Files(self._make_subtitles)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self._base_url = "http://{}:{}/".format(address, self._server.server_address[1])
        threading.Thread(target=self._pump, args=(self._server,), daemon=True).start()

    def _write_file(self, name, text):
        path = os.path.join(self._folder, name)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(path + ".tmp", path)

    def _write_main(self):
        lines = ["#EXTM3U"]
        for slot in range(SUBTITLE_SLOTS + 1):
            lines.append(
                '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="{}",LANGUAGE="und",'
                'DEFAULT=NO,AUTOSELECT=NO,FORCED=NO,URI="{}-subs{}.m3u8"'.format(
                    SLOT_NAME.format(slot), self._name, slot
                )
            )
        lines += [
            '#EXT-X-STREAM-INF:BANDWIDTH=6000000,CODECS="avc1.640029,mp4a.40.2",'
            'SUBTITLES="subs"',
            self._name + "-video.m3u8",
        ]
        self._write_file(self._name + ".m3u8", "\n".join(lines) + "\n")

    def _write(self):
        """The playlist of the video, and those of each track of subtitles."""
        # Segments start at keyframes, which may be far from each other. It can't
        # change later.
        header = [
            "#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:10",
            "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:EVENT",
        ]  # fmt: skip
        for slot in (None, *range(SUBTITLE_SLOTS + 1)):
            lines = list(header)
            for item in self._items:
                if item.new:
                    lines.append("#EXT-X-DISCONTINUITY")
                lines.append("#EXTINF:{:.6f},".format(item.duration))
                lines.append(
                    item.url
                    if slot is None
                    else "{}-{}-{}.vtt".format(self._name, slot, item.key)
                )
            if self._ended:
                lines.append("#EXT-X-ENDLIST")
            kind = "video" if slot is None else "subs{}".format(slot)
            self._write_file(
                "{}-{}.m3u8".format(self._name, kind), "\n".join(lines) + "\n"
            )

    def _make_subtitles(self, name):
        match = re.fullmatch(r"(joined\d+)-(\d+)-(\d+)\.vtt", name)
        with self._lock:
            if not match or match[1] != self._name or not self._folder:
                return
            key = int(match[3])
            item = next((item for item in self._items if item.key == key), None)
            if not item:
                return
        text = self._subtitles.vtt(item, int(match[2]))
        try:
            self._write_file(name, text)
        except (OSError, TypeError):
            # It is closing.
            pass

    @property
    def _planned(self):
        return self._published + sum(item.duration for item in self._plan)

    @property
    def _ahead(self):
        if self._parts[self._current].track.length > LONG_VIDEO:
            return math.inf
        return AHEAD_OF_CHANGE if self.expects_change else AHEAD

    def _publish(self, until):
        """Tell the device of what is planned until some moment."""
        news = False
        while self._plan and self._published < until:
            if self._plan[0] in self._held:
                break
            item = self._plan.pop(0)
            self._items.append(item)
            self._published += item.duration
            news = True
        if self._closing and not self._plan and not self._ended:
            self._ended = news = True
        if news:
            self._write()

    def _pump(self, server):
        while True:
            time.sleep(PUMP_INTERVAL)
            with self._lock:
                if self._server is not server:
                    return
                if not self._url or self._ended:
                    continue
                status = self._cst.media_status
                if status.content_id == self._url and status.player_state in BUSY:
                    self._publish(self._time(status) + self._ahead)

    def _start(self, work, *args):
        threading.Thread(target=work, args=(self._url, *args), daemon=True).start()

    def _new_name(self, kind):
        self._mixes += 1
        return "{}{}".format(kind, self._mixes)

    @property
    def remaining(self):
        """Seconds until the device runs out of what is planned, or None if
        there is nothing to add to it (any more, or yet)."""
        with self._lock:
            if not self._url or self._closing or self._joining or self._replacing:
                return None
            if self._hurrying:
                return None
            if self._current != len(self._parts) - 1:
                return None
            status = self._cst.media_status
            if status.content_id != self._url:
                return None
            return self._planned - self._time(status)

    def has(self, prepared):
        """Whether the device has been told to play it after the current one."""
        with self._lock:
            parts = [p.prepared for p in self._parts[self._current :]]
            pending = (self._joining, self._replacing, self._hurrying)
            return prepared in parts or prepared in pending

    def join(self, prepared):
        """Add the video that goes after the last one (in the background)."""
        with self._lock:
            self._joining = prepared
            self._start(self._join, prepared)

    def _add_clip(self, clip, before, after, switch):
        """Add a clip: `before` and `after` are what it goes from and to, as
        (prepared, its position when the clip begins)."""
        moment = 0.0
        for duration, name in clip.segments:
            shown = []
            for (prepared, position), since, until in (
                (before, 0, switch - moment),
                (after, switch - moment, duration),
            ):
                since, until = max(0, since), min(duration, until)
                if since < until:
                    shown.append((prepared, position + moment, since, until))
            self._plan.append(
                _Item(
                    duration,
                    self._base_url + name,
                    not moment,
                    clip.pts + moment,
                    shown,
                )
            )
            moment += duration

    def _join(self, url, prepared):
        old = self._parts[-1].track
        transition = track = None
        try:
            track = Track(prepared, self._mix if prepared.is_song else 0)
            if old.mix and track.mix:
                transition = Transition(old, track, self._folder, self._new_name("mix"))
        except (FormatError, OSError, TypeError):
            pass
        with self._lock:
            if self._url != url:
                return
            self._joining = None
            if track is None or prepared.stopped:
                self.finish()
                return
            if not transition:
                old.add_to(self._plan, old.tail, _at(old.segments, old.end - 0.05) + 1)
            self._append(old, track, transition)

    def _append(self, old, track, transition):
        """Add a track after what is planned."""
        if transition:
            begins = self._planned
            self._add_clip(
                transition,
                (old.prepared, old.segments[old.tail][0]),
                (track.prepared, transition.origin),
                transition.switch,
            )
            start, origin = begins + transition.switch, begins - transition.origin
            first = transition.resume
        else:
            first = _at(track.segments, track.start)
            start = self._planned
            origin = start - track.segments[first][0]
        self._parts[-1].end = start
        self._parts.append(_Part(track, start, origin))
        track.add_to(self._plan, first, track.tail, new=True)
        self._leave_out(self._parts[-1])

    # --- without sponsors ---

    def _planned_index(self, track, segment):
        """Where a segment of a track is in the plan, or None."""
        name = os.path.basename(track.segments[segment][2])
        url = track.prepared.hq.url.rpartition("/")[0] + "/" + name
        return next((i for i, x in enumerate(self._plan) if x.url == url), None)

    def _leave_out(self, part, position=None):
        """Take what is to be skipped out of what is planned (in the background),
        from a position on. What can't be is skipped by the player."""
        track, wanted = part.track, []
        for seg in part.prepared.segments:
            if seg.action != "auto" or seg.skipped:
                continue
            if seg.start <= track.start or seg.end >= track.end:
                continue
            if position is not None and seg.start < position + CUT_AFTER:
                continue
            index = self._planned_index(track, cut_index(track, seg))
            if index is not None:
                wanted.append((seg, self._plan[index]))
        if wanted:
            self._held += [item for _, item in wanted]
            self._start(self._cut, part, wanted)

    def _cut(self, url, part, wanted):
        for seg, item in wanted:
            try:
                clip = Cut(part.track, seg, self._folder, self._new_name("cut"))
            except (FormatError, OSError, TypeError):
                clip = None
            while True:
                with self._lock:
                    if self._url != url:
                        return
                    # These have taken note of the plan.
                    if not (self._joining or self._replacing or self._hurrying):
                        self._held.remove(item)
                        if clip and not seg.skipped:
                            self._apply_cut(part, seg, clip)
                        break
                time.sleep(0.1)

    def _apply_cut(self, part, seg, clip):
        first = self._planned_index(part.track, clip.first)
        resume = self._planned_index(part.track, clip.resume)
        if part not in self._parts or first is None or resume is None:
            return
        planned, rest = self._planned, self._plan[resume:]
        self._plan = self._plan[:first]
        begins = self._planned
        self._add_clip(
            clip,
            (part.prepared, part.track.segments[clip.first][0]),
            (part.prepared, clip.origin),
            clip.switch,
        )
        rest[0].new = True
        self._plan += rest
        part.cuts.append((seg, begins + clip.switch, begins - clip.origin))
        change = self._planned - planned
        if part.end is not None:
            part.end += change
        for other in self._parts[self._parts.index(part) + 1 :]:
            other.delay(change)

    @property
    def left_out(self):
        """The last segment that the current video has gone on without, or None."""
        with self._lock:
            if not self._url or self._reloading:
                return None
            now = self._time(self._cst.media_status)
            cuts = self._parts[self._current].cuts
            return next((seg for seg, t, _ in reversed(cuts) if now >= t), None)

    @property
    def can_change(self):
        """Whether what follows in the stream may still be another thing."""
        with self._lock:
            status = self._cst.media_status
            return (
                bool(self._url)
                and not self._ended
                and status.content_id == self._url
                and status.player_state in ("PLAYING", "BUFFERING")
            )

    def hurry(self, prepared):
        """Go on with another video as soon as possible without a gap: from the first
        moment that the device hasn't downloaded yet (in the background; see `has`).
        It replaces the one that was going to be next, if any. Returns False if it
        can't be done (now), and True too if it was about to come."""
        with self._lock:
            if not self._url or self._ended or self._hurrying:
                return False
            if self._joining or self._replacing:
                return False
            status = self._cst.media_status
            if status.content_id != self._url or status.player_state != "PLAYING":
                return False
            now = self._time(status)
            part = self._parts[self._current]
            following = self._parts[self._current + 1 :]
            if following and following[0].replaces:
                return False
            about_to_come = bool(following) and following[0].prepared is prepared
            if part.prepared is prepared:
                return False
            # Until it asks again, it goes on with what it knows.
            waited = time.monotonic() - self._server.on_request.polled
            unaware = max(0, POLL - waited) if waited < 2 * POLL else POLL
            earliest = now + max(HURRY, DOWNLOADED + unaware + 1)
            urls = {
                part.prepared.hq.url.rpartition("/")[0]
                + "/"
                + os.path.basename(path): i
                for i, (_, _, path) in enumerate(part.track.segments)
            }
            moment, found = 0.0, None
            items, told = self._items + self._plan, len(self._items)
            for index, item in enumerate(items):
                if moment >= earliest and item.url in urls:
                    found = index, urls[item.url], moment
                    break
                moment += item.duration
            if not found or found[1] < 1:
                return about_to_come
            index, cut, moment = found
            before = items, self._parts, self._closing
            self._items, self._plan = items[:index], []
            if index > told:
                self._items, self._plan = items[:told], items[told:index]
            else:
                self._published = moment
            self._parts = self._parts[: self._current + 1]
            self._closing = False
            self._hurrying = prepared
            self._write()
            self._start(self._hurry, part, cut, prepared, before)
            return True

    def _hurry(self, url, part, cut, prepared, before):
        old = copy.copy(part.track)
        track = transition = None
        try:
            track = Track(prepared, self._mix if prepared.is_song else 0)
            if self._mix and track.mix:
                old.tail, old.mix = cut, self._mix
                old.end = min(old.end, old.segments[cut][0] + self._mix)
                old.segments = old.segments[: _at(old.segments, old.end) + 2]
                old.rate = old.rate or _first_pts(old.segments[cut][2])[2]
                transition = Transition(old, track, self._folder, self._new_name("mix"))
        except (FormatError, OSError, TypeError):
            pass
        with self._lock:
            if self._url != url:
                return
            self._hurrying = None
            if track is None or prepared.stopped:
                # As it was.
                items, self._parts, self._closing = before
                self._plan = items[len(self._items) :]
                return
            part.cut = True
            self._append(old, track, transition)
            self._publish(self._time(self._cst.media_status) + AHEAD)

    def replace(self, prepared, other):
        """Go on with another version of the video that is playing (in the
        background). Returns False if it can't be done without loading it."""
        with self._lock:
            if not self._url or self._joining or self._replacing:
                return False
            part = self._parts[-1]
            if part.prepared is not prepared or self._current != len(self._parts) - 1:
                return False
            self._replacing = other
            self._start(self._replace, part, other)
            return True

    @property
    def replacing(self):
        return self._replacing is not None

    def _replace(self, url, part, other):
        # Meanwhile, nothing after the point where it changes is given to the device.
        old, rest, bridge = part.track, [], None
        track = cut = None
        with self._lock:
            if self._url != url:
                return
            base = part.prepared.hq.url.rpartition("/")[0] + "/"
            urls = {
                base + os.path.basename(path): i
                for i, (_, _, path) in enumerate(old.segments)
            }
            for index, item in enumerate(self._plan):
                if item.url in urls:
                    cut = urls[item.url]
                    self._plan, rest = self._plan[:index], self._plan[index:]
                    break
        if cut is not None:
            try:
                track = Track(other, self._mix if other.is_song else 0)
                bridge = Bridge(old, cut, track, self._folder, self._new_name("bridge"))
            except (FormatError, OSError, TypeError):
                pass
        with self._lock:
            if self._url != url:
                return
            self._replacing = None
            if not bridge or other.stopped:
                self._plan += rest
                return
            begins = self._planned
            position = old.segments[cut][0]
            self._add_clip(bridge, (part.prepared, position), (other, position), 0)
            last = len(track.segments) if self._closing else track.tail
            track.add_to(self._plan, bridge.resume, max(last, bridge.resume), new=True)
            track.tail = max(track.tail, bridge.resume)
            part.end = begins
            self._parts.append(_Part(track, begins, begins - position, replaces=True))
            self._leave_out(self._parts[-1])

    def reached(self, prepared):
        """Whether the device is already playing what replaces the current video."""
        with self._lock:
            if not self._url or self._current + 1 >= len(self._parts):
                return False
            part = self._parts[self._current + 1]
            if part.prepared is not prepared or not part.replaces:
                return False
            status = self._cst.media_status
            return status.content_id == self._url and self._time(status) >= part.start

    def finish(self):
        """Nothing goes after the last video: let it end."""
        with self._lock:
            if not self._url or self._closing:
                return
            track = self._parts[-1].track
            track.add_to(self._plan, track.tail, len(track.segments))
            self._closing = True

    def close(self):
        with self._lock:
            self._forget()
            if self._server:
                self._server.shutdown()
                self._server.server_close()
                self._server = None
            if self._folder:
                shutil.rmtree(self._folder, ignore_errors=True)
                self._folder = None
