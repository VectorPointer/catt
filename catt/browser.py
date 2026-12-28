"""Finding the video of a page that only its own scripts know how to load.

The page is opened in a Chromium-based browser without a window, with an empty
profile that is deleted afterwards (so nothing of the user's: no cookies, no
sessions), its video is played, and what it asks for is noted. It takes seconds and
some hundreds of MB meanwhile: it is the last resort (see cli._search_page).

The browser is controlled through a pipe, so no port is open, and it quits by itself
if catt ends.
"""

import json
import os
import re
import select
import shutil
import signal
import subprocess
import tempfile
import time
from urllib.parse import urlparse

from .hq_stream import _remove_stale_dirs
from .remote_stream import USER_AGENT

BROWSERS = (
    "brave",
    "brave-browser",
    "chromium",
    "chromium-browser",
    "google-chrome-stable",
    "google-chrome",
    "vivaldi-stable",
    "microsoft-edge-stable",
)
TIMEOUT = 20
# After the first playlist or file: something better may come.
SETTLE = {"hls": 1.5, "file": 4}
CHECK_INTERVAL = 1
MAX_FOUND = 4
ADS = re.compile(
    r"(^|\.)(doubleclick\.net|googlesyndication\.com|2mdn\.net|imasdk\.googleapis\.com"
    r"|adnxs\.com|spotxchange\.com|spotx\.tv|teads\.tv|adsafeprotected\.com"
    r"|amazon-adsystem\.com|moatads\.com|innovid\.com|flashtalking\.com)$"
)
# Run in every frame: plays its video, accepting the cookies that may cover it.
PLAY = r"""(() => {
  const videos = [...document.querySelectorAll("video")];
  for (const v of videos) { v.muted = true; try { v.play().catch(() => {}) } catch (e) {} }
  const accept = new RegExp("^(accept( all)?( cookies)?|agree|i agree|accept (&|and) " +
    "(continue|close)|aceptar( todo| todas)?|aceptar y (continuar|cerrar)|acepto|" +
    "tout accepter|accepter|alle akzeptieren|accetta( tutto)?|acceptar(-ho tot)?)$", "i");
  for (const b of document.querySelectorAll("button, [role=button]"))
    if (accept.test((b.innerText || "").trim())) b.click();
  const playing = videos.some(v => v.readyState > 2);
  if (!playing) {
    const button = document.querySelector(".vjs-big-play-button, [data-plyr=play], " +
      "button[aria-label*=play i], [class*=play i][class*=button i], [class*=poster i]");
    if (button && !button.closest("a[href]")) button.click();
  }
  const meta = document.querySelector('meta[property="og:title"]');
  return {url: location.href, playing, title: (meta && meta.content) || document.title};
})()"""


def find_browser():
    names = [os.environ.get("CATT_BROWSER"), *BROWSERS]
    return next((path for path in map(shutil.which, filter(None, names)) if path), None)


def media_kind(url, mime):
    """ "hls" or "file" if a response is a video that can be cast, else None."""
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or ADS.search(parts.hostname or ""):
        return None
    path, mime = parts.path.lower(), (mime or "").lower()
    if "mpegurl" in mime or path.endswith(".m3u8"):
        return "hls"
    if path.endswith((".ts", ".m4s", ".m4v", ".m4a", ".aac")):
        # The pieces of a stream.
        return None
    if mime in ("video/mp4", "video/webm") or path.endswith((".mp4", ".webm")):
        return "file"
    return None


class _Browser:
    def __init__(self, path):
        # Named and marked as the others, so one left behind is removed later.
        _remove_stale_dirs()
        self._profile = tempfile.mkdtemp(prefix="catt-hq-")
        with open(os.path.join(self._profile, "catt.pid"), "w") as f:
            f.write(str(os.getpid()))
        commands, self._out = os.pipe()
        self._in, answers = os.pipe()
        self._buffer, self._last_id = b"", 0
        try:
            self._process = subprocess.Popen(
                [
                    # It reads from 3 and writes to 4.
                    "sh", "-c",
                    'i=$1 o=$2; shift 2; exec "$@" 3</dev/fd/$i 4>/dev/fd/$o',
                    "sh", str(commands), str(answers), path,
                    "--headless=new", "--remote-debugging-pipe",
                    "--user-data-dir=" + self._profile,
                    "--no-first-run", "--no-default-browser-check", "--mute-audio",
                    "--autoplay-policy=no-user-gesture-required", "--disable-gpu",
                    "--window-size=1280,900", "--disk-cache-size=20000000",
                    "--disable-background-networking", "about:blank",
                ],
                pass_fds=(commands, answers),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )  # fmt: skip
        except BaseException:
            os.close(self._in)
            os.close(self._out)
            shutil.rmtree(self._profile, ignore_errors=True)
            raise
        finally:
            os.close(commands)
            os.close(answers)

    def send(self, method, session=None, **params):
        self._last_id += 1
        message = {"id": self._last_id, "method": method, "params": params}
        if session:
            message["sessionId"] = session
        os.write(self._out, json.dumps(message).encode() + b"\0")
        return self._last_id

    def receive(self, timeout):
        """The messages that arrive in some time; None if the browser is gone."""
        if not select.select([self._in], [], [], timeout)[0]:
            return []
        data = os.read(self._in, 1 << 20)
        if not data:
            return None
        *messages, self._buffer = (self._buffer + data).split(b"\0")
        return [json.loads(message) for message in messages]

    def close(self):
        try:
            os.killpg(self._process.pid, signal.SIGKILL)
        except OSError:
            pass
        self._process.wait()
        os.close(self._in)
        os.close(self._out)
        # Its children may still be writing as they die.
        for _ in range(10):
            shutil.rmtree(self._profile, ignore_errors=True)
            if not os.path.exists(self._profile):
                break
            time.sleep(0.1)


