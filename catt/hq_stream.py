"""High quality casting of sites that only serve separate video/audio tracks.

YouTube (and others) only offer low resolution formats with both video and
audio muxed together; everything above 360p is split into a video-only and an
audio-only stream, which the Chromecast default receiver cannot combine.

This module remuxes (no re-encoding) the best H.264 video track and the best
AAC audio track into a local HLS stream with ffmpeg, and serves it to the
Chromecast over HTTP with the CORS headers its receiver requires:

    googlevideo --(chunked ranges)--> RangeProxy --> ffmpeg -c copy --> HLS dir --> Chromecast

The range proxy fetches the upstream file in fixed-size chunks, because
YouTube throttles single long-running requests to roughly real time speed,
while chunked requests are served at full line speed. This makes the remux
finish within seconds, so seeking works almost immediately.
"""

import ctypes
import functools
import glob
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from http.server import SimpleHTTPRequestHandler
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs
from urllib.parse import urlparse

import requests
from urllib3.exceptions import HTTPError

from . import loudness
from .error import CattUserError
from .error import FormatError

CHUNK_SIZE = 10 * 1024 * 1024
# Parallel chunk downloads per track: ~3x faster than a single connection.
PARALLEL_CHUNKS = 4
SEGMENT_SECONDS = 6
READY_SEGMENTS = 2
READY_TIMEOUT = 60
# How long to wait for the full remux before starting playback early.
# A complete playlist gives the Chromecast the real duration and free seeking;
# with a partial one it treats the stream as live and can only seek within
# what has been remuxed when playback started.
FULL_REMUX_WAIT = 90
# Seconds of progress to measure before estimating whether it will make it.
ESTIMATE_AFTER = 8
# To correct the volume, all the audio has to be downloaded first. Longer than this,
# it isn't worth the wait.
MAX_LEVELLED = 20 * 60
HLS_CONTENT_TYPE = "application/x-mpegurl"
# Tells the Chromecast receiver that the HLS segments are MPEG-TS
# with muxed audio and video.
HLS_MEDIA_INFO = {"hlsSegmentFormat": "ts", "hlsVideoSegmentFormat": "mpeg2_ts"}


def _is_https(fmt):
    return fmt.get("protocol") == "https" and fmt.get("url")


def select_formats(info, max_height=1080, max_fps=60, max_hd_fps=30):
    """Pick the best H.264 video-only and AAC audio-only formats.

    max_hd_fps caps the frame rate above 720p: regular Chromecasts decode
    1080p30 and 720p60, but fail to load 1080p60 (the Ultra handles it).

    Returns (video_format, audio_format), or None if the site does not
    offer a suitable pair (in which case regular casting should be used).
    """
    formats = info.get("formats") or []
    videos = [
        f
        for f in formats
        if _is_https(f)
        and (f.get("vcodec") or "").startswith("avc1")
        and f.get("acodec") in (None, "none")
        and (f.get("height") or 0) <= max_height
        and (f.get("fps") or 0) <= max_fps
        and ((f.get("height") or 0) <= 720 or (f.get("fps") or 0) <= max_hd_fps)
    ]
    audios = [
        f
        for f in formats
        if _is_https(f)
        and (f.get("acodec") or "").startswith("mp4a")
        and f.get("vcodec") in (None, "none")
    ]
    if not videos or not audios:
        return None

    video = max(
        videos,
        key=lambda f: (f.get("height") or 0, f.get("fps") or 0, f.get("tbr") or 0),
    )
    audio = max(
        audios,
        key=lambda f: (
            # Prefer the original language track on dubbed videos.
            f.get("language_preference") or -1,
            # Dynamic range compressed tracks sound flatter.
            "drc" not in str(f.get("format_id")),
            f.get("abr") or f.get("tbr") or 0,
        ),
    )
    return video, audio


def _die_with_parent():
    """Make ffmpeg exit if catt is killed outright (Linux only)."""
    try:
        PR_SET_PDEATHSIG = 1
        ctypes.CDLL(None).prctl(PR_SET_PDEATHSIG, 9)  # SIGKILL
    except Exception:
        pass


