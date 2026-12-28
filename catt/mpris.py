"""Expose the media catt is casting as an MPRIS player on the session D-Bus.

Desktop media widgets, `playerctl` and media keys then show what is playing on
the Chromecast and can control it. Only active while catt keeps running during
playback (-b, -H or local files). Requires the optional `dbus-fast` package.
"""

# dbus-fast reads D-Bus signatures from string annotations ("s", "a{sv}"...),
# which ruff mistakes for forward references.
# ruff: noqa: F722, F821

import asyncio
import os
import threading
import time

try:
    from dbus_fast import BusType
    from dbus_fast import Variant
    from dbus_fast.aio import MessageBus
    from dbus_fast.service import PropertyAccess
    from dbus_fast.service import ServiceInterface
    from dbus_fast.service import dbus_property
    from dbus_fast.service import method
    from dbus_fast.service import signal

    AVAILABLE = True
except ImportError:  # pragma: no cover - optional dependency
    AVAILABLE = False

OBJECT_PATH = "/org/mpris/MediaPlayer2"
TRACK_ID = "/org/catt/track/{}"
POLL_INTERVAL = 1.0
# A position jump bigger than this (vs. the expected progress) is reported as a
# seek, so widgets resynchronise their position slider.
SEEK_DETECT_THRESHOLD = 2.0
US = 1_000_000


class _State:
    """What the bridge shows: our media's status on the device, or nothing."""

    def __init__(self, cst, content_id, skipper=None, queue=None):
        self.cst = cst
        # Playing a playlist: a QueuePlayer, for "next" and "previous".
        self.queue = queue
        self.track_id = TRACK_ID.format(0)
        self.content_id = content_id
        # Manual SponsorBlock: "next" skips the segment being played.
        self.skipper = skipper

    def can_skip_segment(self):
        return bool(self.skipper and self.skipper.active)

    def skip_segment(self):
        seg = self.skipper.take_active() if self.skipper else None
        if seg and self.queue:
            self.queue.skip_segment(seg)
        elif seg:
            self.cst.seek(seg.end)

    def can_go_next(self):
        return self.can_skip_segment() or bool(self.queue and self.queue.has_next)

    def can_go_previous(self):
        return self.queue is not None

    def status(self):
        status = self.cst.media_status
        if status is None or status.content_id != self.content_id:
            return None
        return status

    def playback_status(self):
        if self.content_id is None:
            # Between two videos of a queue.
            return "Playing"
        status = self.status()
        state = status.player_state if status else None
        if state in ("PLAYING", "BUFFERING"):
            return "Playing"
        if state == "PAUSED":
            return "Paused"
        return "Stopped"

    def position(self):
        status = self.status()
        return (status.adjusted_current_time or 0) if status else 0

    def volume(self):
        try:
            return float(self.cst.info.get("volume_level") or 0)
        except Exception:
            return 0.0


