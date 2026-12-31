"""Plays a PlayQueue on the Chromecast, one high quality stream after another."""

import random
import threading
import time

import click
import requests
from pychromecast.error import PyChromecastError

from . import captions
from . import lyrics
from . import resume as resume_store
from . import sponsorblock
from .error import CastError
from .error import CattUserError
from .error import FormatError
from .hq_stream import FULL_REMUX_WAIT
from .hq_stream import HLS_CONTENT_TYPE
from .hq_stream import HLS_MEDIA_INFO
from .hq_stream import HQStream
from .joined import LONG_VIDEO
from .joined import JoinedCast
from .joined import parse_subtitles
from .mpris import MprisBridge
from .outage import clock
from .outage import Outage
from .playqueue import RESTART_AFTER
from .resume import END_MARGIN as FORGET_MARGIN
from .resume import resume_key
from .stream_info import StreamInfo
from .util import echo_progress
from .util import echo_started
from .util import echo_thumbnail
from .util import echo_warning
from .util import human_time

START_TIMEOUT = 30
# How long a video being loaded may look failed or cancelled: right after another
# one, the device still reports that one's end for a moment.
IDLE_GRACE = 2
POLL_INTERVAL = 0.3
# For the delay of the lyrics not to be changing any more.
DELAY_SETTLES = 1.2
# For a change of the lyrics mode to be applied.
MODE_WAIT = 0.7
SAVE_INTERVAL = 5
# The device closes what has been paused for some 20 minutes. If it was paused for this
# long, that is why it is gone: nobody has stopped it.
LONG_PAUSE = 10 * 60
# For how long it can go on then.
LONGEST_SLEEP = 12 * 60 * 60
# Give up after this many videos in a row that can't be played: it is probably
# not their fault (no network, YouTube changed something...).
MAX_FAILURES = 4
# Prepare the next video as soon as the current one plays, unless it is long:
# (LONG_VIDEO) streams are kept in /tmp, usually in RAM.
PRELOAD_LONG_BEFORE = 90
# Add the next video to the stream this long before the current one ends (mixing them
# takes a few seconds), or end the stream if it is not ready by then.
JOIN_BEFORE = 45
JOIN_LIMIT = 12
# If the video that was asked for is not ready this long before the end, the next one
# is played meanwhile.
FILL_BEFORE = 22
# Skipping a segment that ends this close to the end of the video ends it.
END_MARGIN = 3
# Seconds left of a song for its lyrics to matter less than having the next one.
SWAP_FIRST = 45
# After losing the connection, a video that ends this far from its end was cut.
UNFINISHED = 10
# Without news from the device this long after the end, take it as ended.
OVERDUE = 15
# After skipping a segment, "previous" shows it for this long.
SHOW_SKIPPED = 15


def _tidy_auto(srt):
    """Automatic captions, ready for the device."""
    return lyrics.write_vtt(captions.pair_lines(parse_subtitles(srt)))


