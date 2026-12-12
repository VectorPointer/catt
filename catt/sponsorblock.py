"""Skip sponsored and other unwanted segments of YouTube videos.

Segments come from SponsorBlock (https://sponsor.ajay.app), a crowdsourced
database. Lookups use the privacy preserving endpoint: only the first
characters of the SHA-256 hash of the video id are sent, and the matching
video is picked locally from the results.

Like the SponsorBlock browser extension, each category has an action:

    auto    skip it automatically the first time playback enters it; if you
            seek back into it, it is offered as "manual" instead
    manual  offer to skip it (the "next" button of media widgets / media keys)
    off     ignore it
"""

import hashlib
import json

import requests

API_URL = "https://sponsor.ajay.app/api/skipSegments/{}"
HASH_PREFIX_LENGTH = 4
TIMEOUT = 5

# Category ids and names as used by SponsorBlock.
CATEGORIES = {
    "sponsor": "Sponsor",
    "selfpromo": "Unpaid/Self Promotion",
    "interaction": "Interaction Reminder",
    "intro": "Intermission/Intro Animation",
    "outro": "Endcards/Credits",
    "preview": "Preview/Recap",
    "hook": "Hook/Greetings",
    "music_offtopic": "Music: Non-Music Section",
    "filler": "Tangents/Jokes",
}
ACTIONS = ("auto", "manual", "off")
# Sponsors are skipped automatically; everything else just gets a skip button.
DEFAULT_ACTIONS = {cat: "manual" for cat in CATEGORIES}
DEFAULT_ACTIONS["sponsor"] = "auto"

# Segments shorter than this are not worth a seek (and its rebuffering).
MIN_SEGMENT = 1.0


class Segment:
    def __init__(self, start, end, category, action):
        self.start = start
        self.end = end
        self.categories = [category]
        self.action = action
        self.skipped = False

    @property
    def name(self):
        return " + ".join(CATEGORIES.get(c, c) for c in self.categories)

    @property
    def category(self):
        return "+".join(self.categories)


def _merge(segments):
    """Merge overlapping or touching segments with the same action, so one seek
    skips them all."""
    merged = []
    for seg in sorted(segments, key=lambda s: s.start):
        last = merged[-1] if merged else None
        if last and last.action == seg.action and seg.start <= last.end + 0.5:
            last.end = max(last.end, seg.end)
            for cat in seg.categories:
                if cat not in last.categories:
                    last.categories.append(cat)
        else:
            merged.append(seg)
    return merged


def parse_actions(value):
    """Parse "cat=action,..." over the defaults. "all=action" sets every category."""
    actions = dict(DEFAULT_ACTIONS)
    for item in (value or "").split(","):
        item = item.strip()
        if not item:
            continue
        cat, sep, action = item.partition("=")
        cat, action = cat.strip(), action.strip()
        if not sep or action not in ACTIONS:
            raise ValueError(
                "Invalid SponsorBlock action '{}': use category=auto|manual|off".format(
                    item
                )
            )
        if cat == "all":
            actions = {c: action for c in CATEGORIES}
        elif cat in CATEGORIES:
            actions[cat] = action
        else:
            raise ValueError(
                "Unknown SponsorBlock category '{}' (valid: all, {})".format(
                    cat, ", ".join(CATEGORIES)
                )
            )
    return actions


def fetch_segments(video_id, actions=None):
    """Segments of a YouTube video for the categories that are not "off",
    sorted and merged. Returns an empty list if the video has none. Raises
    requests.RequestException if SponsorBlock cannot be reached."""
    actions = actions or DEFAULT_ACTIONS
    wanted = [cat for cat, action in actions.items() if action != "off"]
    if not wanted:
        return []
    prefix = hashlib.sha256(video_id.encode()).hexdigest()[:HASH_PREFIX_LENGTH]
    resp = requests.get(
        API_URL.format(prefix),
        params={"categories": json.dumps(wanted), "actionTypes": json.dumps(["skip"])},
        timeout=TIMEOUT,
    )
    if resp.status_code == 404:
        return []
    resp.raise_for_status()

    segments = []
    for video in resp.json():
        if video.get("videoID") != video_id:
            continue
        for seg in video.get("segments", []):
            if seg.get("actionType", "skip") != "skip":
                continue
            start, end = seg["segment"]
            category = seg["category"]
            if end - start >= MIN_SEGMENT and category in wanted:
                segments.append(Segment(start, end, category, actions[category]))
    return _merge(segments)


class Skipper:
    """Decides what to do about segments, given the playback position.

    Call update() as playback progresses: it says when to skip a segment
    automatically, and keeps ``active`` set to the segment being played when it
    is only offered (manual, or an "auto" one that was already skipped and the
    user went back to on purpose). take_active() is for the "skip" button.
    """

    # Ignore the last moment of a segment: seeking there would only rebuffer.
    END_TOLERANCE = 0.5

    def __init__(self, segments):
        self.segments = segments
        self.active = None
        self._current = None

    def _containing(self, position):
        for seg in self.segments:
            if seg.start <= position < seg.end - self.END_TOLERANCE:
                return seg
        return None

    def update(self, position):
        """Returns ("skip", seg) when seg must be skipped now, ("offer", seg)
        when playback just entered a segment that is only offered, or None."""
        seg = self._containing(position)
        entered = seg is not None and seg is not self._current
        self._current = seg
        if seg is None:
            self.active = None
            return None
        if entered and seg.action == "auto" and not seg.skipped:
            seg.skipped = True
            self._current = self.active = None
            return ("skip", seg)
        self.active = seg
        return ("offer", seg) if entered else None

    def take_active(self):
        """The offered segment the user asked to skip, or None."""
        seg, self.active = self.active, None
        if seg:
            seg.skipped = True
        return seg

    def seconds_until_change(self, position):
        """Seconds until playback enters or leaves a segment, or None."""
        if self._current:
            return max(0.0, self._current.end - self.END_TOLERANCE - position)
        upcoming = [s.start - position for s in self.segments if s.start > position]
        return min(upcoming) if upcoming else None
