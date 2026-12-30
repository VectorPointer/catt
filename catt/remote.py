"""A web page to control a queue from a phone in the same network.

catt serves it while it casts a queue (`--remote`). Nothing is told to, or accepted
from, who doesn't have the key: it goes in the link's fragment (which browsers don't
send) and then in a header (so other websites can't make requests in its name).
"""

import hmac
import json
import math
import os
import re
import secrets
import socket
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import requests
import yt_dlp

from . import captions
from . import resume
from . import spotify
from . import tls
from . import tunnel
from .error import CattUserError
from .playqueue import _Quiet
from .playqueue import Entry
from .playqueue import fetch_entries
from .playqueue import PlaylistLink
from .util import echo_warning

# Always the same, so that the page can be kept in the phone's home screen. Out of the
# range that the streams use.
PORT = 47800
PAGE = Path(__file__).with_name("remote.html")
MAX_BODY = 200_000
# Where a funnel of Tailscale finds the page, whatever the address in the network is.
LOOPBACK = "127.0.0.1"
REQUEST_TIMEOUT = 20
# First byte of a TLS connection.
TLS_HANDSHAKE = b"\x16"
SEARCH_RESULTS = 12
# Among which a song is chosen.
SONG_RESULTS = 5
PLACES = ("now", "next", "end", "replace")
MAX_IMPORT = 300
MAX_QUERY = 200
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; img-src https://i.ytimg.com data:; connect-src 'self'; "
        "style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    ),
}


# --- the key ---


def _key_path():
    return resume.state_dir() / "remote-key"


def get_key(renew=False):
    """The key of this computer; it is kept until it is renewed."""
    path = _key_path()
    if not renew:
        try:
            key = path.read_text().strip()
            if len(key) >= 20:
                return key
        except OSError:
            pass
    key = secrets.token_urlsafe(18)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key + "\n")
    tmp.replace(path)
    return key


def _tls_folder():
    return resume.state_dir() / "remote-tls"


def _address_path():
    return resume.state_dir() / "remote-address"


def get_address():
    """Where the page is, or was the last time if it is still ours. Or None."""
    try:
        address = _address_path().read_text().strip()
        with socket.socket() as s:
            s.bind((address, 0))
    except OSError:
        return None
    return address


def tunnel_path():
    return resume.state_dir() / "remote-tunnel"


def is_served(address, port=PORT):
    try:
        socket.create_connection((address, port), 2).close()
    except OSError:
        return False
    return True


def link(address, key=None, tunnelled=None):
    """In the local network, or through a tunnel."""
    site = tunnelled or "https://{}:{}".format(address, PORT)
    return "{}/#{}".format(site, key or get_key())


# --- finding videos ---


class RemoteError(Exception):
    """Something to tell the user: a code that the page translates."""