class Prepared(threading.Thread):
    """Gets a video ready to be cast, in the background."""

    def __init__(self, get_entry, cast_info, ytdl_options, sb_actions, used_ports=(),
                 lyrics_mode=None, base=None):  # fmt: skip
        """`lyrics_mode`: how to show the lyrics (see captions.py), or None not to
        look for them. `base`: the same video already prepared, in another mode."""
        super().__init__(daemon=True)
        self.entry = None
        self.stream = None
        self.port = None
        self.tracks = []
        self.lyrics = None
        # Of the lyrics, as they are shown now (see captions.get_delay).
        self.delay = 0.0
        # Whether it is a song, and it has a video: None if not known.
        self.is_song = self.has_video = None
        self.lyrics_failed = False
        self.full_screen = False
        # Don't wait for the lyrics to be drawn: the video, then.
        self.quick = False
        # They are being drawn, which takes long; the rest is known.
        self.drawing = False
        self._drawn = None
        self._mode = lyrics_mode
        self._base = base
        self.hq = None
        self.segments = []
        self.error = None
        self.ready = threading.Event()
        self._get_entry = get_entry
        self._cast_info = cast_info
        self._ytdl_options = ytdl_options
        self._sb_actions = sb_actions
        self._used_ports = used_ports
        self._cancelled = False
        self._lock = threading.Lock()

    def run(self):
        try:
            self.entry = self._get_entry()
            if self.entry is not None and not self._cancelled:
                self._prepare()
        except Exception as e:
            self.error = str(e) or type(e).__name__
        self.ready.set()
        if self.hq and not self.error:
            self.hq.wait_for_ffmpeg()

    def _prepare(self):
        base = self._base
        if base:
            self.stream, self.segments = base.stream, base.segments
            self.lyrics, self.is_song = base.lyrics, base.is_song
            self.lyrics_failed = base.lyrics_failed
            self.has_video = base.has_video
        else:
            self.stream = StreamInfo(
                self.entry.url,
                cast_info=self._cast_info,
                ytdl_options=self._ytdl_options,
            )
            self.is_song = lyrics.is_song(self.stream.info or {})
        if not self.stream.local_ip:
            raise CattUserError("Local IP-address could not be determined")
        self.port = self.stream.port
        while self.port in self._used_ports:
            # Another video of the queue is being served there.
            self.port = random.randrange(45000, 47000)
        if not base and self._sb_actions and self.stream.video_id:
            try:
                self.segments = sponsorblock.fetch_segments(
                    self.stream.video_id, self._sb_actions
                )
            except requests.RequestException:
                pass
        formats = self.stream.hq_formats
        if formats and not self._cancelled:
            if not base and self._mode:
                self._find_lyrics()
            self.delay = captions.get_delay(self.stream.video_id)
            hq = self._start_stream(formats)
            with self._lock:
                if self._cancelled:
                    hq.stop()
                else:
                    self.hq = hq

    def _find_lyrics(self):
        info = self.stream.info
        if not self.is_song:
            return
        cuts = [
            (seg.start, seg.end)
            for seg in self.segments
            if "music_offtopic" in seg.categories
        ]
        # It takes a while: its video can be played meanwhile.
        self.drawing = not self._cancelled
        try:
            try:
                self.lyrics = lyrics.find(info, self.stream.duration, cuts)
            except Exception:
                # They are an extra: the video must play anyway. A database that is
                # down or answers something unexpected is not worth a failure.
                self.lyrics_failed = True
            if not (self.lyrics and self.lyrics.synced):
                self.lyrics = self._subtitles_as_lyrics() or self.lyrics
            if self.lyrics:
                self.has_video = lyrics.has_video(info)
        except Exception:
            self.lyrics = None
            self.lyrics_failed = True
        finally:
            self.drawing = False

    def _subtitles_as_lyrics(self):
        """The proper subtitles in the language of the song: not a translation, nor
        what YouTube understood."""
        tracks = (self.stream.media_info or {}).get("tracks", ())
        original = self.stream.original_language
        for track in tracks:
            if track["trackContentType"] == "text/vtt" and (
                track["language"].split("-")[0] == original
                or (not original and len(tracks) == 1)
            ):
                try:
                    resp = requests.get(track["trackContentId"], timeout=10)
                    resp.raise_for_status()
                except requests.RequestException:
                    return None
                resp.encoding = "utf-8"
                return lyrics.from_subtitles(
                    parse_subtitles(resp.text), self.stream.info
                )
        return None

    def wants_full_screen(self, mode):
        """Whether the lyrics replace the video in this mode."""
        if not self.lyrics:
            return False
        if mode == "karaoke":
            return True
        return not self.has_video and captions.with_lyrics(mode, False) == "auto"

    def _start_stream(self, formats):
        stream = self.stream
        if self.wants_full_screen(self._mode) and not self.quick:
            video, audio = formats
            hq = lyrics.LyricsStream(
                self.lyrics.delayed(self.delay, stream.duration),
                stream.info,
                audio,
                stream.local_ip,
                self.port,
                square=video.get("width") == video.get("height"),
            )
            with self._lock:
                self._drawn = hq
                self.drawing = not self._cancelled
            try:
                if self._cancelled:
                    raise FormatError("cancelled")
                hq.start()
                self.full_screen = True
                return hq
            except (FormatError, OSError) as e:
                hq.stop()
                if self._base or self._cancelled:
                    raise
                echo_warning("Could not show the lyrics: {}".format(e))
        hq = HQStream(
            *formats, stream.local_ip, self.port, duration=stream.duration,
            level=self.is_song,
        )  # fmt: skip
        hq.start()
        self._add_tracks(hq)
        return hq

    def adopt_lyrics(self, other):
        """Take those that another one with the same video has found."""
        self.lyrics, self.has_video = other.lyrics, other.has_video
        self.lyrics_failed = other.lyrics_failed
        self._base = None
        if self.hq and not self.full_screen and not self.has_lyrics_track:
            self._add_lyrics(self.hq)

    def _add_tracks(self, hq):
        for track in (self.stream.media_info or {}).get("tracks", ()):
            track = {**track, "name": captions.track_name(track["name"])}
            if track["trackContentType"] == "text/vtt":
                track["trackContentId"] = hq.add_download(
                    "subs{}.vtt".format(track["trackId"]), track["trackContentId"]
                )
            self.tracks.append(track)
        for track in self.stream.auto_tracks:
            url = hq.add_download(
                "subs{}.vtt".format(track["trackId"]),
                track["trackContentId"],
                _tidy_auto,
            )
            self.tracks.append({**track, "trackContentId": url})
        self._add_lyrics(hq)

    def _add_lyrics(self, hq):
        if self.lyrics and self.lyrics.synced:
            url = self._write_lyrics(hq)
            self.tracks.append(
                captions.text_track(captions.LYRICS_TRACK, url, "Lyrics")
            )

    def _write_lyrics(self, hq):
        delayed = self.lyrics.delayed(self.delay, self.stream.duration)
        return hq.add_file("lyrics.vtt", lyrics.to_vtt(delayed))

    def set_delay(self, seconds):
        """Of the lyrics track: those already drawn can't be changed."""
        self.delay = seconds
        if self.has_lyrics_track:
            self._write_lyrics(self.hq)

    @property
    def lyrics_kind(self):
        if not self.is_song or not self._mode:
            return None
        if self.lyrics:
            return self.lyrics.kind
        if self.quick and self._base and not self._base.ready.is_set():
            return "searching"
        return "failed" if self.lyrics_failed else "none"

    @property
    def has_lyrics_track(self):
        return any(t["trackId"] == captions.LYRICS_TRACK for t in self.tracks)

    @property
    def media_info(self):
        if not self.hq:
            return self.stream.media_info or {}
        if not self.tracks:
            return HLS_MEDIA_INFO
        return {
            **HLS_MEDIA_INFO,
            "tracks": self.tracks,
            "textTrackStyle": captions.TEXT_STYLE,
        }

    @property
    def stopped(self):
        return self._cancelled

    @property
    def complete(self):
        """Nothing left to download (so it doesn't compete with the next one)."""
        return self.ready.is_set() and (not self.hq or self.hq.finished_remuxing)

    def stop(self):
        with self._lock:
            self._cancelled = True
            if self.hq:
                self.hq.stop()
            elif self._drawn:
                self._drawn.cancel()


