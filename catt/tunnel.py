"""A way in for phones that can't reach this computer through the local network: a
quick tunnel of Cloudflare, with an address that its authority certifies.

It needs no account, and never uses one that `cloudflared` may be logged in with. The
address is a random one that lasts as long as the tunnel.

Or a funnel of Tailscale, which the user sets up once and always has the same address.
"""

import json
import os
import re
import subprocess
import tempfile
import threading
import time

import urllib3

from .error import CattUserError
from .hq_stream import kill_with_us
from .util import echo_warning

ADDRESS = re.compile(r"https://[a-z0-9]+(?:-[a-z0-9]+)+\.trycloudflare\.com")
CONNECTED = "Registered tunnel connection"
RETRY = 10
MAX_RETRY = 300
# Any of its servers gives access to every tunnel.
EDGE = "trycloudflare.com"
CHECK_INTERVAL = 2


def _command(origin, ca, config):
    return [
        "cloudflared", "tunnel", "--no-autoupdate",
        # An empty one, instead of that of the system.
        "--config", config,
        "--url", origin,
        # It checks that it talks to us.
        "--origin-ca-pool", str(ca),
        # Less than what our server waits for in an idle connection.
        "--proxy-keepalive-timeout", "10s",
        "--grace-period", "2s",
    ]  # fmt: skip


def _environment(home):
    """Without the user's configuration of cloudflared, nor its credentials."""
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("TUNNEL_", "CLOUDFLARE", "CF_", "XDG_"))
    }
    return {**env, "HOME": home}


def _is_reachable(address):
    """Whether the page can be opened. It doesn't look its name up: asking before the
    name exists would make the DNS servers of the network deny it for a minute."""
    host = address.removeprefix("https://")
    try:
        with urllib3.HTTPSConnectionPool(
            EDGE, server_hostname=host, assert_hostname=host, timeout=5, retries=False
        ) as pool:
            return pool.request("GET", "/", headers={"Host": host}).status == 200
    except urllib3.exceptions.HTTPError:
        return False


class Tunnel:
    """Keeps a tunnel to `origin` until it is closed. `path` has our PID and, once it
    works, its address."""

    def __init__(self, origin, ca, path):
        self._origin = origin
        self._ca = ca
        self._path = path
        self._process = None
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._write()
        threading.Thread(target=self._run, daemon=True).start()

    def _write(self, address=""):
        with self._lock:
            if self._closed.is_set():
                return
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text("{} {}\n".format(os.getpid(), address))
            tmp.replace(self._path)

    def _run(self):
        wait = RETRY
        while not self._closed.is_set():
            try:
                worked = self._serve()
            except OSError as e:
                echo_warning("No tunnel for the remote: {}".format(e))
                self.close()
                return
            wait = RETRY if worked else min(2 * wait, MAX_RETRY)
            self._write()
            self._closed.wait(wait)

    def _announce(self, process, address):
        """Give the address once it can be opened."""
        while process.poll() is None and not self._closed.is_set():
            if _is_reachable(address):
                self._write(address)
                return
            self._closed.wait(CHECK_INTERVAL)

    def _serve(self):
        """Returns whether it got to work."""
        address, worked, announcer = None, False, None
        with tempfile.TemporaryDirectory(prefix="catt-tunnel-") as home:
            config = os.path.join(home, "config.yml")
            open(config, "w").close()
            with self._lock:
                if self._closed.is_set():
                    return False
                process = self._process = subprocess.Popen(
                    _command(self._origin, self._ca, config),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    errors="replace",
                    cwd=home,
                    env=_environment(home),
                    # Ctrl+C is for catt.
                    start_new_session=True,
                )
            watcher = kill_with_us(process, "cloudflared")
            # To the end, or it would stop when nobody reads what it says.
            for line in process.stderr:
                found = ADDRESS.search(line)
                if found and not address:
                    address = found[0]
                if CONNECTED in line and address and not worked:
                    worked = True
                    announcer = threading.Thread(
                        target=self._announce, args=(process, address), daemon=True
                    )
                    announcer.start()
            process.wait()
            process.stderr.close()
            if announcer:
                announcer.join()
            if watcher:
                watcher.kill()
                watcher.wait()
        return worked

    def close(self):
        self._closed.set()
        with self._lock:
            if self._process and self._process.poll() is None:
                self._process.terminate()
            forget(self._path, os.getpid())


def _read(path):
    """The PID of the catt that has the tunnel, and its address."""
    try:
        pid, _, address = path.read_text().strip().partition(" ")
        os.kill(int(pid), 0)
    except (OSError, ValueError):
        return None, None
    return int(pid), address


def forget(path, pid=None):
    """Of any catt, or only if it is still of that one."""
    if pid is None or _read(path)[0] == pid:
        path.unlink(missing_ok=True)


def get_address(path, timeout=30):
    """The address of the tunnel, waiting for it if it is starting. None without one."""
    deadline = time.monotonic() + timeout
    while True:
        pid, address = _read(path)
        if pid is None or address:
            return address
        if time.monotonic() > deadline:
            raise CattUserError("the tunnel does not work yet")
        time.sleep(0.2)


def _parse_funnel(config, port):
    for site, public in (config.get("AllowFunnel") or {}).items():
        handlers = ((config.get("Web") or {}).get(site) or {}).get("Handlers") or {}
        target = (handlers.get("/") or {}).get("Proxy", "")
        if public and re.fullmatch(
            r"https\+insecure://(127\.0\.0\.1|localhost):{}/?".format(port), target
        ):
            return "https://" + site.removesuffix(":443")
    return None


def get_funnel(port):
    """The address of the funnel of Tailscale that leads to that port, if any."""
    try:
        status = subprocess.run(
            ["tailscale", "funnel", "status", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return _parse_funnel(json.loads(status.stdout or "{}"), port)
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return None
