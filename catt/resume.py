"""Remembers where playback of each video was, so it can be resumed later.

Positions are saved periodically while catt blocks on playback, so even if the
process is killed outright, at most a few seconds are lost.
"""

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

MAX_ENTRIES = 100
MAX_QUEUES = 5
# Restart a little before the saved position, to regain context.
REWIND_SECONDS = 5
# Don't bother resuming in the first seconds of a video.
MIN_POSITION = 15
# Something played for less than this was probably cast by mistake: `catt resume`
# goes on with what was playing before.
MIN_PLAYED = 20
# Treat a video as finished (and forget it) this close to its end.
END_MARGIN = 30


def state_dir():
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "catt"


def _store_path():
    return state_dir() / "resume.json"


def _load():
    try:
        with _store_path().open() as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


@contextmanager
def _locked():
    """Serialize read-modify-write cycles between concurrent catt processes."""
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _write(data):
    path = _store_path()
    tmp = path.with_suffix(".{}.tmp".format(os.getpid()))
    with tmp.open("w") as f:
        json.dump(data, f, indent=1)
    tmp.replace(path)


def resume_key(stream, video_url):
    """Stable key for a video: extractor + id when known, so that different
    URLs for the same video (youtu.be, ?si=..., &t=...) share their position."""
    if stream.is_local_file:
        return "file:" + str(Path(video_url).resolve())
    if stream.video_id and stream.extractor:
        return "{}:{}".format(stream.extractor, stream.video_id)
    return video_url


def get_position(key):
    """Saved position to resume from, or None."""
    entry = _load().get(key)
    if not entry:
        return None
    position = entry.get("position") or 0
    if position < MIN_POSITION:
        return None
    return max(0, position - REWIND_SECONDS)


def save(key, url, title, position, duration=None, hq=False, tracks=None,
         queue=None, played=None):  # fmt: skip
    """`queue`: the id of the queue it belongs to (see save_queue), and `played`:
    for how long that has been playing."""
    if duration and position >= duration - END_MARGIN:
        forget(key)
        return
    with _locked():
        _save(key, url, title, position, duration, hq, tracks, queue, played)


def _save(key, url, title, position, duration, hq, tracks, queue, played):
    data = _load()
    data[key] = {
        "url": url,
        "title": title,
        "position": round(position, 1),
        "duration": duration,
        "hq": hq,
        "updated": time.time(),
    }
    if tracks and any(tracks.values()):
        data[key]["tracks"] = tracks
    if queue:
        data[key]["queue"] = queue
    if played is not None:
        data[key]["played"] = round(played)
    if len(data) > MAX_ENTRIES:
        for old in sorted(data, key=lambda k: data[k].get("updated", 0))[:-MAX_ENTRIES]:
            del data[old]
    _write(data)


def forget(key):
    with _locked():
        data = _load()
        if data.pop(key, None) is not None:
            _write(data)


def last():
    """Most recently played unfinished entry, or None."""
    entries = sorted(_load().values(), key=lambda e: e.get("updated", 0), reverse=True)
    for entry in entries:
        if entry.get("played", entry.get("position", 0)) >= MIN_PLAYED:
            return entry
    return entries[0] if entries else None


def _queues_dir():
    return state_dir() / "queues"


def save_queue(queue_id, entries):
    """Remember the videos of a queue, in the order they are played."""
    folder = _queues_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (queue_id + ".json")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries))
    tmp.replace(path)
    saved = sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime)
    for old in saved[:-MAX_QUEUES]:
        old.unlink(missing_ok=True)


def load_queue(queue_id):
    """The videos of a saved queue, or None."""
    try:
        return json.loads((_queues_dir() / (queue_id + ".json")).read_text())
    except (OSError, ValueError, TypeError):
        return None
