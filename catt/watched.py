"""Mark YouTube videos as watched in the user's YouTube history.

catt fetches videos without signing in, so YouTube never learns they were
watched. With --mark-watched, once playback has started catt asks yt-dlp to
report the video as watched, using the cookies of a browser where the user is
signed in to YouTube. Only that request uses the cookies: the video itself is
still fetched anonymously.
"""

import re

import yt_dlp
from yt_dlp.cookies import SUPPORTED_BROWSERS
from yt_dlp.cookies import SUPPORTED_KEYRINGS

# Same syntax as yt-dlp's --cookies-from-browser:
# BROWSER[+KEYRING][:PROFILE][::CONTAINER]
_SPEC = re.compile(
    r"(?P<browser>[^+:]+)(?:\+(?P<keyring>[^:]+))?"
    r"(?::(?!:)(?P<profile>.+?))?(?:::(?P<container>.+))?$"
)
# Cookies YouTube sets only for signed-in users.
_LOGIN_COOKIES = {"SAPISID", "__Secure-3PAPISID", "LOGIN_INFO"}
# Chromium-based browsers on Linux encrypt cookies with a key kept in the
# desktop's keyring. yt-dlp guesses which keyring from the desktop
# environment, which fails outside GNOME/KDE (e.g. Hyprland, Sway, i3): if no
# keyring was given, these are tried in turn.
_FALLBACK_KEYRINGS = ("GNOMEKEYRING", "KWALLET6", "KWALLET5", "KWALLET")


def parse_browser(spec):
    """Turn "BROWSER[+KEYRING][:PROFILE][::CONTAINER]" into yt-dlp's
    cookiesfrombrowser tuple. Raises ValueError if it is not valid."""
    match = _SPEC.match((spec or "").strip())
    browser = match["browser"].strip().lower() if match else ""
    if browser not in SUPPORTED_BROWSERS:
        raise ValueError(
            "Unknown browser '{}' (valid: {})".format(
                browser or spec, ", ".join(sorted(SUPPORTED_BROWSERS))
            )
        )
    keyring = match["keyring"].strip().upper() if match["keyring"] else None
    if keyring and keyring not in SUPPORTED_KEYRINGS:
        raise ValueError(
            "Unknown keyring '{}' (valid: {})".format(
                match["keyring"], ", ".join(sorted(SUPPORTED_KEYRINGS)).lower()
            )
        )
    if match["container"] and browser != "firefox":
        raise ValueError("Containers (::CONTAINER) are only supported for firefox")
    return (browser, match["profile"], keyring, match["container"])


class _Logger:
    def __init__(self):
        self.problems = []

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg, only_once=False):
        self.problems.append(msg)

    def error(self, msg):
        self.problems.append(msg)


def _open(browser, **options):
    """A YoutubeDL with the browser's cookies, its logger, and whether they
    belong to a signed-in YouTube session."""
    logger = _Logger()
    ydl = yt_dlp.YoutubeDL(
        {
            "quiet": True,
            "no_warnings": False,
            "skip_download": True,
            "cookiesfrombrowser": browser,
            "logger": logger,
            **options,
        }
    )
    try:
        signed_in = any(
            c.domain.endswith("youtube.com") and c.name in _LOGIN_COOKIES
            for c in ydl.cookiejar
        )
    except Exception as e:
        ydl.close()
        raise RuntimeError(
            "cannot read the cookies of {}: {}".format(
                browser[0], str(e).removeprefix("ERROR: ")
            )
        )
    return ydl, logger, signed_in


def _cannot_decrypt(logger):
    return any("decrypt" in p or "keyring" in p.lower() for p in logger.problems)


def open_session(browser, **options):
    """A YoutubeDL with the cookies of `browser` (a parse_browser() tuple), its
    logger, and whether they are of a signed-in YouTube session."""
    ydl, logger, signed_in = _open(browser, **options)
    if not signed_in and browser[2] is None and _cannot_decrypt(logger):
        for keyring in _FALLBACK_KEYRINGS:
            ydl.close()
            ydl, logger, signed_in = _open(
                browser[:2] + (keyring,) + browser[3:], **options
            )
            if signed_in:
                break
    return ydl, logger, signed_in


def _report_as_music(ydl):
    """Make yt-dlp mark videos as the YouTube Music website does."""
    extractor = ydl.get_info_extractor("Youtube")
    download = extractor._download_webpage

    def download_as_music(url, *args, **kwargs):
        if "/api/stats/" in str(url):
            url += "&c=WEB_REMIX"
        return download(url, *args, **kwargs)

    extractor._download_webpage = download_as_music


def mark_watched(video_id, browser, music=False):
    """Mark a YouTube video as watched for the account signed in to `browser`
    (a parse_browser() tuple); with `music`, as listened to in YouTube Music, which
    has its own history. Raises RuntimeError saying why it failed."""
    options = {"mark_watched": True}
    if music:
        options["extractor_args"] = {"youtube": {"player_client": ["web_music"]}}
    ydl, logger, signed_in = open_session(browser, **options)
    with ydl:
        if music:
            _report_as_music(ydl)
        if not signed_in:
            reason = "not signed in to YouTube in {}".format(browser[0])
            if _cannot_decrypt(logger):
                reason += (
                    " (its cookies could not be decrypted: is the keyring unlocked,"
                    " and for GNOME keyring, the secretstorage package installed?)"
                )
            raise RuntimeError(reason)
        try:
            ydl.extract_info(
                "https://{}.youtube.com/watch?v={}".format(
                    "music" if music else "www", video_id
                ),
                download=False,
                process=False,
            )
        except yt_dlp.utils.DownloadError as e:
            raise RuntimeError(str(e).removeprefix("ERROR: "))
    failed = [p for p in logger.problems if "mark" in p.lower()]
    if failed:
        raise RuntimeError(failed[0].removeprefix("WARNING: "))
