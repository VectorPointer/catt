"""Casting videos of any website the Chromecast can't play as they are.

The device can only load a video by itself if it is a plain MP4 or WebM file, with
codecs it supports, that anyone can download. Many sites serve something else: HLS
without the CORS headers the receiver requires, the sound apart, other codecs, or
files that need some header. ffmpeg fetches those here, and serves them as HLS like
local files (see LocalStream), converting only what is needed.

For the pages yt-dlp knows nothing about, `find_media` looks for the video that the
page itself declares or embeds.
"""

import html
import json
import re
from pathlib import Path
from urllib.parse import urljoin
from urllib.parse import urlparse

import requests

from .error import CastError
from .hq_stream import SEGMENT_SECONDS
from .local_stream import LocalStream
from .local_stream import make_plan
from .local_stream import probe

HLS = ("m3u8", "m3u8_native")
PROTOCOLS = ("http", "https", *HLS)
PLAYABLE = ("mp4", "m4v")
MAX_HEIGHT = 1080
TIMEOUT = 15
# Below this, it is worth looking for something better.
GOOD_HEIGHT = 720
MAX_PAGE = 10_000_000
MAX_FOUND = 6
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/140.0.0.0 Safari/537.36"
)
# Seconds of a live stream that are kept.
LIVE_WINDOW = 90


# --- which format ---


def pick_formats(info):
    """The best (video, audio) for the device; audio is None if they come together.
    None if there is nothing ffmpeg can fetch."""
    formats = info.get("formats") or ([info] if info.get("url") else [])
    # yt-dlp puts the best last: max() must see it first if nothing else decides.
    usable = [
        f
        for f in reversed(formats)
        if f.get("url") and f.get("protocol") in PROTOCOLS and not f.get("has_drm")
    ]
    videos = [
        f
        for f in usable
        if f.get("vcodec") != "none" and (f.get("height") or 0) <= MAX_HEIGHT
    ]
    if not videos:
        return None

    def quality(f):
        codec, fps = f.get("vcodec") or "", f.get("fps") or 0
        return (
            # Anything else has to be converted. Some sites don't say the codec.
            codec.startswith(("avc", "h264")) if codec else f.get("ext") in PLAYABLE,
            not ((f.get("height") or 0) > 720 and fps > 31),
            f.get("height") or 0,
            f.get("acodec") != "none",
            f.get("tbr") or 0,
        )

    video = max(videos, key=quality)
    if video.get("acodec") != "none":
        return video, None
    audios = [f for f in usable if f.get("vcodec") == "none"]
    audios = [f for f in audios if f.get("acodec") != "none"]
    audio = max(
        audios,
        key=lambda f: (
            f.get("language_preference") or -1,
            (f.get("acodec") or "").startswith("mp4a"),
            f.get("abr") or f.get("tbr") or 0,
        ),
        default=None,
    )
    return video, audio


def input_args(fmt, cookies=None):
    """ffmpeg (or ffprobe) options to read a format, before its -i."""
    headers = dict(fmt.get("http_headers") or {})
    if cookies:
        headers["Cookie"] = cookies
    args = [
        # A playlist from who knows where must not be able to read local files.
        "-protocol_whitelist", "http,https,tls,tcp,crypto,data",
    ]  # fmt: skip
    if fmt.get("protocol") not in HLS:
        # Not for playlists, which retry by themselves: a live one would never open.
        args += [
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
        ]  # fmt: skip
    if headers:
        lines = (
            "{}: {}\r\n".format(k, re.sub(r"[\r\n]", "", str(v)))
            for k, v in headers.items()
        )
        args += ["-headers", "".join(lines)]
    return args


def has_drm(fmt):
    """Whether a playlist is encrypted with a key that only a licensed player can
    get. (Plain AES-128, whose key is a file, is not DRM: any player reads it.)"""
    if fmt.get("has_drm"):
        return True
    if fmt.get("protocol") not in HLS:
        return False
    try:
        text = requests.get(
            fmt["url"], headers=fmt.get("http_headers"), timeout=TIMEOUT
        ).text
    except requests.RequestException:
        return False
    keys = re.findall(r"^#EXT-X-(?:SESSION-)?KEY:(.*)$", text, re.M)
    return any("SAMPLE-AES" in key or "KEYFORMAT=" in key for key in keys)