def _extract(url, **options):
    options = {
        "quiet": True,
        "no_warnings": True,
        "logger": _Quiet(),
        "extract_flat": True,
        "socket_timeout": 10,
        **options,
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            return ydl.extract_info(url, download=False) or {}
    except yt_dlp.utils.DownloadError:
        raise RemoteError("unavailable")


def search(text, count=SEARCH_RESULTS):
    found = _extract("ytsearch{}:{}".format(count, text[:MAX_QUERY]))
    return [
        Entry(
            e["id"], e.get("title"), e.get("duration"),
            channel=e.get("channel") or e.get("uploader"),
        )
        for e in found.get("entries") or ()
        if e.get("id") and e.get("live_status") not in ("is_live", "is_upcoming")
    ]  # fmt: skip


def from_link(url, browser=None):
    """The videos that a YouTube link points to."""
    # Links shared by the phone app.
    url = re.sub(r"/(?:shorts|live)/([\w-]{11})\??", r"/watch?v=\1&", url)
    parsed = PlaylistLink.parse(url, single=True)
    if not parsed:
        raise RemoteError("not_youtube")
    if parsed.playlist_id:
        try:
            entries = fetch_entries(parsed.playlist_id, parsed.video_id, browser)[1]
        except RuntimeError:
            entries = []
        if entries:
            return entries
        if not parsed.video_id:
            raise RemoteError("unavailable")
    try:
        info = requests.get(
            "https://www.youtube.com/oembed",
            params={"url": "https://youtu.be/" + parsed.video_id, "format": "json"},
            timeout=10,
        )
        if info.status_code in (400, 404):
            raise RemoteError("unavailable")
        # Others only mean that it can't be embedded.
        info = info.json() if info.ok else {}
    except (requests.RequestException, ValueError):
        raise RemoteError("offline")
    return [Entry(parsed.video_id, info.get("title"), channel=info.get("author_name"))]


def find_song(song):
    """The first result for a spotify.Song that lasts about the same (others are
    loops, whole albums…), or else the first one. Or None."""
    found = search(song.query, SONG_RESULTS)
    if song.duration:
        for entry in found:
            # Music videos may have an introduction.
            if entry.duration and -30 <= entry.duration - song.duration <= 120:
                return entry
    return found[0] if found else None


def _describe(entry):
    return {
        "key": entry.key,
        "id": entry.video_id,
        "title": entry.title or entry.video_id,
        "channel": entry.channel,
        "duration": entry.duration,
    }


# --- the remote ---


class Remote:
    """What the page can see and do. Each method `do_x` is an action, whose data says
    if a `guest` asks for it: somebody who comes through a tunnel."""

    def __init__(self, player, browser=None):
        self._player = player
        self._queue = player.queue
        self._cst = player.cst
        # Whose private playlists can be added, except by guests.
        self._browser = browser
        # The progress of each list being added, by number.
        self._imports = {}
        self._import_id = 0
        self._lock = threading.Lock()
        # Those of another catt's queue aren't the same.
        self._versions = secrets.token_hex(4) + "-{}"

    @property
    def _import(self):
        """The progress of all the lists that are being added, or None."""
        with self._lock:
            lists = list(self._imports.values())
        if not lists:
            return None
        return {
            "done": sum(i["done"] for i in lists),
            "total": sum(i["total"] for i in lists),
            "missing": [line for i in lists for line in i["missing"]],
            # Songs that Spotify doesn't tell without an account.
            "beyond": sum(i["beyond"] for i in lists),
        }

    def state(self, known=None):
        """`known`: the version of the queue that the page already has."""
        queue, playing = self._queue, self._player.playing
        status = self._cst.media_status if playing else None
        version = self._versions.format(queue.version)
        info = self._cst.info
        current = queue.current
        coming = self._player.coming
        tracks, shown, lyrics = self._player.subtitles
        result = {
            "device": self._cst.cc_name,
            "version": version,
            "loading": playing is None,
            "paused": bool(status) and status.player_state == "PAUSED",
            "position": (status and status.adjusted_current_time) or 0,
            "duration": (status and status.duration) or current.duration,
            "volume": info.get("volume_level"),
            "mixing": self._player.mixing,
            # The one that was asked for, until it is heard.
            "coming": coming and (coming.title or coming.video_id),
            "lyrics": captions.get_mode(),
            # Of the current one: synced, plain, none, failed or None (not a song).
            "lyrics_found": playing and playing.lyrics_kind,
            "lyrics_delay": captions.get_delay(current.video_id),
            "subtitles": [
                {"id": t["id"], "name": t["name"], "lyrics": t["id"] == lyrics}
                for t in tracks
            ],
            "subtitle": shown,
            "import": self._import,
        }
        if version != known:
            settled = queue.settled
            result["queue"] = [_describe(e) for e in list(queue.entries)]
            result["current"] = current.key
            result["settled"] = settled and settled.key
        return result

    def _entry(self, key):
        entry = self._queue.find(key)
        if not entry:
            raise RemoteError("changed")
        return entry

    def do_toggle(self, data):
        paused = self._cst.media_status.player_state == "PAUSED"
        self._cst.play() if paused else self._cst.pause()

    def do_next(self, data):
        self._player.request("next")

    def do_previous(self, data):
        self._player.request("previous")

    def do_seek(self, data):
        self._cst.seek(max(0.0, float(data["position"])))

    def do_volume(self, data):
        self._cst.volume(min(1.0, max(0.0, float(data["level"]))))

    def do_lyrics(self, data):
        if data["mode"] not in captions.MODES:
            raise ValueError("mode")
        captions.set_mode(data["mode"])

    def do_delay(self, data):
        """Of the lyrics of the current one, in seconds."""
        seconds = float(data["seconds"])
        if not math.isfinite(seconds):
            raise ValueError("seconds")
        entry = self._entry(data["key"])
        return {"delay": captions.set_delay(entry.video_id, seconds)}

    def do_subtitle(self, data):
        track = data["id"]
        if track is not None and track not in [
            t["id"] for t in self._player.subtitles[0]
        ]:
            raise RemoteError("changed")
        if not self._player.show_subtitle(track):
            raise CattUserError("no answer")

    def do_jump(self, data):
        self._player.jump(self._entry(data["key"]))

    def do_move(self, data):
        before = self._entry(data["before"]) if data.get("before") else None
        if not self._queue.move(self._entry(data["key"]), before):
            raise RemoteError("changed")

    def do_remove(self, data):
        if not self._queue.remove(self._entry(data["key"])):
            raise RemoteError("changed")

    def do_shuffle(self, data):
        self._queue.shuffle()

    def do_clear(self, data):
        self._stop_import()
        self._queue.clear()

    def do_search(self, data):
        text = str(data["text"]).strip()
        return {"results": [_describe(e) for e in search(text)] if text else []}

    def do_add(self, data):
        """`id` (with what the search said of it) or `link`; `where`: "now",
        "next", "end" or "replace" (everything after the current one)."""
        where = self._where(data)
        link = str(data.get("link") or "")
        if spotify.is_link(link):
            try:
                songs, total = spotify.fetch_songs(link)
            except spotify.SpotifyError as e:
                raise RemoteError("spotify_" + e.reason)
            if not songs:
                raise RemoteError("empty")
            if len(songs) > 1:
                count = self._start_import(songs, where, data["guest"], total)
                return {"importing": count}
            entry = find_song(songs[0])
            if not entry:
                raise RemoteError("not_found")
            entries = [entry]
        elif link:
            # A guest can't read the private playlists, not even by knowing their name
            # (those of what is liked or to be watched later have the same for all).
            entries = from_link(link, None if data["guest"] else self._browser)
        else:
            video_id = str(data["id"])
            if not re.fullmatch(r"[\w-]{11}", video_id):
                raise ValueError("id")
            entries = [
                Entry(
                    video_id, str(data.get("title") or "")[:300] or None,
                    float(data["duration"]) if data.get("duration") else None,
                    channel=str(data.get("channel") or "")[:200] or None,
                )
            ]  # fmt: skip
        for entry in entries:
            entry.guest = data["guest"]
        if where == "replace":
            self._stop_import()
        return {"added": self._add(entries, where)}

    @staticmethod
    def _where(data):
        where = data.get("where") or "end"
        if where not in PLACES:
            raise ValueError("where")
        return where

    def _add(self, entries, where):
        if where == "replace":
            self._queue.clear()
        settled = self._queue.settled
        first = entries[0]
        if where == "now" and settled:
            # It would be left behind.
            entries = entries + [Entry(**settled.to_dict())]
        added = self._queue.add(entries, following=where in ("now", "next"))
        if not added:
            raise RemoteError("full")
        if where in ("now", "replace"):
            self._player.jump(first)
        return added

    def do_import(self, data):
        """Look for each line ("artist - song") and add the first result, in the
        background."""
        lines = [str(line).strip() for line in data["lines"]]
        songs = [spotify.Song(line, None) for line in lines if line]
        if not songs:
            raise RemoteError("empty")
        self._start_import(songs, self._where(data), data["guest"])

    def _start_import(self, songs, where, guest, total=0):
        """Returns how many will be looked for."""
        total = max(total, len(songs))
        songs = songs[:MAX_IMPORT]
        if where == "replace":
            self._stop_import()
        with self._lock:
            self._import_id += 1
            number = self._import_id
            self._imports[number] = {
                "done": 0, "total": len(songs), "missing": [],
                "beyond": total - len(songs),
            }  # fmt: skip
        threading.Thread(
            target=self._run_import, args=(number, songs, where, guest), daemon=True
        ).start()
        return len(songs)

    def do_cancel(self, data):
        self._stop_import()

    def _stop_import(self):
        with self._lock:
            self._imports = {}

    def _run_import(self, number, songs, where, guest):
        last = None
        for song in songs:
            try:
                entry = find_song(song)
            except RemoteError:
                entry = None
            with self._lock:
                progress = self._imports.get(number)
                if not progress:
                    return
                try:
                    if entry:
                        entry.guest = guest
                        if not last:
                            self._add([entry], where)
                        elif where == "end":
                            self._add([entry], "end")
                        elif not self._queue.add([entry], after=last):
                            raise RemoteError("full")
                        last = entry
                except RemoteError:
                    entry = None
                if not entry:
                    progress["missing"].append(song.query[:100])
                progress["done"] += 1
        time.sleep(8)
        with self._lock:
            progress = self._imports.get(number)
            if progress and not progress["missing"] and not progress["beyond"]:
                del self._imports[number]


def _no_constants(name):
    raise ValueError(name)


class _Handler(BaseHTTPRequestHandler):
    timeout = REQUEST_TIMEOUT
    protocol_version = "HTTP/1.1"
    server_version = "catt"
    sys_version = ""

    def log_message(self, *args):
        pass

    def _goes_elsewhere(self):
        """Nothing is told without encryption, only where to go. Browsers keep the
        key of the link when they are sent there."""
        if isinstance(self.connection, ssl.SSLSocket):
            return False
        host, port = self.server.server_address[:2]
        self.send_response(308)
        self.send_header("Location", "https://{}:{}/".format(host, port))
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        return True

    def _send(self, code, body, kind="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, value in HEADERS.items():
            self.send_header(name, value)
        if code >= 400:
            # What is left of the request has not been read.
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _allowed(self):
        given = self.headers.get("X-Catt-Key") or ""
        if hmac.compare_digest(given.encode(), get_key().encode()):
            return True
        self._send(403, {"error": "key"})
        return False

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/catt.crt":
            # It is public, and phones may refuse to download it from a site that
            # they don't trust yet.
            certificate = (_tls_folder() / "ca.crt").read_bytes()
            self._send(200, certificate, "application/x-x509-ca-cert")
        elif self._goes_elsewhere():
            pass
        elif url.path == "/":
            self._send(200, PAGE.read_bytes(), "text/html")
        elif url.path != "/api/state":
            self._send(404, {"error": "unknown"})
        elif self._allowed():
            self._answer(lambda: self.server.remote.state(url.query))

    def do_POST(self):
        name = urlparse(self.path).path.removeprefix("/api/")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        # Always read: otherwise the answer may be lost when the connection closes.
        body = self.rfile.read(min(max(length, 0), 2 * MAX_BODY))
        if self._goes_elsewhere() or not self._allowed():
            return
        action = getattr(self.server.remote, "do_" + name, None)
        if not action or not 0 <= length <= MAX_BODY:
            self._send(404 if not action else 413, {"error": "unknown"})
            return

        def run():
            data = json.loads(body or b"{}", parse_constant=_no_constants)
            if not isinstance(data, dict):
                raise ValueError("not an object")
            # Both tunnels add it; browsers in the network don't.
            guest = "X-Forwarded-For" in self.headers
            return action({**data, "guest": guest}) or {}

        self._answer(run)

    def _answer(self, function):
        try:
            result = function()
        except RemoteError as e:
            self._send(409, {"error": str(e)})
        except (KeyError, TypeError, ValueError, OverflowError):
            self._send(400, {"error": "unknown"})
        except (CattUserError, OSError):
            self._send(502, {"error": "device"})
        except Exception:
            # pychromecast's errors: the device doesn't answer.
            self._send(502, {"error": "device"})
        else:
            self._send(200, result)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def finish_request(self, request, client_address):
        # Here, in the thread of each connection: a slow one doesn't stop the others.
        request.settimeout(REQUEST_TIMEOUT)
        first = request.recv(1, socket.MSG_PEEK)
        if first == TLS_HANDSHAKE:
            with self.tls.wrap_socket(request, server_side=True) as secure:
                super().finish_request(secure, client_address)
        elif first:
            super().finish_request(request, client_address)

    def handle_error(self, request, client_address):
        # Phones leave without saying goodbye, or don't trust the certificate.
        if not isinstance(sys.exc_info()[1], OSError):
            super().handle_error(request, client_address)


class RemoteServer:
    """Serves the page until it is closed: in the network of the device and, with
    `tunnelled`, on the internet too."""

    def __init__(self, player, address, browser=None, port=PORT, tunnelled=False):
        self.address = address
        self._port = port
        self._remote = Remote(player, browser)
        self._server = None
        self._tunnelled = tunnelled
        self._tunnel = None
        self._closed = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self._thread.start()

    def _listen(self):
        """In the network and, for a funnel, in this computer."""
        server = _Server((self.address, self._port), _Handler)
        if self.address == LOOPBACK:
            return server, None
        try:
            return server, _Server((LOOPBACK, self._port), _Handler)
        except OSError:
            server.server_close()
            raise

    def _serve(self):
        try:
            context = tls.get_context(_tls_folder(), self.address)
        except (CattUserError, OSError) as e:
            echo_warning("No remote for the phone: {}".format(e))
            return
        while not self._closed.is_set():
            try:
                server, local = self._listen()
            except OSError:
                # The catt that this one replaces may still be closing.
                self._closed.wait(1)
                continue
            for each in filter(None, (server, local)):
                each.tls = context
                each.remote = self._remote
            # Makes the folder too.
            get_key()
            _address_path().write_text(self.address + "\n")
            self._server = server
            tunnel.forget(tunnel_path())
            if self._tunnelled and not self._closed.is_set():
                self._tunnel = tunnel.Tunnel(
                    "https://{}:{}".format(self.address, self._port),
                    _tls_folder() / "ca.crt",
                    tunnel_path(),
                )
            if local:
                threading.Thread(target=local.serve_forever, daemon=True).start()
            if not self._closed.is_set():
                server.serve_forever()
            if local:
                local.shutdown()
                local.server_close()
            if self._tunnel:
                self._tunnel.close()
            server.server_close()
            return

    def close(self):
        self._closed.set()
        if self._tunnel:
            self._tunnel.close()
        if self._server:
            # It would wait forever for a server that is about to start.
            threading.Thread(target=self._server.shutdown, daemon=True).start()
