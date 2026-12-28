"""Gets over what stops a cast by accident: this computer was suspended, or the network
went down for a while.

The device plays what it had downloaded (some 10 seconds) and then gives up, and
pychromecast forgets all it knew of it. That looks just like somebody having stopped the
video, so what comes after an outage is judged in another way.
"""

import time

from pychromecast.error import PyChromecastError

from .error import CastError

# Without looking for this long, it is because this computer was suspended.
ASLEEP = 5
# After this long it may not be wanted anymore: it shouldn't start to sound hours later.
TOO_LONG = 120
# For the device to say what it is doing, once there is a connection.
ANSWER_TIMEOUT = 8
ASK_INTERVAL = 2
# It may still fail this long after the connection is back.
SETTLES = 30
# How long the device may look stopped, or be loading, before casting it again.
STOPPED_WAIT = 2
LOADING_WAIT = 8


def _clock():
    # It goes on while the computer is suspended.
    return time.clock_gettime(time.CLOCK_BOOTTIME)


class Outage:
    """Has to be asked often (see `judge`) while something is being cast."""

    def __init__(self, cst):
        self._cst = cst
        self._losses = cst.losses
        self._last = _clock()
        self._forget()

    def _forget(self):
        # When all was right for the last time, and when there was trouble.
        self._since = self._seen = None
        # Whether it has been right again since then.
        self._over = False
        self._answered = True
        self._asked = 0
        self._bad = None

    def _check(self):
        """None if all is right, "waiting" for the device, or "back"."""
        now, last = _clock(), self._last
        self._last = now
        connected, losses = self._cst.is_connected, self._cst.losses
        if now - last > ASLEEP or losses != self._losses or not connected:
            if self._since is None or self._over:
                self._since, self._over = last, False
            self._seen, self._losses = now, losses
            # What is known of it is old.
            self._answered, self._asked = False, 0
        if self._since is None:
            return None
        if not connected:
            return "waiting"
        if not self._answered and now - self._seen < ANSWER_TIMEOUT:
            if now - self._asked > ASK_INTERVAL:
                self._asked, asked = now, self._seen
                try:
                    self._cst.ask_status(lambda: self._answer(asked))
                except (CastError, PyChromecastError, OSError):
                    # It is not connected to the app yet, or not anymore.
                    pass
            return "waiting"
        if self._bad is None and now - self._seen > SETTLES:
            self._forget()
            return None
        return "back"

    def _answer(self, asked):
        if self._seen == asked:
            self._answered = True

    def judge(self, status, ours, unfinished, paused=False):
        """What to do: None (believe what the status says), "wait" (the status can't be
        trusted now) or "reload" (cast it again from where it was).

        `ours`: whether the status is about our video. `unfinished`: whether it was far
        from its end. `paused`: whether it was paused.
        """
        trouble = self._check()
        if trouble is None:
            return None
        now = self._last
        too_long = self._seen - self._since > TOO_LONG
        if trouble == "waiting":
            if too_long and not self._cst.is_connected:
                raise CastError("The connection with the device was lost")
            return "wait"
        state, reason = status.player_state, status.idle_reason
        stopped = (
            state == "IDLE"
            and ours
            and (
                reason in ("CANCELLED", "INTERRUPTED")
                or (reason == "FINISHED" and not unfinished)
            )
        )
        if (ours and state in ("PLAYING", "PAUSED")) or stopped:
            self._bad, self._over = None, True
            return None
        if (status.content_id and not ours) or self._cst.other_app or paused:
            # Somebody uses it for something else, or there is no hurry.
            return None
        self._bad = self._bad or now
        if now - self._bad < (LOADING_WAIT if state == "BUFFERING" else STOPPED_WAIT):
            return "wait"
        if too_long:
            raise CastError("The connection with the device was lost")
        self._forget()
        return "reload"