def main_error(text):
    """The line of ffmpeg's errors that says the cause, without URLs; or ""."""
    text = re.sub(r"\[\w+ @ \w+\] |https?://\S+", "", text)
    lines = [line.strip(" :'") for line in text.splitlines()]
    # The site's answer says more than what ffmpeg could not do then.
    causes = [
        line for line in lines if re.search("HTTP error|Server returned", line)
    ] or lines
    return next((line for line in reversed(causes) if line), "")[:200]


def kill_with_us(process, name="ffmpeg"):
    """Kill a process if catt is killed outright. _die_with_parent is not enough: an
    AppArmor profile for ffmpeg makes the kernel forget it, and a live stream would be
    downloaded forever. A shell waits for its input to close, which happens however
    catt ends. Returns it: it has to be kept, and killed once the process ends."""
    try:
        return subprocess.Popen(
            [
                "sh", "-c",
                # Not another process that got its number after it ended.
                'read -r _; [ "$(cat "/proc/$1/comm" 2>/dev/null)" = "$2" ] '
                '&& kill -9 "$1"',
                "sh", str(process.pid), name,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            # Ctrl+C is for catt.
            start_new_session=True,
        )  # fmt: skip
    except OSError:
        return None


def _remove_stale_dirs():
    """Remove remux dirs left behind by catt processes that were killed."""
    for path in glob.glob(os.path.join(tempfile.gettempdir(), "catt-hq-*")):
        try:
            with open(os.path.join(path, "catt.pid")) as f:
                os.kill(int(f.read()), 0)
        except ProcessLookupError:
            shutil.rmtree(path, ignore_errors=True)
        except (OSError, ValueError):
            pass


def _content_length(fmt, session):
    size = fmt.get("filesize")
    if size:
        return int(size)
    clen = parse_qs(urlparse(fmt["url"]).query).get("clen")
    if clen:
        return int(clen[0])
    resp = session.head(
        fmt["url"], headers=fmt.get("http_headers"), allow_redirects=True, timeout=30
    )
    resp.raise_for_status()
    return int(resp.headers["Content-Length"])


def _uses_range_param(url):
    # YouTube's media servers take the byte range as a query parameter, which
    # they serve faster than a Range header. Anything else gets a standard
    # Range header: other servers would ignore the parameter and send the
    # whole file for every chunk.
    host = urlparse(url).hostname or ""
    return host == "googlevideo.com" or host.endswith(".googlevideo.com")


def _ranged_request(url, headers, start, end):
    """URL and headers to fetch bytes start..end (inclusive) of url."""
    if _uses_range_param(url):
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}range={start}-{end}", headers
    return url, {**(headers or {}), "Range": f"bytes={start}-{end}"}


