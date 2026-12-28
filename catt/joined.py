"""Casts the videos of a queue as a single stream, so there is no gap between them.

Loading a video takes a Chromecast about 5 seconds. Here the device only loads a
playlist that keeps growing: before a video ends, the next one is added to it,
optionally mixed with the end of the current one (see Transition).

JoinedCast stands between the QueuePlayer and the device, and makes each video look
like it was loaded on its own: its URL, its position and its end.

The playlist has no known duration, so the device treats it as a live stream, and
other apps (Google Home...) can't show how much is left.
"""

import array
import functools
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

from .error import FormatError
from .hq_stream import HLS_CONTENT_TYPE
from .hq_stream import _die_with_parent
from .hq_stream import _HLSFileHandler

# A seek is only trusted to have worked if it lands this close, this soon.
SEEK_TOLERANCE = 8
SEEK_TIMEOUT = 6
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


def read_playlist(folder):
    """The segments of an HLS stream: [(start, duration, path)]."""
    segments, start, duration = [], 0.0, None
    with open(os.path.join(folder, "index.m3u8")) as f:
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
        self.rate = None
        # The segments from this one on are held back until there is a transition.
        self.tail = _at(self.segments, max(0, self.end - 0.05)) + 1
        self.mix = 0
        if mix and self.end - self.start > 4 * mix + 2 * MAX_SILENCE:
            self._trim_silence()
            self.mix = mix
            self.tail = max(1, _at(self.segments, self.end - mix))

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


class Transition:
    """The end of a track mixed with the start of the next one, as HLS segments.

    It replaces the segments of both that it covers. Those before and after are
    left as they are, so the sound must go on exactly where they cut it: the mix is
    aligned to their AAC frames.
    """

    def __init__(self, old, new, folder, name):
        seconds = min(old.mix, new.mix)
        tail = old.segments[old.tail :]
        # Where the next one goes on by itself.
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
        # The one after goes along, to have what follows the last frame.
        a = _decode_audio(before, rate)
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
        pcm = os.path.join(folder, name + ".pcm")
        if sys.byteorder == "big":
            mix.byteswap()
        with open(pcm, "wb") as f:
            mix.tofile(f)

        lead = audio_a - video_a
        # When the next one starts to be heard, and to be the one playing.
        enters = lead + (a_end - overlap - a_start) / rate
        self.switch = enters + overlap / rate / 2
        # The position of the next one when this begins.
        self.origin = head[0][0] + audio_b - video_b + b_start / rate - enters
        duration = length / rate + lead - (audio_c - video_c)
        frames = length // AAC_FRAME
        scale = (
            "setpts=PTS-STARTPTS,fps={fps},scale={w}:{h}:force_original_aspect_ratio="
            "decrease,pad={w}:{h}:-1:-1,setsar=1,format=yuv420p,settb=1/{fps}"
        ).format(fps=MIX_FPS, w=MIX_SIZE[0], h=MIX_SIZE[1])
        from_b = max(0, audio_b + b_start / rate - video_b)
        graph = (
            "[0:v]{scale},tpad=stop_mode=clone:stop_duration=10,"
            "trim=duration={until:.4f},fps={fps},settb=1/{fps}[a];"
            "[1:v]{scale},trim=start={from_b:.4f},setpts=PTS-STARTPTS,"
            "tpad=stop_mode=clone:stop_duration=2,fps={fps},settb=1/{fps}[b];"
            "[a][b]xfade=transition=fade:duration={fade:.4f}:offset={enters:.4f},"
            "trim=duration={duration:.4f},format=yuv420p[v]"
        ).format(
            scale=scale, fps=MIX_FPS, until=enters + overlap / rate + 0.1, from_b=from_b,
            fade=overlap / rate, enters=enters, duration=duration,
        )  # fmt: skip
        _run(
            [
                "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                "-i", _concat(tail), "-i", _concat(head),
                "-itsoffset", "{:.6f}".format(lead - preroll / rate),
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
                "-hls_segment_filename", os.path.join(folder, name + "-%02d.ts"),
                os.path.join(folder, name + ".m3u8"),
            ]
        )  # fmt: skip
        os.unlink(pcm)
        self.segments = []
        with open(os.path.join(folder, name + ".m3u8")) as f:
            for line in f:
                if line.startswith("#EXTINF:"):
                    self.segments.append([float(line[8:].split(",")[0])])
                elif not line.startswith("#"):
                    self.segments[-1].append(line.strip())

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