def plays_directly(fmt, plan):
    """Whether the device can load it by itself."""
    if fmt.get("protocol") in HLS or not plan.direct:
        return False
    try:
        # Without the headers that yt-dlp says: the device won't send them.
        with requests.get(
            fmt["url"], headers={"Range": "bytes=0-1"}, stream=True, timeout=TIMEOUT
        ) as resp:
            kind = resp.headers.get("Content-Type", "")
            return resp.status_code in (200, 206) and "text/" not in kind
    except requests.RequestException:
        return False


class ProtectedError(CastError):
    def __init__(self):
        super().__init__("This video is protected with DRM, it can't be cast")


class UnreadableError(CastError):
    """Not worth sending it to the device, which would fail without saying why."""

    def __init__(self, cause):
        message = "The video of this page can't be read"
        super().__init__(message + (": " + cause if cause else ""))


class RemoteStream(LocalStream):
    """A video of a website, served as HLS. `plan.direct` says if there is no need
    to, and its URL can be loaded as it is."""

    def __init__(self, info, formats, local_ip, port, cookies=lambda url: None):
        video, audio = formats
        self._args = input_args(video, cookies(video["url"]))
        errors = []
        data = probe(video["url"], self._args, errors)
        container = ((data or {}).get("format") or {}).get("format_name", "")
        plan = make_plan(video["url"], data, container=_extension(container))
        if plan is None:
            if has_drm(video):
                raise ProtectedError()
            if errors:
                raise UnreadableError(errors[0])
            raise ValueError("there is no video in it")
        plan.duration = info.get("duration") or plan.duration
        # The subtitles of the site are loaded apart.
        plan.subs, plan.sub = [], None
        if audio:
            plan.direct = False
            args = input_args(audio, cookies(audio["url"]))
            sound = probe(audio["url"], args)
            plan.add_audio(audio["url"], sound, args)
        plan.direct = plan.direct and plays_directly(video, plan)
        super().__init__(plan, local_ip, port)
        self.live = bool(info.get("is_live")) or not plan.duration
        self.url_of_video = video["url"]
        self.is_hls = video.get("protocol") in HLS

    def _input_args(self):
        return self._args

    def _hls_args(self):
        if not self.live:
            return super()._hls_args()
        return [
            "-hls_list_size", str(LIVE_WINDOW // SEGMENT_SECONDS),
            "-hls_flags", "delete_segments",
        ]  # fmt: skip


def better_file(page_url, stream):
    """The file that a page declares for the same video, if it has more resolution
    than what yt-dlp found; else None. As a yt-dlp format."""
    height, duration = stream.plan.video.get("height") or 0, stream.plan.duration
    if height >= GOOD_HEIGHT or not duration or _is_file(page_url):
        return None
    for url in find_media(page_url)[1]:
        if not _is_file(url) or url == stream.url_of_video:
            continue
        is_playlist = urlparse(url).path.lower().endswith(".m3u8")
        if is_playlist and stream.is_hls:
            # yt-dlp already chose among all its versions.
            continue
        fmt = {
            "url": url,
            "ext": "mp4",
            "protocol": "m3u8_native" if is_playlist else "https",
            "http_headers": {"User-Agent": USER_AGENT, "Referer": page_url},
        }
        data = probe(url, input_args(fmt))
        plan = make_plan(url, data)
        # The page may also have other videos: related ones, ads...
        if (
            plan
            and plan.duration
            and abs(plan.duration - duration) <= max(2, duration * 0.01)
            and height < (plan.video.get("height") or 0) <= MAX_HEIGHT
        ):
            return fmt
    return None


def content_type(url):
    """Of a file that the device plays directly."""
    is_webm = urlparse(url).path.lower().endswith(".webm")
    return "video/webm" if is_webm else "video/mp4"


def _extension(container):
    if "mp4" in container:
        return ".mp4"
    return ".webm" if "webm" in container else ""


# --- pages that yt-dlp doesn't know ---


def _json_ld(value):
    """The videos that a page declares to search engines."""
    if isinstance(value, list):
        for item in value:
            yield from _json_ld(item)
    elif isinstance(value, dict):
        kinds = value.get("@type")
        if "VideoObject" in (kinds if isinstance(kinds, list) else [kinds]):
            for key in ("contentUrl", "embedUrl"):
                if isinstance(value.get(key), str):
                    yield value[key]
        for item in value.values():
            if isinstance(item, (dict, list)):
                yield from _json_ld(item)


def _attributes(tag):
    pairs = re.findall(r"""([\w:-]+)\s*=\s*("[^"]*"|'[^']*')""", tag)
    return {name.lower(): html.unescape(value[1:-1]) for name, value in pairs}


def _is_file(url):
    return Path(urlparse(url).path).suffix.lower() in (".m3u8", ".mp4", ".webm")


def _may_be_video(url):
    """Not an image, which some pages declare as their video."""
    suffix = Path(urlparse(url).path).suffix.lower()
    return suffix not in (".ico", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp")


def media_in(page, base):
    """URLs in a page that may be its video, the most likely first."""
    declared, embedded = [], []
    for text in re.findall(
        r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>", page, re.S | re.I
    ):
        try:
            declared += _json_ld(json.loads(text, strict=False))
        except ValueError:
            continue
    metas = [_attributes(tag) for tag in re.findall(r"<meta\b[^>]*>", page, re.I)]
    for names in (("og:video:secure_url", "og:video:url", "og:video"),
                  ("twitter:player:stream", "twitter:player")):  # fmt: skip
        for meta in metas:
            if (meta.get("property") or meta.get("name")) in names:
                declared.append(meta.get("content", ""))
    for tag in re.findall(r"<(?:video|source)\b[^>]*>", page, re.I):
        attributes = _attributes(tag)
        url = attributes.get("src") or attributes.get("data-src") or ""
        if _is_file(url):
            declared.append(url)
    for tag in re.findall(r"<iframe\b[^>]*>", page, re.I):
        attributes = _attributes(tag)
        embedded.append(attributes.get("src") or attributes.get("data-src") or "")
    # In the scripts of its player.
    plain = html.unescape(page).replace("\\/", "/").replace("\\u002F", "/")
    scripts = re.findall(
        # The whole path: some have more after an extension (x.mp4.csmil/y.m3u8).
        r"""https?://[^\s"'<>\\?]+\.(?:m3u8|mp4)(?![\w./,-])(?:\?[^\s"'<>\\]*)?""",
        plain,
    )
    result = []
    for url in [*(u for u in declared if _is_file(u)), *scripts, *declared, *embedded]:
        url = urljoin(base, url.strip()) if url.strip() else ""
        if (
            url.startswith(("http://", "https://"))
            and url not in (*result, base)
            and _may_be_video(url)
        ):
            result.append(url)
    return result[:MAX_FOUND]


def _front_video(page, url):
    """The page of the video that a site's front page starts playing, if known."""
    host = urlparse(url).hostname or ""
    if host in ("abcnews.com", "www.abcnews.com"):
        match = re.search(r'"videoPlaylist":\[(\d+)', page)
        if match and "/video/" not in urlparse(url).path:
            return "https://abcnews.com/video/{}/".format(match[1])
    return None


def find_media(url):
    """(title, URLs) of the videos that may be in a page."""
    try:
        with requests.get(
            url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, stream=True
        ) as resp:
            resp.raise_for_status()
            if "html" not in resp.headers.get("Content-Type", ""):
                return None, []
            data = resp.raw.read(MAX_PAGE, decode_content=True)
            page = data.decode(resp.encoding or "utf-8", "replace")
            if "charset" not in resp.headers.get("Content-Type", ""):
                page = data.decode("utf-8", "replace")
            base = resp.url
    except (requests.RequestException, OSError):
        return None, []
    front = _front_video(page, base)
    if front:
        return find_media(front)
    title = None
    for tag in re.findall(r"<meta\b[^>]*>", page, re.I):
        attributes = _attributes(tag)
        if attributes.get("property") == "og:title":
            title = attributes.get("content")
    if not title:
        match = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
        title = html.unescape(match[1]).strip() if match else None
    return title, media_in(page, base)