class _Search:
    """What is known about the page that a browser is opening."""

    def __init__(self, browser, url):
        self.browser, self.url = browser, url
        self.page = self.title = None
        self.frames = set()
        self.found = {}  # URL -> (kind, Referer)
        self.embedded = None  # The page of the frame whose video is playing.
        self.failed = False
        self._referers, self._checks, self._navigation = {}, {}, None

    def attach(self, session, target):
        kind = target["type"]
        if kind == "page" and self.page:
            # A pop-up.
            self.browser.send("Target.closeTarget", targetId=target["targetId"])
            return
        if kind in ("page", "iframe"):
            self.frames.add(session)
            self.browser.send("Network.enable", session, maxTotalBufferSize=1_000_000)
            self.watch(session)
        if kind == "page":
            self.page = session
            self.browser.send(
                "Network.setUserAgentOverride", session, userAgent=USER_AGENT
            )
            self._navigation = self.browser.send("Page.navigate", session, url=self.url)
        self.browser.send("Runtime.runIfWaitingForDebugger", session)

    def watch(self, session=None):
        self.browser.send(
            "Target.setAutoAttach",
            session,
            autoAttach=True,
            waitForDebuggerOnStart=True,
            flatten=True,
        )

    def play(self):
        for session in self.frames:
            check = self.browser.send(
                "Runtime.evaluate", session, expression=PLAY, returnByValue=True
            )
            self._checks[check] = session

    def handle(self, message):
        event, params = message.get("method"), message.get("params", {})
        if event == "Target.attachedToTarget":
            self.attach(params["sessionId"], params["targetInfo"])
        elif event == "Target.detachedFromTarget":
            self.frames.discard(params["sessionId"])
        elif event == "Network.requestWillBeSent":
            headers = params["request"].get("headers", {})
            self._referers[params["requestId"]] = headers.get("Referer")
        elif event == "Network.responseReceived":
            response = params["response"]
            kind = media_kind(response["url"], response.get("mimeType"))
            if kind and response.get("status") in (200, 206):
                referer = self._referers.get(params["requestId"])
                self.found.setdefault(response["url"], (kind, referer or self.url))
        elif "id" in message:
            self._answer(message["id"], message.get("result") or {})

    def _answer(self, number, result):
        if number == self._navigation:
            self.failed = bool(result.get("errorText"))
        session = self._checks.pop(number, None)
        value = (result.get("result") or {}).get("value")
        if not session or not isinstance(value, dict):
            return
        if session == self.page:
            self.title = value.get("title") or self.title
        elif value.get("playing"):
            self.embedded = value.get("url")

    def best(self):
        """[(URL, Referer)], the most likely first."""
        hls = [(u, r) for u, (kind, r) in self.found.items() if kind == "hls"]
        # With a playlist, the files are its pieces (or ads).
        files = [(u, r) for u, (kind, r) in self.found.items() if kind == "file"]
        result = (hls or files)[:MAX_FOUND]
        if self.embedded and self.embedded.startswith("http"):
            # Another site's player: yt-dlp may know that site.
            result.insert(0, (self.embedded, self.url))
        return result


def find_playing(url, timeout=TIMEOUT):
    """(title, [(URL, Referer)]) of the videos that a page plays."""
    path = find_browser()
    if not path or urlparse(url).scheme not in ("http", "https"):
        return None, []
    started = time.monotonic()
    try:
        browser = _Browser(path)
    except OSError:
        return None, []
    search = _Search(browser, url)
    try:
        search.watch()
        next_check, enough = started + 2, None
        while (now := time.monotonic()) < started + timeout and not search.failed:
            if now >= next_check:
                search.play()
                next_check = now + CHECK_INTERVAL
            messages = browser.receive(0.2)
            if messages is None:
                break
            for message in messages:
                search.handle(message)
            kinds = {kind for kind, _ in search.found.values()}
            wait = SETTLE["hls"] if "hls" in kinds or search.embedded else None
            if wait is None and kinds:
                wait = SETTLE["file"]
            if wait is not None:
                enough = min(enough or now + wait, now + wait)
                # The title comes with the checks.
                if now >= enough and (search.title or now >= enough + 3):
                    break
    except (OSError, ValueError):
        pass
    finally:
        browser.close()
    return search.title, search.best()
