"""The lyrics and subtitles of what is being cast, for other programs to show and
choose (e.g. a desktop widget).

- How to show lyrics is a setting (`catt lyrics MODE`), read while casting: a
  change applies at once to the song being played.
- `now-playing.json`, in the runtime directory, says what there is to choose from.
  Subtitle tracks are switched with `catt subs`.
"""

import json
import os
import re
import threading
import time

from . import instances
from . import resume

# auto: full screen for songs without a video. under: also as subtitles of the
# others. video: never full screen. video-under: the same, and as subtitles.
# karaoke: always full screen.
MODES = ("auto", "under", "video", "video-under", "karaoke")
UNDER = {"auto": "under", "video": "video-under"}
OLD_MODES = {"off": "video"}
DEFAULT_MODE = "auto"

# Of the lyrics, by hand (seconds).
MAX_DELAY = 60

LYRICS_TRACK = 1000
# Automatic captions, offered besides those in the language of the video.
AUTO_LANGUAGES = ("en", "es")
AUTO_TRACKS = 500
# Two lines that start further apart than this (seconds) are not shown together.
PAIR_GAP = 5
SETTLE_TIME = 5
TEXT_STYLE = {
    "backgroundColor": "#00000000",
    "foregroundColor": "#FFFFFFFF",
    "edgeType": "OUTLINE",
    "edgeColor": "#000000FF",
}


def _mode_path():
    return resume.state_dir() / "lyrics-mode"


def get_mode():
    try:
        mode = _mode_path().read_text().strip()
    except OSError:
        return DEFAULT_MODE
    mode = OLD_MODES.get(mode, mode)
    return mode if mode in MODES else DEFAULT_MODE


def is_under(mode):
    """Whether it shows the lyrics as subtitles."""
    return mode in UNDER.values()


def with_lyrics(mode, shown):
    """The same mode, with the lyrics as subtitles or without them."""
    plain = next((m for m, under in UNDER.items() if under == mode), mode)
    return UNDER.get(plain, "under") if shown else plain


def set_mode(mode):
    _replace(_mode_path(), OLD_MODES.get(mode, mode) + "\n")


def _delays_path():
    return resume.state_dir() / "lyrics-delays.json"