class _RangeProxyHandler(BaseHTTPRequestHandler):
    """Serves the upstream tracks to ffmpeg, fetching them in chunks."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        track = self.server.tracks.get(self.path.strip("/"))
        if track is None:
            self.send_error(404)
            return
        url, headers, size = track
        start, end = 0, size - 1
        range_header = self.headers.get("Range")
        if range_header and range_header.startswith("bytes="):
            first, _, last = range_header[6:].partition("-")
            start = int(first or 0)
            end = min(int(last), size - 1) if last else size - 1
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()

        def fetch(chunk):
            chunk_url, chunk_headers = _ranged_request(url, headers, *chunk)
            resp = self.server.session.get(chunk_url, headers=chunk_headers, timeout=60)
            resp.raise_for_status()
            data = resp.content
            if len(data) != chunk[1] - chunk[0] + 1:
                # The server ignored the range: stitching would corrupt the file.
                raise requests.RequestException(
                    "upstream server does not support byte ranges "
                    f"(asked for {chunk[1] - chunk[0] + 1} bytes, got {len(data)})"
                )
            return data

        chunks = [
            (pos, min(pos + CHUNK_SIZE - 1, end))
            for pos in range(start, end + 1, CHUNK_SIZE)
        ]
        pool = ThreadPoolExecutor(PARALLEL_CHUNKS)
        try:
            # Keep a bounded window of chunks downloading ahead of the one being
            # written, and write them out in order.
            pending = [pool.submit(fetch, c) for c in chunks[:PARALLEL_CHUNKS]]
            for nxt in chunks[PARALLEL_CHUNKS:] + [None] * PARALLEL_CHUNKS:
                if not pending:
                    break
                data = pending.pop(0).result()
                if nxt:
                    pending.append(pool.submit(fetch, nxt))
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            # ffmpeg closed the connection (e.g. it seeked elsewhere).
            pass
        except requests.RequestException as e:
            self.server.upstream_error = str(e)
            self.close_connection = True
        finally:
            pool.shutdown(wait=False, cancel_futures=True)


class _HLSFileHandler(SimpleHTTPRequestHandler):
    """Serves the generated HLS files to the Chromecast, with CORS."""

    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".m3u8": HLS_CONTENT_TYPE,
        ".ts": "video/mp2t",
        ".vtt": "text/vtt",
    }

    def log_message(self, *args):
        pass

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        # Subtitles may still be on their way: files appear once complete.
        get_ready = self.server.on_request.get(self.path.strip("/"))
        if get_ready:
            get_ready()
        super().do_GET()

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass


class HQStream:
    """Remuxes a video/audio format pair into HLS and serves it on the LAN."""

    # Whether it has no end: then it can't be waited for.
    live = False

    def __init__(self, video_format, audio_format, local_ip, port, duration=None,
                 level=False):  # fmt: skip
        """`level`: make it as loud as the others (see loudness.py)."""
        if not shutil.which("ffmpeg"):
            raise CattUserError("High quality casting requires ffmpeg to be installed")
        self.video_format = video_format
        self.audio_format = audio_format
        self.local_ip = local_ip
        self.port = port
        self.duration = duration
        self.level = level and bool(duration) and duration <= MAX_LEVELLED
        self._dir = None
        self._servers = []
        self._ffmpeg = None
        self._watcher = None
        self._stderr = None
        self._proxy = None
        # Functions that get a file ready before it is served, by its name.
        self._on_request = {}

    def add_file(self, name, text):
        """Serve a text file next to the stream (once started). Returns its URL."""
        path = os.path.join(self._dir, name)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(path + ".tmp", path)
        return f"http://{self.local_ip}:{self.port}/{name}"

    def add_download(self, name, url, convert=None):
        """Like add_file, with a remote file: downloaded when it is asked for (it
        may lack the CORS headers the receiver requires). `convert`: what to do
        with its text."""
        lock = threading.Lock()

        def download():
            with lock:
                if not self._dir or os.path.exists(os.path.join(self._dir, name)):
                    return
                try:
                    resp = requests.get(url, timeout=20)
                    resp.raise_for_status()
                    resp.encoding = "utf-8"
                    self.add_file(name, convert(resp.text) if convert else resp.text)
                except (requests.RequestException, OSError):
                    # It is answered with a 404.
                    pass

        self._on_request[name] = download
        return f"http://{self.local_ip}:{self.port}/{name}"

    @property
    def url(self):
        return f"http://{self.local_ip}:{self.port}/index.m3u8"

    @property
    def folder(self):
        """Where its files are, while it is running."""
        if not self._dir:
            raise FormatError("the stream is stopped")
        return self._dir

    @property
    def description(self):
        v, a = self.video_format, self.audio_format
        return "{}x{} H.264 + {} kbps AAC".format(
            v.get("width"), v.get("height"), int(a.get("abr") or a.get("tbr") or 0)
        )

    def wait_for_ffmpeg(self):
        """Block until ffmpeg ends. It is killed when the thread that started it
        does (see _die_with_parent), so a short-lived thread must wait here."""
        if self._ffmpeg:
            self._ffmpeg.wait()

    @property
    def finished_remuxing(self):
        return self._ffmpeg is not None and self._ffmpeg.poll() is not None

    @property
    def succeeded(self):
        return self._ffmpeg is not None and self._ffmpeg.poll() == 0

    @property
    def problem(self):
        """Why the stream was cut before its end, or None if it wasn't."""
        if not self.finished_remuxing:
            return None
        failed = not self.succeeded
        if not failed and not self.live:
            # ffmpeg skips what it can't download, and says that it went well.
            failed = bool(self.duration) and self._served() < self.duration * 0.9
        if not failed and not self.live:
            return None
        cause = main_error(self._ffmpeg_error())
        return "the video was cut" + (": " + cause if cause else "")

    def _served(self):
        """Seconds of video in the playlist."""
        try:
            with open(os.path.join(self._dir, "index.m3u8")) as f:
                return sum(map(float, re.findall(r"#EXTINF:([\d.]+)", f.read())))
        except (OSError, TypeError):
            return 0

    def _serve(self, server):
        self._servers.append(server)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server.server_address[1]

    def _wait_until_available(self):
        # YouTube hands out media URLs that only become valid a few seconds
        # after extraction (requests before then are answered with 403).
        available_at = max(
            f.get("available_at") or 0
            for f in (self.video_format, self.audio_format)
            if f
        )
        time.sleep(max(0, available_at - time.time()))

    def _proxy_inputs(self, *tracks):
        """ffmpeg inputs for the video and/or audio tracks, through a RangeProxy."""
        session = requests.Session()
        proxy = ThreadingHTTPServer(("127.0.0.1", 0), _RangeProxyHandler)
        proxy.daemon_threads = True
        proxy.session = session
        proxy.upstream_error = None
        formats = {"video": self.video_format, "audio": self.audio_format}
        proxy.tracks = {
            name: (fmt["url"], fmt.get("http_headers"), _content_length(fmt, session))
            for name, fmt in formats.items()
            if name in tracks
        }
        self._proxy = proxy
        port = self._serve(proxy)
        return [
            arg for name in tracks for arg in ("-i", f"http://127.0.0.1:{port}/{name}")
        ]

    def _download_audio(self, url):
        """The audio track in a file, or None if it fails."""
        path = os.path.join(self._dir, "audio")
        try:
            with requests.get(url, stream=True, timeout=60) as resp:
                with open(path, "wb") as f:
                    shutil.copyfileobj(resp.raw, f, 1024 * 1024)
                size = int(resp.headers["Content-Length"])
        except (requests.RequestException, HTTPError, OSError):
            return None
        return path if os.path.getsize(path) == size else None

    def _codec_args(self, inputs):
        """How to encode the tracks: the video as it is, and the audio too unless its
        volume is corrected. Its input (the last one) is replaced by a file then."""
        audio = ["-c:a", "copy"]
        path = self._download_audio(inputs[-1]) if self.level else None
        if path:
            inputs[-1] = path
            audio = loudness.codec_args(path)
        return ["-c:v", "copy", *audio]

    def _ffmpeg_args(self):
        """ffmpeg input, mapping and codec arguments (before the HLS output)."""
        inputs = self._proxy_inputs("video", "audio")
        codecs = self._codec_args(inputs)
        return [
            *inputs, "-map", "0:v:0", "-map", "1:a:0", *codecs,
            # Repeat SPS/PPS on every keyframe: YouTube streams also use non-IDR
            # keyframes, and segments starting on one would otherwise lack them,
            # so the Chromecast stalls forever when seeking (or skipping) there.
            "-bsf:v", "h264_mp4toannexb,dump_extra=freq=keyframe",
        ]  # fmt: skip

    def _hls_args(self):
        """How much of the stream is kept: all of it."""
        return ["-hls_playlist_type", "event"]

    def _ffmpeg_error(self):
        self._stderr.seek(0)
        err = self._stderr.read().decode(errors="replace").strip()
        if self._proxy and self._proxy.upstream_error:
            err = "upstream request failed: " + self._proxy.upstream_error
        return err[-2000:]

    def start(self):
        self._wait_until_available()

        _remove_stale_dirs()
        self._dir = tempfile.mkdtemp(prefix="catt-hq-")
        with open(os.path.join(self._dir, "catt.pid"), "w") as f:
            f.write(str(os.getpid()))

        files = ThreadingHTTPServer(
            (self.local_ip, self.port),
            functools.partial(_HLSFileHandler, directory=self._dir),
        )
        files.daemon_threads = True
        files.on_request = self._on_request
        self._serve(files)

        playlist = os.path.join(self._dir, "index.m3u8")
        # The playlist is an EVENT playlist while ffmpeg is still remuxing;
        # ffmpeg appends #EXT-X-ENDLIST when done, turning it into a full VOD.
        cmd = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            *self._ffmpeg_args(),
            "-f", "hls",
            "-hls_time", str(SEGMENT_SECONDS),
            *self._hls_args(),
            "-hls_segment_filename", os.path.join(self._dir, "s%05d.ts"),
            playlist,
        ]  # fmt: skip
        # A file rather than a pipe: a long conversion could fill the pipe with
        # warnings and block ffmpeg.
        self._stderr = tempfile.TemporaryFile()
        self._ffmpeg = subprocess.Popen(
            cmd, stderr=self._stderr, preexec_fn=_die_with_parent
        )
        self._watcher = kill_with_us(self._ffmpeg)

        deadline = time.monotonic() + READY_TIMEOUT
        while time.monotonic() < deadline:
            if self._ffmpeg.poll() not in (None, 0):
                err = self._ffmpeg_error()
                self.stop()
                raise FormatError("ffmpeg failed to remux the stream: " + err)
            if (
                self._segment_count(playlist) >= READY_SEGMENTS
                or self.finished_remuxing
            ):
                return
            time.sleep(0.25)
        self.stop()
        raise FormatError("Timed out waiting for the high quality stream to start")

    @property
    def progress(self):
        """Fraction of the video remuxed so far (0-1), if the duration is known."""
        if not self.duration:
            return None
        done = self._segment_count(os.path.join(self._dir, "index.m3u8"))
        return min(1.0, done * SEGMENT_SECONDS / self.duration)

    def wait_until_remuxed(self, timeout, on_progress=None):
        """Wait for ffmpeg to finish, so the playlist is a complete VOD.

        Returns True if it finished within the timeout, and False as soon as
        the progress so far shows it won't (e.g. a long video being converted),
        so playback doesn't wait for nothing.
        """
        if self.live:
            return True
        started = time.monotonic()
        deadline = started + timeout
        while self._ffmpeg.poll() is None:
            now = time.monotonic()
            if now >= deadline:
                return False
            progress = self.progress
            if progress is not None:
                if on_progress:
                    on_progress(progress)
                elapsed = now - started
                if elapsed >= ESTIMATE_AFTER and progress > 0:
                    if elapsed * (1 - progress) / progress > deadline - now:
                        return False
            time.sleep(0.5)
        if self._ffmpeg.returncode != 0:
            raise FormatError(
                "ffmpeg failed to remux the stream: " + self._ffmpeg_error()
            )
        return True

    @staticmethod
    def _segment_count(playlist):
        try:
            with open(playlist) as f:
                return f.read().count("#EXTINF")
        except FileNotFoundError:
            return 0

    def stop(self):
        if self._ffmpeg and self._ffmpeg.poll() is None:
            self._ffmpeg.terminate()
            try:
                self._ffmpeg.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._ffmpeg.kill()
        if self._watcher:
            self._watcher.kill()
            self._watcher.communicate()
            self._watcher = None
        for server in self._servers:
            server.shutdown()
            server.server_close()
        self._servers = []
        if self._dir:
            shutil.rmtree(self._dir, ignore_errors=True)
            self._dir = None
        if self._stderr:
            self._stderr.close()
            self._stderr = None