class _Part:
    """A track in the playlist."""

    def __init__(self, track, start, origin):
        self.track = track
        self.prepared = track.prepared
        self.url = track.prepared.hq.url
        # When it becomes the one playing, and the moment of its position 0.
        self.start = start
        self.origin = origin
        # Until when it plays, once the next one is there.
        self.end = None


class _Listener:
    def __init__(self, joined, listener):
        self._joined = joined
        self._listener = listener

    def new_media_status(self, status):
        self._listener.new_media_status(self._joined.translate(status))

    def load_media_failed(self, queue_item_id, error_code):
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
        self._forget()

    def __getattr__(self, name):
        return getattr(self._cst, name)

    def _forget(self):
        self._url = None
        self._lines = []
        self._parts = []
        self._current = 0
        self._published = 0.0
        self._ended = False
        self._joining = None
        # Where a seek should land, until it does.
        self._target = None
        self._load_options = {}

    def add_media_listener(self, listener):
        self._cst.add_media_listener(_Listener(self, listener))

    # --- what the device says, as if the current video was all there is ---

    @property
    def media_status(self):
        return self.translate(self._cst.media_status)

    def translate(self, status):
        with self._lock:
            if not self._url or status is None or status.content_id != self._url:
                return status
            part = self._parts[self._current]
            state, reason = status.player_state, status.idle_reason
            now = self._time(status)
            if state in BUSY and part.end is not None and now >= part.end:
                state, reason = "IDLE", "FINISHED"
            return SimpleNamespace(
                content_id=part.url,
                player_state=state,
                idle_reason=reason,
                adjusted_current_time=max(0, now - part.origin),
                duration=part.prepared.stream.duration or part.track.length,
                current_subtitle_tracks=getattr(status, "current_subtitle_tracks", []),
            )

    def _time(self, status):
        now = status.adjusted_current_time or 0
        if self._target:
            target, since = self._target
            waited = time.monotonic() - since
            if abs(now - target - waited) > SEEK_TOLERANCE and waited < SEEK_TIMEOUT:
                return target
        return now

    def shows_tracks_of(self, prepared):
        """Whether its subtitles can be chosen: only those of the video that was
        loaded, the device doesn't take more later."""
        with self._lock:
            return not self._url or self._parts[0].prepared is prepared

    # --- playing ---

    def load(self, prepared, position, join=False, **options):
        """Play a video: at once if it is already in the playlist."""
        with self._lock:
            if self._go_to(prepared):
                return
            self._load(prepared, position, join, options)

    def _go_to(self, prepared):
        if not self._url:
            return False
        for index in (self._current + 1, self._current - 1):
            if not 0 <= index < len(self._parts):
                continue
            part = self._parts[index]
            if part.prepared is not prepared:
                continue
            status = self._cst.media_status
            if status.content_id != self._url or status.player_state not in BUSY:
                return False
            now = self._time(status)
            arrived = index > self._current and now >= part.start
            self._current = index
            if arrived:
                if getattr(status, "current_subtitle_tracks", None):
                    # They are the previous one's.
                    threading.Thread(target=self._hide_subtitles, daemon=True).start()
            else:
                self._seek(part.start)
            return True
        return False

    def _hide_subtitles(self):
        try:
            self._cst.disable_subtitle()
        except Exception:
            pass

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
        name = "joined{}.m3u8".format(self._loads)
        self._path = os.path.join(self._folder, name)
        self._url = self._base_url + name
        self._load_options = options
        self._parts = [_Part(track, 0.0, 0.0)]
        if position >= sum(track.segments[track.tail - 1][:2]) - 1:
            # It starts in the part that is held back.
            track.tail, track.mix = len(track.segments), 0
        self._add(track, 0, track.tail)
        self._write()
        self._cst.play_media_url(
            self._url,
            current_time=position,
            **{**options, "content_type": HLS_CONTENT_TYPE, "stream_type": "BUFFERED"},
        )

    def seek(self, position):
        with self._lock:
            if not self._url:
                self._cst.seek(position)
                return
            part = self._parts[self._current]
            end = part.end if part.end is not None else self._published
            self._seek(max(part.start, min(position + part.origin, end - 1)))

    def _seek(self, target):
        since = time.monotonic()
        self._target = (target, since)
        self._cst.seek(target)
        threading.Thread(
            target=self._check_seek, args=(self._url, self._target), daemon=True
        ).start()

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
                self._load(
                    part.prepared, max(0, moment - part.origin), True,
                    self._load_options,
                )  # fmt: skip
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
        self._server.on_request = {}
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self._base_url = "http://{}:{}/".format(address, self._server.server_address[1])

    def _add(self, track, first, last):
        for _, duration, path in track.segments[first:last]:
            url = track.prepared.hq.url.rpartition("/")[0]
            self._add_segment(duration, "{}/{}".format(url, os.path.basename(path)))

    def _add_segment(self, duration, url):
        self._lines += ["#EXTINF:{:.6f},".format(duration), url]
        self._published += duration

    def _write(self):
        # Segments start at keyframes, which may be far from each other.
        longest = max(float(li[8:-1]) for li in self._lines if li.startswith("#EXTINF"))
        text = "\n".join(
            [
                "#EXTM3U", "#EXT-X-VERSION:3",
                "#EXT-X-TARGETDURATION:{}".format(max(10, math.ceil(longest))),
                "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:EVENT",
                *self._lines, *(["#EXT-X-ENDLIST"] if self._ended else []), "",
            ]
        )  # fmt: skip
        with open(self._path + ".tmp", "w") as f:
            f.write(text)
        os.replace(self._path + ".tmp", self._path)

    @property
    def remaining(self):
        """Seconds until the device runs out of what it has been given, or None if
        there is nothing to add to it (any more, or yet)."""
        with self._lock:
            if not self._url or self._ended or self._joining:
                return None
            if self._current != len(self._parts) - 1:
                return None
            status = self._cst.media_status
            if status.content_id != self._url:
                return None
            return self._published - self._time(status)

    def has(self, prepared):
        """Whether the device has been told to play it after the current one."""
        with self._lock:
            parts = [p.prepared for p in self._parts[self._current :]]
            return prepared in parts or prepared is self._joining

    def join(self, prepared):
        """Add the video that goes after the last one (in the background)."""
        with self._lock:
            self._joining = prepared
            threading.Thread(
                target=self._join, args=(self._url, prepared), daemon=True
            ).start()

    def _join(self, url, prepared):
        old = self._parts[-1].track
        transition = track = None
        try:
            track = Track(prepared, self._mix if prepared.is_song else 0)
            if old.mix and track.mix:
                self._mixes += 1
                name = "mix{}".format(self._mixes)
                transition = Transition(old, track, self._folder, name)
        except (FormatError, OSError):
            pass
        with self._lock:
            if self._url != url:
                return
            self._joining = None
            if track is None or prepared.stopped:
                self.finish()
                return
            last = self._parts[-1]
            if transition:
                begins = self._published
                self._lines.append("#EXT-X-DISCONTINUITY")
                for duration, name in transition.segments:
                    self._add_segment(duration, self._base_url + name)
                part = _Part(
                    track, begins + transition.switch, begins - transition.origin
                )
                first = transition.resume
            else:
                self._add(old, old.tail, _at(old.segments, old.end - 0.05) + 1)
                first = _at(track.segments, track.start)
                part = _Part(
                    track, self._published, self._published - track.segments[first][0]
                )
            last.end = part.start
            self._lines.append("#EXT-X-DISCONTINUITY")
            self._add(track, first, track.tail)
            self._parts.append(part)
            self._write()

    def finish(self):
        """Nothing goes after the last video: let it end."""
        with self._lock:
            if not self._url or self._ended:
                return
            track = self._parts[-1].track
            self._add(track, track.tail, len(track.segments))
            self._ended = True
            self._write()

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