if AVAILABLE:

    class _Root(ServiceInterface):
        def __init__(self, identity, quit_cb):
            super().__init__("org.mpris.MediaPlayer2")
            self._identity = identity
            self._quit = quit_cb

        @method()
        def Raise(self):
            pass

        @method()
        def Quit(self):
            self._quit()

        @dbus_property(access=PropertyAccess.READ)
        def CanQuit(self) -> "b":
            return True

        @dbus_property(access=PropertyAccess.READ)
        def CanRaise(self) -> "b":
            return False

        @dbus_property(access=PropertyAccess.READ)
        def HasTrackList(self) -> "b":
            return False

        @dbus_property(access=PropertyAccess.READ)
        def Identity(self) -> "s":
            return self._identity

        @dbus_property(access=PropertyAccess.READ)
        def SupportedUriSchemes(self) -> "as":
            return []

        @dbus_property(access=PropertyAccess.READ)
        def SupportedMimeTypes(self) -> "as":
            return []

    class _Player(ServiceInterface):
        def __init__(self, state, metadata, run):
            super().__init__("org.mpris.MediaPlayer2.Player")
            self._state = state
            self._metadata = metadata
            # Device calls block on a network round trip: run them off the loop.
            self._run = run

        # --- methods ---

        @method()
        def Play(self):
            self._run(self._state.cst.play)

        @method()
        def Pause(self):
            self._run(self._state.cst.pause)

        @method()
        def PlayPause(self):
            if self._state.playback_status() == "Playing":
                self._run(self._state.cst.pause)
            else:
                self._run(self._state.cst.play)

        @method()
        def Stop(self):
            self._run(self._state.cst.kill)

        @method()
        def Next(self):
            if self._state.can_skip_segment():
                self._run(self._state.skip_segment)
            elif self._state.can_go_next():
                self._state.queue.request("next")

        @method()
        def Previous(self):
            if self._state.can_go_previous():
                self._state.queue.request("previous")

        @method()
        def Seek(self, offset: "x"):
            target = max(0.0, self._state.position() + offset / US)
            self._run(lambda: self._state.cst.seek(target))

        @method()
        def SetPosition(self, track_id: "o", position: "x"):
            if track_id == self._state.track_id and position >= 0:
                self._run(lambda: self._state.cst.seek(position / US))

        @method()
        def OpenUri(self, uri: "s"):
            pass

        # --- properties ---

        @dbus_property(access=PropertyAccess.READ)
        def PlaybackStatus(self) -> "s":
            return self._state.playback_status()

        @dbus_property(access=PropertyAccess.READ)
        def LoopStatus(self) -> "s":
            return "None"

        @dbus_property(access=PropertyAccess.READ)
        def Rate(self) -> "d":
            return 1.0

        @dbus_property(access=PropertyAccess.READ)
        def Shuffle(self) -> "b":
            return False

        @dbus_property(access=PropertyAccess.READ)
        def Metadata(self) -> "a{sv}":
            return self._metadata

        def set_metadata(self, metadata):
            self._metadata = metadata
            self.emit_properties_changed({"Metadata": metadata})

        @dbus_property()
        def Volume(self) -> "d":
            return self._state.volume()

        @Volume.setter
        def Volume(self, value: "d"):
            level = min(1.0, max(0.0, value))
            self._run(lambda: self._state.cst.volume(level))

        @dbus_property(access=PropertyAccess.READ)
        def Position(self) -> "x":
            return int(self._state.position() * US)

        @dbus_property(access=PropertyAccess.READ)
        def MinimumRate(self) -> "d":
            return 1.0

        @dbus_property(access=PropertyAccess.READ)
        def MaximumRate(self) -> "d":
            return 1.0

        @dbus_property(access=PropertyAccess.READ)
        def CanGoNext(self) -> "b":
            return self._state.can_go_next()

        @dbus_property(access=PropertyAccess.READ)
        def CanGoPrevious(self) -> "b":
            return self._state.can_go_previous()

        @dbus_property(access=PropertyAccess.READ)
        def CanPlay(self) -> "b":
            return True

        @dbus_property(access=PropertyAccess.READ)
        def CanPause(self) -> "b":
            return True

        @dbus_property(access=PropertyAccess.READ)
        def CanSeek(self) -> "b":
            return True

        @dbus_property(access=PropertyAccess.READ)
        def CanControl(self) -> "b":
            return True

        @signal()
        def Seeked(self, position) -> "x":
            return position