def _delays():
    try:
        known = json.loads(_delays_path().read_text())
        return {str(k): float(v) for k, v in known.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def get_delay(video_id):
    """Seconds that the user wants the lyrics of a video to come later."""
    return _delays().get(video_id, 0.0) if video_id else 0.0


def set_delay(video_id, seconds):
    delays = _delays()
    delays.pop(video_id, None)
    seconds = round(max(-MAX_DELAY, min(MAX_DELAY, seconds)), 2)
    if seconds:
        delays[video_id] = seconds
    _replace(_delays_path(), json.dumps(delays))
    return seconds


def _replace(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".{}.tmp".format(os.getpid()))
    tmp.write_text(text)
    tmp.replace(path)


def text_track(track_id, url, name, language="und"):
    """A subtitle track, as the Chromecast wants it."""
    return {
        "trackId": track_id,
        "trackContentId": url,
        "language": language,
        "subtype": "SUBTITLES",
        "type": "TEXT",
        "trackContentType": "text/vtt",
        "name": name,
    }


def track_name(name):
    """Of a YouTube track: '[ja-8yztapuhZMQ] Japanese - Japanese' -> 'Japanese'."""
    match = re.match(r"\[(.*?)\] ?(.*)", name)
    if not match:
        return name
    parts = match[2].split(" - ")
    return parts[0] if len(set(parts)) == 1 and parts[0] else match[2] or match[1]


def original_language(info):
    """Of a YouTube video ("en"), or None if it isn't known."""
    formats = info.get("formats") or ()
    for f in formats:
        if f.get("language") and (f.get("language_preference") or 0) > 0:
            return f["language"].split("-")[0]
    spoken = {f["language"].split("-")[0] for f in formats if f.get("language")}
    if len(spoken) != 1:
        spoken = {
            lang[: -len("-orig")]
            for lang in info.get("automatic_captions") or ()
            if lang.endswith("-orig")
        }
    return spoken.pop() if len(spoken) == 1 else None


def auto_tracks(info):
    """The automatic captions of a YouTube video, for the languages without proper
    subtitles. Only what YouTube transcribed from the audio, or from its dubs: it
    refuses (error 429) most requests for its translations."""
    spoken = {
        lang[: -len("-orig")]: formats
        for lang, formats in (info.get("automatic_captions") or {}).items()
        if lang.endswith("-orig")
    }
    original = original_language(info)
    written = {lang.split("-")[0] for lang in info.get("subtitles") or ()}
    result = []
    for lang in dict.fromkeys((original, *AUTO_LANGUAGES)):
        best = next((f for f in spoken.get(lang, ()) if f.get("ext") == "srt"), None)
        if best and lang not in written:
            name = (best.get("name") or lang).replace(" (Original)", "")
            number = AUTO_TRACKS + len(result)
            result.append(
                text_track(number, best["url"], "{} (auto)".format(name), lang)
            )
    return result


def pair_lines(cues):
    """Automatic captions come line by line, each one overlapping the next: show
    them two by two instead. `cues`: [(start, end, text)]."""
    groups = []
    for start, end, text in cues:
        last = groups[-1] if groups else None
        if last and len(last) == 1 and start < min(last[0][1], last[0][0] + PAIR_GAP):
            last.append((start, end, text))
        else:
            groups.append([(start, end, text)])
    result = []
    for group, following in zip(groups, groups[1:] + [None]):
        end = max(cue[1] for cue in group)
        if following:
            end = min(end, following[0][0])
        result.append((group[0][0], end, "\n".join(cue[2] for cue in group)))
    return result


def info_path():
    return instances.runtime_dir() / "now-playing.json"


def published():
    """What is being cast now by any catt, or {}."""
    try:
        info = json.loads(info_path().read_text())
        os.kill(info["pid"], 0)
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return info


class Captions:
    """Publishes the captions of the video being cast, and switches them."""

    def __init__(self, cst):
        self._cst = cst
        self._content_id = None
        self._info = None
        self._wanted = None
        self._lyrics_track = None
        cst.add_media_listener(self)

    def show(self, content_id, tracks=(), lyrics=None, full_screen=False,
             lyrics_track=None, video_id=None):  # fmt: skip
        """`lyrics`: "synced", "plain", "none" (not found), "failed" (it
        could not be known), "searching" or None (not a song).
        `lyrics_track`: which of the tracks are the lyrics."""
        self._lyrics_track = lyrics_track
        self._content_id = content_id
        self._info = {
            "pid": os.getpid(),
            "device": self._cst.cc_name,
            "video_id": video_id,
            "lyrics": lyrics,
            "full_screen": full_screen,
            "lyrics_track": lyrics_track,
            "tracks": [
                # The url has all its text.
                {"id": t["trackId"], "name": t["name"], "url": t.get("trackContentId")}
                for t in tracks
            ],
            "active": self._active(self._cst.media_status),
        }
        self._write()

    @staticmethod
    def _active(status):
        return list(getattr(status, "current_subtitle_tracks", None) or [])

    def new_media_status(self, status):
        if not self._info or status.content_id != self._content_id:
            return
        active = self._active(status)
        if active != self._info["active"]:
            self._info["active"] = active
            self._write()

    def load_media_failed(self, queue_item_id, error_code):
        pass

    def _write(self):
        try:
            _replace(info_path(), json.dumps(self._info))
        except OSError:
            pass

    def enable(self, track_id):
        """Show a subtitle track (None: hide them). Must not be called from a
        listener: it waits for the device."""
        try:
            if track_id is None:
                self._cst.disable_subtitle()
            else:
                self._cst.enable_subtitle(track_id)
        except Exception:
            # The video goes on without them.
            return False
        return True

    @property
    def info(self):
        """What is published, or {}."""
        return self._info or {}

    def choose(self, track_id):
        """Like `enable`, also if the video has just started."""
        self._wanted = track_id
        return self.enable(track_id)

    def settle(self, wanted):
        """Show just this track (None: none) at the start of a video: the device
        turns on one by itself, and may take a moment to do it."""
        self._wanted = wanted
        content_id = self._content_id

        def insist():
            deadline = time.monotonic() + SETTLE_TIME
            while time.monotonic() < deadline and self._content_id == content_id:
                info, wanted = self._info, self._wanted
                if not info or not info["tracks"]:
                    return
                if info["active"] != ([] if wanted is None else [wanted]):
                    self.enable(wanted)
                time.sleep(0.3)

        threading.Thread(target=insist, daemon=True).start()

    def show_lyrics(self, wanted):
        """Turn the lyrics track on or off, leaving other subtitles alone."""
        if not self._info or not any(
            t["id"] == self._lyrics_track for t in self._info["tracks"]
        ):
            return
        self._wanted = self._lyrics_track if wanted else None
        if wanted != (self._lyrics_track in self._info["active"]):
            self.enable(self._wanted)

    def clear(self):
        """Nothing is being cast by this process any more."""
        if not self._info:
            return
        self._info = None
        try:
            if json.loads(info_path().read_text()).get("pid") == os.getpid():
                _replace(info_path(), "{}")
        except (OSError, ValueError):
            pass