class _LoadListener:
    """Notices when the device can't load a video."""

    def __init__(self):
        self.failed = threading.Event()

    def new_media_status(self, status):
        pass

    def load_media_failed(self, queue_item_id, error_code):
        self.failed.set()


class QueuePlayer:
    """Casts the videos of a queue until it ends, is stopped or replaced.

    `superseded` says if a newer catt is taking over the device, and since when
    (a monotonic time or None); `on_playing(stream)` is called for each video.
    """

    def __init__(self, cst, cast_info, queue, superseded, supersede_grace,
                 on_playing=None, ytdl_options=None, sb_actions=None, seek_to=None,
                 resume=False, show_lyrics=False, crossfade=0, played=0):  # fmt: skip
        # The videos are joined, so that there is no gap between them.
        self.cst = cst = JoinedCast(cst, crossfade)
        self.queue = queue
        self._cast_info = cast_info
        self._superseded = superseded
        self._supersede_grace = supersede_grace
        self._on_playing = on_playing
        self._ytdl_options = ytdl_options
        self._sb_actions = sb_actions
        self._seek_to = seek_to
        self._resume = resume
        # To resume it later with the same order.
        self._queue_id = "{:.3f}".format(time.time())
        self._saved_version = None
        # In seconds; not 0 if it is an older queue that goes on.
        self._played = played
        self._show_lyrics = show_lyrics
        self._mode = captions.get_mode() if show_lyrics else None
        self._captions = captions.Captions(cst)
        # The current video being prepared again, for another lyrics mode.
        self._swap = None
        self._swap_position = None
        self._swap_given = False
        # A video that the device already had when the mode changed.
        # The delay of the lyrics that is wanted, and since when; and the last one
        # that was applied by drawing them again, with its video.
        self._delay = None, 0
        self._delayed = None
        self._outdated = None
        self._listener = _LoadListener()
        cst.add_media_listener(self._listener)
        self._mpris = None
        self._preload = None
        self._preload_failures = 0
        self._playing = None
        # The one that was asked for, while it gets ready; and once it is being mixed
        # with the one that plays.
        self._wish = None
        self._hurried = None
        # The previous video, kept to go back to it at once.
        self._behind = None
        self._skipper = None
        self._command = None
        self._target = None
        # Whether the current video is not on the device yet.
        self.loading = True
        self._wake = threading.Event()

    # --- commands, from other threads (MPRIS) ---

    @property
    def has_next(self):
        return self.queue.has_next

    def request(self, command):
        """ "next" or "previous"."""
        self._command = command
        self._wake.set()

    def jump(self, entry):
        """Go to any video of the queue."""
        self._target = entry
        self.request("jump")

    @property
    def playing(self):
        """The video on the device (its Prepared), or None."""
        return None if self.loading else self._playing

    @property
    def subtitles(self):
        """The tracks of the current video, the one shown and which is the lyrics."""
        info = self._captions.info if self.playing else {}
        tracks = info.get("tracks", [])
        ids = [t["id"] for t in tracks]
        shown = next((i for i in info.get("active", []) if i in ids), None)
        return tracks, shown, info.get("lyrics_track")

    def show_subtitle(self, track_id):
        """Show one, or None. The lyrics stay for the next songs."""
        if track_id is not None and track_id == self.subtitles[2]:
            captions.set_mode(captions.with_lyrics(captions.get_mode(), True))
            return True
        if captions.is_under(captions.get_mode()):
            captions.set_mode(captions.with_lyrics(captions.get_mode(), False))
            # Until it is applied: it would hide the new ones along with the lyrics.
            time.sleep(MODE_WAIT)
        return self._captions.choose(track_id)

    def _seek(self, position):
        try:
            self.cst.seek(position)
        except CastError as e:
            # The queue goes on.
            echo_warning(str(e))

    def skip_segment(self, seg):
        if self._ends_video(seg):
            self.request("next")
        else:
            self.cst.seek(seg.end)

    # --- playback ---

    def run(self):
        current = self._prepare(lambda: self.queue.current)
        failures = 0
        first = True
        content_id = None
        try:
            while True:
                outcome = self._play(current, first)
                if outcome == "quick":
                    # The one with the lyrics takes over once it is ready.
                    self._drop_swap()
                    self._swap = current
                    entry = self.queue.current
                    current = self._prepare(lambda: entry, current, quick=True)
                    continue
                content_id = current.stream and self._url(current)
                if outcome == "failed":
                    failures += 1
                    if failures >= MAX_FAILURES or not self.queue.has_next:
                        raise CastError(current.error or "Playback has failed")
                    echo_warning(
                        "Skipping {}: {}".format(
                            self.queue.current.title or self.queue.current.video_id,
                            current.error or "the device could not play it",
                        )
                    )
                elif outcome == "stopped":
                    return
                else:
                    failures = 0
                first = False
                if outcome == "swap":
                    current, self._swap = self._swap, None
                    continue
                if outcome == "again":
                    # The app may have been closed.
                    self.cst.prep_app()
                    if current.stopped:
                        entry = self.queue.current
                        current = self._prepare(lambda: entry)
                    continue
                current = self._move(outcome)
                if current is None:
                    return
        except BaseException:
            # The stream dies with this process: don't leave the TV stuck on it.
            try:
                status = self.cst.media_status
                if content_id is None and self._playing:
                    content_id = self._url(self._playing)
                if content_id and status.content_id == content_id:
                    self.cst.kill()
            except Exception:
                pass
            raise
        finally:
            if self._mpris:
                self._mpris.stop()
            self._captions.clear()
            for prepared in {*self._streams, current} - {None}:
                prepared.stop()
            self.cst.close()

    @property
    def _streams(self):
        streams = (
            self._playing, self._preload, self._behind, self._swap, self._wish,
            self._hurried,
        )  # fmt: skip
        return [p for p in streams if p]

    def _keep(self, old):
        """Keep the video that was playing if it is next to the current one."""
        if old.hq and (old.stream.duration or 0) <= LONG_VIDEO:
            if old.entry is self.queue.upcoming and not self._preload:
                self._preload = old
                return
            if old.entry is self.queue.preceding:
                self._behind, old = old, self._behind
        if old:
            old.stop()

    def _prepare(self, get_entry, base=None, quick=False):
        ports = {p.port for p in self._streams if p.port}
        prepared = Prepared(
            get_entry, self._cast_info, self._ytdl_options, self._sb_actions, ports,
            self._mode, base,
        )  # fmt: skip
        prepared.quick = quick
        prepared.start()
        return prepared

    def _prepare_entry(self, entry):
        prepared = self._prepare(lambda: entry)
        # Known before it starts.
        prepared.entry = entry
        return prepared

    def _drop_wish(self):
        wish, self._wish = self._wish, None
        if wish:
            wish.stop()

    def _move_to(self, prepared):
        """To one that was asked for."""
        entry = prepared.entry
        if not self.queue.jump(entry):
            # It has been removed, but the device already had it.
            self.queue.add([entry], following=True)
            self.queue.jump(entry)
        for name, near in (
            ("_preload", self.queue.upcoming),
            ("_behind", self.queue.preceding),
        ):
            kept = getattr(self, name)
            if kept and (kept.entry is None or kept.entry is not near):
                kept.stop()
                setattr(self, name, None)
        return prepared

    def _move(self, outcome):
        """The next (or previous) video, being prepared; None at the end."""
        self._preload_failures = 0
        if outcome == "next" and self._wish:
            outcome = "wish"
        coming = None
        if outcome == "hurried":
            coming, self._hurried = self._hurried, None
        elif outcome == "wish":
            coming, self._wish = self._wish, None
        elif outcome in ("previous", "jump"):
            self._drop_wish()
        if self._hurried:
            self._hurried.stop()
            self._hurried = None
        if coming:
            return self._move_to(coming)
        preload, self._preload = self._preload, None
        target, self._target = self._target, None
        if outcome == "jump":
            if target is self.queue.upcoming or not self.queue.jump(target):
                outcome = "next"
        if outcome in ("previous", "jump"):
            if preload:
                preload.stop()
            if outcome == "previous":
                self.queue.back()
            behind, self._behind = self._behind, None
            if behind and behind.entry is self.queue.current:
                return behind
            if behind:
                behind.stop()
        else:
            if not self.queue.advance():
                click.echo("End of the queue.")
                return None
            if preload:
                # Its entry is known at once: the queue already has it.
                while preload.entry is None and not preload.ready.wait(0.05):
                    pass
                if preload.entry is self.queue.current:
                    return preload
                preload.stop()
        return self._prepare(lambda: self.queue.current)

    @staticmethod
    def _url(prepared):
        return prepared.hq.url if prepared.hq else prepared.stream.video_url

    def _interrupted(self, first):
        """Why to stop waiting for a video to be ready, or None."""
        if self._superseded():
            return "stopped"
        if not first and not self.cst.app_active:
            # Stopped from the TV, a phone, `catt stop`...
            return "stopped"
        if self._command == "previous" and not self.queue.has_previous:
            self._command = None
        if self._command:
            command, self._command = self._command, None
            return command
        return None

    def _play(self, prepared, first):
        """Cast a video and follow it. Returns how it ended: "finished", "next",
        "previous", "jump", "wish" or "hurried" (go to that one), "swap" (its other
        version), "again" (load it where it was), "failed", "stopped"
        (don't go on) or "quick" (it didn't start: better play its video while the
        lyrics are drawn)."""
        entry = self.queue.current
        if not self._target:
            self._command = None
        swapped_at, self._swap_position = self._swap_position, None
        first = first and swapped_at is None
        self.loading = swapped_at is None
        if self._mpris:
            self._mpris.set_media(None, title=entry.title, duration=entry.duration)
        while not prepared.ready.wait(POLL_INTERVAL):
            reason = self._interrupted(first)
            if reason:
                prepared.stop()
                return reason
            if prepared.drawing and not prepared.ready.is_set():
                self._swap_position = swapped_at
                return "quick"
        if prepared.error:
            return "failed"
        stream, hq = prepared.stream, prepared.hq
        if hq:
            if first:
                click.echo("Remuxing {} with ffmpeg...".format(hq.description))
            try:
                on_progress = echo_progress if first else None
                if not hq.wait_until_remuxed(FULL_REMUX_WAIT, on_progress) and first:
                    echo_warning(
                        "Remuxing is taking long, starting playback early: seeking "
                        "will be limited to the part ready so far"
                    )
            except CattUserError as e:
                prepared.error = str(e)
                return "failed"
        if swapped_at is None:
            for seg in prepared.segments:
                # It may have been played before.
                seg.skipped = False
        self.queue.describe(entry, stream.video_title, stream.uploader, stream.duration)
        content_id = self._url(prepared)
        key = resume_key(stream, entry.url)

        position = self._start_position(prepared, key) if first else swapped_at
        if position is None:
            position = self._after_intro(prepared)

        if swapped_at is None:
            if len(self.queue.entries) > 1:
                description = ": " + hq.description if hq else ""
                click.echo("Queue {}{}.".format(self.queue.position, description))
            echo_thumbnail(stream.video_thumbnail)
            click.echo(
                'Playing "{}" on "{}"...'.format(stream.video_title, self.cst.cc_name)
            )
        self._listener.failed.clear()
        loaded = self.cst.load(
            prepared,
            position,
            join=self._can_join(prepared, alone=True),
            title=stream.video_title,
            content_type=HLS_CONTENT_TYPE if hq else stream.guessed_content_type,
            thumb=stream.video_thumbnail,
            stream_type="BUFFERED" if hq else stream.stream_type,
            media_info=prepared.media_info,
        )
        self._swap_given = False
        old, self._playing = self._playing, prepared
        try:
            outcome = self._wait_until_playing(content_id)
        finally:
            # Only now: the device was playing it until this one loaded.
            if old and old is not prepared:
                self._keep(old)
        if outcome:
            return outcome
        self.loading = False
        if swapped_at is None:
            echo_started()
        if self._on_playing and swapped_at is None:
            self._on_playing(stream)
        lyrics_track = self._show_captions(prepared, content_id)
        if loaded:
            self._captions.settle(
                lyrics_track if captions.is_under(self._mode) else None
            )
        elif captions.is_under(self._mode):
            # The subtitles chosen for the previous video are kept.
            self._captions.show_lyrics(True)
        self._skipper = (
            sponsorblock.Skipper(prepared.segments) if prepared.segments else None
        )
        self._show(prepared, content_id)
        while True:
            outcome = self._follow(prepared, content_id, key, position)
            if outcome == "asleep":
                outcome = self._sleep(prepared, content_id)
            if outcome != "awake":
                return outcome
            position = self._swap_position
            self._swap_position = None

    def _show_captions(self, prepared, content_id):
        tracks, lyrics_track = self.cst.tracks_of(prepared)
        if not prepared.has_lyrics_track:
            lyrics_track = None
        self._captions.show(
            content_id,
            tracks,
            prepared.lyrics_kind,
            prepared.full_screen,
            lyrics_track=lyrics_track,
            video_id=prepared.stream.video_id,
        )
        return lyrics_track

    def _start_position(self, prepared, key):
        """Where to start the first video, if anywhere but the beginning."""
        if self._seek_to is not None:
            return self._seek_to
        start = prepared.stream.start_time
        if start:
            click.echo("Starting at {} (from the link).".format(human_time(int(start))))
            return start
        saved = resume_store.get_position(key) if self._resume else None
        if saved:
            click.echo("Resuming at {}.".format(human_time(int(saved))))
        return saved or None

    @staticmethod
    def _after_intro(prepared):
        """Start after a segment to skip, rather than seeking once it plays."""
        for seg in prepared.segments:
            if seg.action == "auto" and seg.start < 1:
                seg.skipped = True
                return seg.end
        return 0

    def _show(self, prepared, content_id):
        stream = prepared.stream
        media = dict(
            title=stream.video_title,
            url=self.queue.current.queue_url,
            artist=stream.uploader,
            art_url=stream.video_thumbnail,
            duration=stream.duration,
            skipper=self._skipper,
        )
        if self._mpris:
            self._mpris.set_media(content_id, **media)
            return
        self._mpris = MprisBridge(
            self.cst, content_id, device_name=self.cst.cc_name, queue=self, **media
        )
        if not self._mpris.start():
            self._mpris = None

    def _wait_until_playing(self, content_id):
        """None once the video plays, or else how it ended."""
        started = time.monotonic()
        idle_since = None
        while True:
            now = time.monotonic()
            if now - started > START_TIMEOUT or self._listener.failed.is_set():
                return "failed"
            status = self.cst.media_status
            idle = False
            if status.content_id == content_id:
                if status.player_state in ("PLAYING", "PAUSED"):
                    return None
                # While loading, it may still say why the previous video ended
                # (FINISHED, or INTERRUPTED by this one).
                idle = status.player_state == "IDLE" and status.idle_reason in (
                    "CANCELLED",
                    "ERROR",
                )
            idle_since = (idle_since or now) if idle else None
            if idle_since and now - idle_since > IDLE_GRACE:
                return "failed" if status.idle_reason == "ERROR" else "stopped"
            # The app may take a moment to report itself after being launched.
            if self._superseded() or (now - started > 5 and not self.cst.app_active):
                return "stopped"
            time.sleep(0.1)

    def _ends_video(self, seg):
        duration = self._playing and self._playing.stream.duration
        return bool(duration) and seg.end >= duration - END_MARGIN

    def _follow(self, prepared, content_id, key, position):
        entry, stream = self.queue.current, prepared.stream
        duration = stream.duration
        last_save = seeked_at = float("-inf")
        last_check = time.monotonic()

        def save():
            following = self.queue.upcoming
            if following and duration and position >= duration - FORGET_MARGIN:
                # This one is over, but not the queue.
                resume_store.forget(key)
                resume_store.save(
                    "youtube:" + following.video_id, following.queue_url,
                    following.title, 0, following.duration, hq=True,
                    queue=self._queue_id, played=self._played,
                )  # fmt: skip
                return
            resume_store.save(
                key, entry.queue_url, stream.video_title, position, duration, hq=True,
                queue=self._queue_id, played=self._played,
            )  # fmt: skip

        def stopped():
            save()
            if (
                paused
                and clock() - paused_since > LONG_PAUSE
                and not self.cst.other_app
                and not self._superseded()
            ):
                self._swap_position = position
                return "asleep"
            return "stopped"

        gone = 0
        paused, paused_since = False, None
        outage = Outage(self.cst)
        outcome = None
        # The last segment that was skipped, and when.
        skipped, skipped_at = None, float("-inf")
        left_out = self.cst.left_out
        try:
            while True:
                self._wake.wait(POLL_INTERVAL)
                self._wake.clear()
                self.cst.expects_change = self._swap is not None
                now = time.monotonic()
                if self._swap and self.cst.reached(self._swap):
                    self._swap_position = position
                    outcome = "swap"
                    return outcome
                status = self.cst.media_status
                state = status.player_state
                ours = status.content_id == content_id
                unfinished = not duration or position < duration - UNFINISHED
                try:
                    verdict = outage.judge(status, ours, unfinished, paused)
                except CastError:
                    if not paused:
                        raise
                    # There is no hurry.
                    save()
                    self._swap_position = position
                    return "asleep"
                if verdict == "reload":
                    click.echo(
                        "Connected again, going on from {}.".format(
                            human_time(int(position))
                        )
                    )
                    self._swap_position = position
                    return "again"
                if verdict:
                    if self._superseded():
                        save()
                        return "stopped"
                    last_check = now
                    continue
                if status.content_id and not ours:
                    # Another video was cast over ours.
                    save()
                    return "stopped"
                if ours and state == "IDLE":
                    if status.idle_reason in ("FINISHED", "ERROR"):
                        resume_store.forget(key)
                        if self._superseded():
                            return "stopped"
                        return self._after(
                            "finished" if status.idle_reason == "FINISHED" else "failed"
                        )
                    return stopped()
                # An incomplete status may come in between: insist.
                gone = 0 if ours and state != "UNKNOWN" else gone + 1
                if gone and (gone > 10 or not self.cst.app_active):
                    return stopped()
                if gone:
                    continue
                since = self._superseded()
                if since and now - since > self._supersede_grace:
                    save()
                    return "stopped"

                # After a seek, the status takes a moment to show the new position.
                if now - seeked_at > 1 and status.adjusted_current_time is not None:
                    position = status.adjusted_current_time
                duration = status.duration or duration
                if state != "PAUSED":
                    paused = False
                elif not paused:
                    paused, paused_since = True, clock()
                before, left_out = left_out, self.cst.left_out
                # Not if they come from further on.
                if left_out not in (before, None) and position < left_out.end + 5:
                    skipped, skipped_at = left_out, now
                    self._say_skipped(skipped)
                command, self._command = self._command, None
                if command == "previous" and now - skipped_at < SHOW_SKIPPED:
                    skipped.skipped = True
                    skipped_at = float("-inf")
                    self._seek(skipped.start)
                    position, seeked_at = skipped.start, now
                elif command == "previous" and (
                    position > RESTART_AFTER + self._intro_end(prepared)
                    or not self.queue.has_previous
                ):
                    self._seek(0)
                    position, seeked_at = 0, now
                elif command:
                    where = self._ask(command)
                    if where:
                        resume_store.forget(key)
                        return where
                elif self._hurried and not self.cst.has(self._hurried):
                    # It could not be mixed.
                    resume_store.forget(key)
                    return "hurried"
                if self._grant():
                    resume_store.forget(key)
                    return "wish"
                if state == "PLAYING":
                    self._played += now - last_check
                    if duration and position > duration + OVERDUE:
                        resume_store.forget(key)
                        return self._after("finished")
                    if self._skipper and now - seeked_at > 1:
                        seg = self._check_segments(position)
                        if seg and self._ends_video(seg):
                            resume_store.forget(key)
                            return self._after("finished")
                        if seg:
                            self._seek(seg.end)
                            position, seeked_at = seg.end, now
                            skipped, skipped_at = seg, now
                last_check = now
                if now - last_save >= SAVE_INTERVAL:
                    self._save_queue()
                    save()
                    last_save = now
                if not since:
                    self._preload_next(prepared, (duration or 0) - position)
                    self._join_next()
                if self._show_lyrics:
                    self._check_mode(prepared)
                    self._check_delay(prepared)
                    # Loading it while paused would resume playback.
                    if state == "PLAYING" and self._swap_ready(prepared):
                        self._swap_position = position
                        outcome = "swap"
                        return outcome
        except BaseException:
            save()
            raise
        finally:
            if outcome != "swap":
                self._drop_swap()

    def _sleep(self, prepared, content_id):
        """The device has closed the video after a long pause. Wait until somebody
        wants to go on. Returns how, or "awake" if it was still there."""
        duration = prepared.stream.duration
        self.cst.sleep(content_id, self._swap_position, duration)
        click.echo("Closed by the device after a long pause: press play to go on.")
        if (duration or 0) > LONG_VIDEO or not prepared.complete:
            # It takes memory; and its links will have expired.
            prepared.stop()
        if self._preload and not self._preload.complete:
            self._preload.stop()
            self._preload = None
        since = clock()
        self._command = None
        while True:
            self._wake.wait(POLL_INTERVAL)
            self._wake.clear()
            if (
                self._superseded()
                or self.cst.wanted == "stop"
                or self.cst.other_app
                or clock() - since > LONGEST_SLEEP
            ):
                self.cst.wake()
                return "stopped"
            status = self.cst.device_status
            if (
                status.content_id == content_id
                and status.player_state in ("PLAYING", "PAUSED")
                and not prepared.stopped
            ):
                self._swap_position = self.cst.wake()
                return "awake"
            command, self._command = self._command, None
            if not command and self.cst.wanted != "play":
                continue
            self.cst.wanted = None
            click.echo("Going on after a long pause...")
            try:
                self.cst.prep_app()
            except (CastError, PyChromecastError) as e:
                echo_warning("The device doesn't answer: {}".format(e))
                continue
            position = self.cst.wake()
            if command == "previous" and (
                position > RESTART_AFTER + self._intro_end(prepared)
                or not self.queue.has_previous
            ):
                command, position = None, 0
            if command:
                self._swap_position = None
                return command
            self._swap_position = position
            return "again"

    def _after(self, outcome):
        """Where to go when the video ends by itself."""
        if self._hurried:
            return "hurried"
        if self._wish and not (self._preload and self.cst.has(self._preload)):
            return "wish"
        return outcome

    def _ask(self, command):
        """Get the video that was asked for ready while this one goes on, to mix them
        then: loading it takes the device some 5 seconds. Asking again meanwhile loads
        it. Returns where to go now, if anywhere."""
        if command == "previous":
            return command
        if command == "next":
            waiting = self._wish or self._hurried
            entry = waiting.entry if waiting else self.queue.upcoming
        else:
            entry = self._target
        for name in "wish", "hurried":
            waiting = getattr(self, "_" + name)
            if waiting and waiting.entry is entry:
                self._target = None
                return name
        if not entry or entry is self.queue.current or not self.cst.can_change:
            return command
        self._target = None
        self._drop_wish()
        for name in "_preload", "_behind":
            near = getattr(self, name)
            if near and near.entry is entry:
                self._wish = near
                setattr(self, name, None)
                break
        else:
            self._wish = self._prepare_entry(entry)
        if self._swap and not self.cst.has(self._swap):
            self._drop_swap()
        if not self._wish.complete:
            click.echo('Getting "{}" ready...'.format(entry.title or entry.video_id))
        return None

    def _grant(self):
        """Mix the one that was asked for with this one, once it is ready. Returns
        whether it has to be loaded instead."""
        wish = self._wish
        if not wish or self._hurried:
            return False
        if self.queue.find(wish.entry.key) is None:
            self._drop_wish()
            return False
        if not wish.ready.is_set():
            return False
        if wish.error:
            following = wish.entry is self.queue.upcoming
            echo_warning(
                "Could not play {}: {}".format(
                    wish.entry.title or wish.entry.video_id, wish.error
                )
            )
            self._drop_wish()
            self._preload_failures += 1
            if following and self._preload_failures < MAX_FAILURES:
                self.queue.drop(wish.entry)
                self.request("next")
            return False
        if not wish.complete:
            return False
        if not self._can_join(wish):
            return True
        if self.cst.hurry(wish):
            self._mixing_wish()
        return False

    def _mixing_wish(self):
        self._hurried, self._wish = self._wish, None
        self.queue.give(self._hurried.entry)
        if self._swap and not self.cst.has(self._swap):
            self._drop_swap()
        click.echo("Mixing into the next one...")

    @property
    def mixing(self):
        """Whether one that was asked for is about to be heard."""
        return self._hurried is not None

    @property
    def coming(self):
        """The one that was asked for, until it is heard, or None."""
        prepared = self._wish or self._hurried
        return prepared.entry if prepared else None

    def _save_queue(self):
        version, entries = self.queue.version, list(self.queue.entries)
        if version != self._saved_version:
            self._saved_version = version
            try:
                resume_store.save_queue(
                    self._queue_id, [entry.to_dict() for entry in entries]
                )
            except OSError as e:
                echo_warning("Could not save the queue: {}".format(e))

    def _check_mode(self, prepared):
        """Apply a change of the lyrics mode while a video plays."""
        mode = captions.get_mode()
        if mode == self._mode and self._outdated is not prepared:
            return
        self._outdated = None
        self._mode = mode
        # The videos next to this one are prepared again if it affects them.
        for name in ("_preload", "_behind", "_wish"):
            near = getattr(self, name)
            if near and not (
                near.ready.is_set() and near.wants_full_screen(mode) == near.full_screen
            ):
                if self.cst.has(near):
                    # The device already has it: change it once it plays.
                    self._outdated = near
                    continue
                near.stop()
                again = name == "_wish"
                setattr(self, name, self._prepare_entry(near.entry) if again else None)
        if self._swap and self.cst.has(self._swap):
            self._outdated = self._swap
            return
        if self._hurried:
            # There is no time for this one.
            return
        self._drop_swap()
        if prepared.wants_full_screen(mode) != prepared.full_screen:
            # The other one goes on playing until this is ready.
            entry = self.queue.current
            self._swap = self._prepare(lambda: entry, prepared)
        elif not prepared.full_screen:
            self._captions.show_lyrics(captions.is_under(mode))

    def _check_delay(self, prepared):
        """Apply a change of the delay of the lyrics while a video plays."""
        if not prepared.lyrics or not prepared.lyrics.synced:
            return
        wanted = captions.get_delay(prepared.stream.video_id)
        now = time.monotonic()
        if wanted != self._delay[0]:
            self._delay = wanted, now
        if wanted == prepared.delay or now - self._delay[1] < DELAY_SETTLES:
            # Or it may still be changing.
            return
        if not prepared.full_screen:
            prepared.set_delay(wanted)
            self.cst.forget_lyrics(prepared)
            return
        if self._delayed == (prepared, wanted) or self._hurried:
            # Already on its way, or it could not be done.
            return
        if self._swap and self.cst.has(self._swap):
            return
        self._delayed = prepared, wanted
        self._drop_swap()
        entry = self.queue.current
        self._swap = self._prepare(lambda: entry, prepared)

    def _drop_swap(self):
        swap, self._swap = self._swap, None
        self._swap_given = False
        if swap:
            swap.stop()

    def _can_join(self, prepared, alone=False):
        """Whether another video can go after this one in the same stream. If it is
        `alone` there, to begin with, a long one can too: to leave sponsors out."""
        sponsored = any(seg.action == "auto" for seg in prepared.segments)
        return (
            bool(prepared.hq)
            and prepared.complete
            and prepared.hq.succeeded
            and ((prepared.stream.duration or 0) <= LONG_VIDEO or (alone and sponsored))
        )

    def _join_next(self):
        remaining = self.cst.remaining
        if remaining is None or remaining > JOIN_BEFORE:
            return
        wish, near = self._wish, self._preload
        if wish and wish.ready.is_set() and not wish.error and self._can_join(wish):
            self.cst.join(wish)
            self._mixing_wish()
            return
        if near and not (wish and remaining > FILL_BEFORE):
            if near.ready.is_set() and not near.error and near.complete:
                if self._can_join(near) and self.queue.give(near.entry):
                    self.cst.join(near)
                    return
        if remaining < JOIN_LIMIT or not (wish or self.queue.has_next):
            self.cst.finish()

    def _swap_ready(self, prepared):
        """Whether to load the other version of the current video. If possible, it is
        added to the stream instead: see `reached`."""
        swap = self._swap
        if not swap or not swap.ready.is_set():
            return False
        if swap.error:
            echo_warning("Could not change how the lyrics are shown: " + swap.error)
            swap.stop()
            self._swap = None
            return False
        if swap.full_screen == prepared.full_screen and (
            not swap.full_screen or swap.delay == prepared.delay
        ):
            if prepared.quick and swap.is_song and not prepared.has_lyrics_track:
                prepared.adopt_lyrics(swap)
                self.cst.forget_lyrics(prepared)
                self._show_captions(prepared, self._url(prepared))
                self._captions.show_lyrics(captions.is_under(self._mode))
            # Or it could not be drawn after all.
            self._drop_swap()
            return False
        if not swap.complete or self.cst.has(swap):
            return False
        if self._preload and self.cst.has(self._preload):
            # Too late: the device already has the end of this one.
            self._drop_swap()
            return False
        if not self._swap_given and self._can_join(swap):
            self._swap_given = True
            if self.cst.replace(prepared, swap):
                return False
        return True

    @staticmethod
    def _intro_end(prepared):
        first = prepared.segments[0] if prepared.segments else None
        return first.end if first and first.skipped and first.start < 1 else 0

    @staticmethod
    def _say_skipped(seg):
        span = "{} -> {}".format(human_time(int(seg.start)), human_time(int(seg.end)))
        click.echo("Skipped {} ({}).".format(seg.name, span))

    def _check_segments(self, position):
        """The segment to skip now, if any."""
        result = self._skipper.update(position)
        if not result:
            return None
        what, seg = result
        if what == "skip":
            self._say_skipped(seg)
            return seg
        span = "{} -> {}".format(human_time(int(seg.start)), human_time(int(seg.end)))
        click.echo("Segment: {} ({}), press next to skip.".format(seg.name, span))
        return None

    def _preload_next(self, prepared, remaining):
        near = self._preload
        if near and near.entry and near.entry is not self.queue.upcoming:
            # The queue has been changed.
            if not self.cst.has(near):
                near.stop()
                self._preload = None
        if self._preload:
            if self._preload.ready.is_set() and self._preload.error:
                # Look for the following one now, rather than when this ends.
                echo_warning(
                    "Skipping {}: {}".format(
                        self._preload.entry.title or self._preload.entry.video_id
                        if self._preload.entry
                        else "the next video",
                        self._preload.error,
                    )
                )
                self._preload_failures += 1
                if self._preload.entry and self._preload_failures < MAX_FAILURES:
                    self.queue.drop(self._preload.entry)
                    self._preload = None
            return
        if self._wish or self._hurried:
            # What comes next depends on it.
            return
        if self._swap and not self._swap.ready.is_set() and remaining > SWAP_FIRST:
            # One thing at a time: the lyrics of this one are being drawn.
            return
        if self._preload_failures >= MAX_FAILURES or not prepared.complete:
            return
        upcoming = self.queue.upcoming
        if (
            upcoming
            and (upcoming.duration or 0) > LONG_VIDEO
            and remaining > PRELOAD_LONG_BEFORE
        ):
            return
        if self.queue.has_next:
            self._preload = self._prepare(self.queue.peek)