class MprisBridge:
    """Runs the MPRIS service in a background thread while catt plays media."""

    def __init__(self, cst, content_id, title, device_name, url=None, artist=None,
                 art_url=None, duration=None, skipper=None, queue=None):  # fmt: skip
        self._state = _State(cst, content_id, skipper, queue)
        self._identity = "Chromecast ({})".format(device_name)
        self._tracks = 0
        self._metadata = self._make_metadata(title, url, artist, art_url, duration)
        self._loop = None
        self._thread = None
        self._ready = threading.Event()
        self.error = None

    def _make_metadata(self, title, url, artist, art_url, duration):
        if not AVAILABLE:
            return {}
        metadata = {"mpris:trackid": Variant("o", self._state.track_id)}
        if title:
            metadata["xesam:title"] = Variant("s", title)
        if artist:
            metadata["xesam:artist"] = Variant("as", [artist])
        if art_url:
            metadata["mpris:artUrl"] = Variant("s", art_url)
        if url:
            metadata["xesam:url"] = Variant("s", url)
        if duration:
            metadata["mpris:length"] = Variant("x", int(duration * US))
        return metadata

    def set_media(self, content_id, title=None, url=None, artist=None, art_url=None,
                  duration=None, skipper=None):  # fmt: skip
        """Show another video, keeping the player on the bus. Without content_id,
        one that is being prepared."""

        def apply():
            if content_id is None:
                self._tracks += 1
                self._state.track_id = TRACK_ID.format(self._tracks)
            self._state.skipper = skipper
            self._state.content_id = content_id
            self._player.set_metadata(
                self._make_metadata(title, url, artist, art_url, duration)
            )

        self._loop.call_soon_threadsafe(apply)

    def start(self):
        """Start the service; returns False (with .error set) if unavailable."""
        if not AVAILABLE:
            self.error = "the dbus-fast package is not installed"
            return False
        if not os.environ.get("DBUS_SESSION_BUS_ADDRESS") and not os.environ.get(
            "XDG_RUNTIME_DIR"
        ):
            self.error = "no session D-Bus"
            return False
        self._thread = threading.Thread(target=self._thread_main, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5)
        return self.error is None

    def stop(self):
        loop = self._loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if self._thread:
            self._thread.join(timeout=3)

    def _thread_main(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._setup())
        except Exception as e:
            self.error = str(e) or type(e).__name__
            self._ready.set()
            return
        self._ready.set()
        try:
            self._loop.run_forever()
        finally:
            # Cancel and await pending tasks (the poller, dbus internals) so
            # asyncio doesn't complain about tasks destroyed while pending.
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            if self._bus:
                self._bus.disconnect()
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            self._loop.close()

    def _run(self, fn):
        def call():
            try:
                fn()
            except Exception:
                pass

        self._loop.run_in_executor(None, call)

    async def _setup(self):
        self._bus = None
        bus = await MessageBus(bus_type=BusType.SESSION).connect()
        self._bus = bus
        self._player = _Player(self._state, self._metadata, self._run)
        root = _Root(self._identity, lambda: self._run(self._state.cst.kill))
        bus.export(OBJECT_PATH, root)
        bus.export(OBJECT_PATH, self._player)
        await bus.request_name(
            "org.mpris.MediaPlayer2.catt.instance{}".format(os.getpid())
        )
        self._loop.create_task(self._poll())

    async def _poll(self):
        """Signal changes, since the Chromecast pushes them to us, not to D-Bus."""
        last_status = last_volume = last_can_next = last_can_previous = None
        last_pos, last_time = self._state.position(), time.monotonic()
        while True:
            await asyncio.sleep(POLL_INTERVAL)
            changed = {}
            playback = self._state.playback_status()
            if playback != last_status:
                changed["PlaybackStatus"] = playback
                last_status = playback
            volume = self._state.volume()
            if volume != last_volume:
                changed["Volume"] = volume
                last_volume = volume
            can_next = self._state.can_go_next()
            if can_next != last_can_next:
                changed["CanGoNext"] = can_next
                last_can_next = can_next
            can_previous = self._state.can_go_previous()
            if can_previous != last_can_previous:
                changed["CanGoPrevious"] = can_previous
                last_can_previous = can_previous
            if changed:
                self._player.emit_properties_changed(changed)

            now, pos = time.monotonic(), self._state.position()
            expected = last_pos + (now - last_time if playback == "Playing" else 0)
            if abs(pos - expected) > SEEK_DETECT_THRESHOLD:
                self._player.Seeked(int(pos * US))
            last_pos, last_time = pos, now
