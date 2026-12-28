"""One long-running catt process per Chromecast.

catt keeps running while it serves or tracks playback (-H, -b, local files).
When a new cast starts on the same device, the previous process is told to
step aside (SIGUSR1), so it doesn't linger or, worse, cast its video over the
new one once it finishes preparing. Processes for other devices are untouched.
"""

import fcntl
import os
import signal
import tempfile
from contextlib import contextmanager
from pathlib import Path

SUPERSEDE_SIGNAL = signal.SIGUSR1


def runtime_dir():
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    path = Path(base) / "catt"
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def _locked():
    with open(runtime_dir() / "instances.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _pidfile(device_id):
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in device_id)
    return runtime_dir() / "{}.pid".format(safe)


def _is_catt(pid):
    try:
        with open("/proc/{}/cmdline".format(pid), "rb") as f:
            return b"catt" in f.read()
    except OSError:
        return False


def claim(device_id, stay_alive):
    """Tell the previous catt process for this device to step aside, and, if
    this process will keep running, register it as the current one."""
    me = os.getpid()
    path = _pidfile(device_id)
    with _locked():
        try:
            old = int(path.read_text().strip())
        except (OSError, ValueError):
            old = None
        if old and old != me and _is_catt(old):
            try:
                os.kill(old, SUPERSEDE_SIGNAL)
            except ProcessLookupError:
                pass
        if stay_alive:
            path.write_text(str(me))
        elif old:
            path.unlink(missing_ok=True)


def release(device_id):
    """Unregister this process, unless a newer one already took its place."""
    path = _pidfile(device_id)
    with _locked():
        try:
            if int(path.read_text().strip()) == os.getpid():
                path.unlink()
        except (OSError, ValueError):
            pass
