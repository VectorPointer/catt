"""Casting local files the Chromecast cannot play as they are.

The default receiver only plays a few containers and codecs: MP4/WebM with
H.264 (up to 1080p30 or 720p60), VP8/VP9, AAC/MP3/Opus/Vorbis. Files such as
MKVs with HEVC video, 10-bit H.264, AC3/DTS audio or PGS subtitles fail to load
or play without sound.

For those, ffmpeg turns the file into an HLS stream (see HQStream), copying the
tracks the Chromecast can decode and converting the rest:

- video: copied if H.264 within the Chromecast's limits, otherwise encoded to
  H.264 on the GPU (VAAPI) when possible, or with x264;
- audio: the chosen track, copied if AAC stereo, otherwise converted to it;
- subtitles: text tracks (SRT, ASS...) are extracted to WebVTT and loaded as
  subtitles; image tracks (PGS, VobSub) are burned into the picture.

Audio and subtitle tracks can be chosen by language, number or name.
"""

import json
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import List
from typing import Optional

from .captions import text_track
from .error import FormatError
from .hq_stream import _die_with_parent
from .hq_stream import main_error
from .hq_stream import SEGMENT_SECONDS
from .hq_stream import HQStream

TEXT_SUB_CODECS = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"}
IMAGE_SUB_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}
# Containers the Chromecast plays directly when their tracks are compatible.
DIRECT_CONTAINERS = {".mp4", ".m4v", ".webm"}
H264_PROFILES = {"Baseline", "Constrained Baseline", "Main", "High"}
VAAPI_DEVICE = os.environ.get("CATT_VAAPI_DEVICE", "/dev/dri/renderD128")
# Extracting subtitles reads the whole file.
SUBS_TIMEOUT = 300
SUBS_OFF = {"off", "no", "none", "0"}

# ISO 639-1 codes and common names -> the ISO 639-2 codes used in MKV/MP4 files.
_LANGUAGES = {
    "ar": ("ara",), "ca": ("cat",), "cs": ("ces", "cze"), "da": ("dan",),
    "de": ("deu", "ger"), "el": ("ell", "gre"), "en": ("eng",), "es": ("spa",),
    "eu": ("eus", "baq"), "fi": ("fin",), "fr": ("fra", "fre"), "gl": ("glg",),
    "he": ("heb",), "hi": ("hin",), "hu": ("hun",), "id": ("ind",),
    "it": ("ita",), "ja": ("jpn",), "ko": ("kor",), "nl": ("nld", "dut"),
    "no": ("nor", "nob", "nno"), "pl": ("pol",), "pt": ("por",),
    "ro": ("ron", "rum"), "ru": ("rus",), "sv": ("swe",), "th": ("tha",),
    "tr": ("tur",), "uk": ("ukr",), "vi": ("vie",), "zh": ("zho", "chi"),
}  # fmt: skip
_NAMES = {
    "spanish": "es", "español": "es", "espanol": "es", "castellano": "es",
    "english": "en", "inglés": "en", "ingles": "en",
    "japanese": "ja", "japonés": "ja", "japones": "ja",
    "catalan": "ca", "català": "ca", "catalán": "ca",
    "french": "fr", "francés": "fr", "german": "de", "alemán": "de",
    "italian": "it", "italiano": "it", "portuguese": "pt", "portugués": "pt",
    "korean": "ko", "coreano": "ko", "chinese": "zh", "chino": "zh",
}  # fmt: skip


@dataclass
class Track:
    index: int  # stream index in the file
    number: int  # 1-based among the tracks of its kind
    codec: str
    language: str = ""
    title: str = ""
    channels: int = 0
    default: bool = False
    forced: bool = False

    @classmethod
    def from_stream(cls, stream, number):
        tags = {k.lower(): v for k, v in (stream.get("tags") or {}).items()}
        disposition = stream.get("disposition") or {}
        return cls(
            index=stream["index"],
            number=number,
            codec=stream.get("codec_name") or "?",
            language=(tags.get("language") or "").lower(),
            title=tags.get("title") or "",
            channels=stream.get("channels") or 0,
            default=bool(disposition.get("default")),
            forced=bool(disposition.get("forced")),
        )

    @property
    def is_image(self):
        return self.codec in IMAGE_SUB_CODECS

    @property
    def label(self):
        parts = [self.language or "und", self.codec.upper()]
        if self.channels:
            parts.append(_channels(self.channels))
        if self.title:
            parts.append('"{}"'.format(self.title))
        flags = [
            f for f, on in (("default", self.default), ("forced", self.forced)) if on
        ]
        if flags:
            parts.append("({})".format(", ".join(flags)))
        return "{}: {}".format(self.number, " · ".join(parts))

    def matches(self, pref):
        """Does this track match a user preference (number, language or name)?"""
        if pref.isdigit():
            return int(pref) == self.number
        code = _NAMES.get(pref, pref)
        if self.language and (
            self.language == code or self.language in _LANGUAGES.get(code, ())
        ):
            return True
        return len(pref) > 2 and pref in self.title.lower()


def _channels(n):
    return {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(n, "{}ch".format(n))


def parse_prefs(value):
    """'ja,es' -> ['ja', 'es']: tracks to try, in order of preference."""
    if not value:
        return []
    return [p.strip().lower() for p in str(value).split(",") if p.strip()]


def pick(tracks, prefs, allow_off=False):
    """Pick the first track matching the preferences.

    Returns (matched, track): matched is False if no preference matched (or
    there were none), so the caller falls back to its default. For subtitles
    (allow_off), a preference such as 'off' picks no track.
    """
    for pref in prefs:
        if allow_off and pref in SUBS_OFF:
            return True, None
        for track in tracks:
            if track.matches(pref):
                return True, track
    return False, None


def probe(path, options=(), errors=None):
    """ffprobe's view of the file's streams and format, or None. The cause is added
    to the list `errors`."""
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error", "-print_format", "json",
                "-show_streams", "-show_format", *options, str(path),
            ],
            capture_output=True, check=True, timeout=60,
        ).stdout  # fmt: skip
        return json.loads(out)
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        if errors is not None:
            if isinstance(e, subprocess.TimeoutExpired):
                errors.append("it takes too long to answer")
            else:
                stderr = getattr(e, "stderr", None) or b""
                errors.append(main_error(stderr.decode(errors="replace")))
        return None


def _fps(stream):
    for key in ("avg_frame_rate", "r_frame_rate"):
        num, _, den = (stream.get(key) or "").partition("/")
        try:
            fps = float(num) / float(den or 1)
        except (ValueError, ZeroDivisionError):
            continue
        if fps > 0:
            return fps
    return 0.0


def _fit(width, height, box_w, box_h):
    """Largest even size within box_w x box_h keeping the aspect ratio."""
    if width <= box_w and height <= box_h:
        return None
    scale = min(box_w / width, box_h / height)
    return int(width * scale) // 2 * 2, int(height * scale) // 2 * 2


@dataclass
class Plan:
    path: str
    video: dict
    audios: List[Track]
    subs: List[Track]
    audio: Optional[Track]
    sub: Optional[Track]
    duration: Optional[float]
    subs_off: bool = False
    copy_video: bool = True
    copy_audio: bool = True
    direct: bool = True
    scale_to: Optional[tuple] = None
    warnings: List[str] = field(default_factory=list)
    # Where the sound is, if it is not with the video, and the options to read it.
    audio_path: Optional[str] = None
    audio_args: List[str] = field(default_factory=list)

    def add_audio(self, path, info, args):
        """Take the sound from another file."""
        streams = (info or {}).get("streams") or []
        sounds = [s for s in streams if s.get("codec_type") == "audio"]
        if sounds:
            self.audio = Track.from_stream(sounds[0], 1)
            self.audios = [self.audio]
            self.copy_audio = _can_copy_audio(self.audio)
            self.audio_path, self.audio_args = path, args

    @property
    def burn_subs(self):
        return self.sub is not None and self.sub.is_image

    @property
    def needs_processing(self):
        return not self.direct

    @property
    def converts(self):
        return not self.copy_video or (self.audio is not None and not self.copy_audio)

    @property
    def description(self):
        v = self.video
        w, h = self.scale_to or (v.get("width"), v.get("height"))
        codec = (v.get("codec_name") or "?").upper()
        if self.copy_video:
            video = "{}x{} H.264".format(w, h)
        else:
            video = "{} → {}x{} H.264".format(codec, w, h)
        parts = [video]
        if self.audio:
            name = self.audio.language or "audio {}".format(self.audio.number)
            if self.copy_audio:
                parts.append("{} AAC".format(name))
            else:
                parts.append(
                    "{} {} → AAC".format(
                        name,
                        self.audio.codec.upper() + " " + _channels(self.audio.channels),
                    )
                )
        if self.sub:
            name = self.sub.language or "subs {}".format(self.sub.number)
            parts.append(
                "{} subtitles{}".format(name, " (burned in)" if self.burn_subs else "")
            )
        return " + ".join(parts)


def _can_copy_audio(audio):
    return audio is None or (audio.codec == "aac" and audio.channels <= 2)


def make_plan(path, info, audio_pref=None, subs_pref=None, external_subs=False,
              container=None):  # fmt: skip
    """Decide how to cast a local video file. `container`: its real extension, if
    the path may lack it.

    Returns None if it isn't a video ffprobe understands (images, audio files),
    which are then cast as they are.
    """
    streams = (info or {}).get("streams") or []
    videos = [
        s
        for s in streams
        if s.get("codec_type") == "video"
        and not (s.get("disposition") or {}).get("attached_pic")
    ]
    if not videos:
        return None
    video = videos[0]
    audios = [
        Track.from_stream(s, n)
        for n, s in enumerate((s for s in streams if s.get("codec_type") == "audio"), 1)
    ]
    subs = [
        Track.from_stream(s, n)
        for n, s in enumerate(
            (s for s in streams if s.get("codec_type") == "subtitle"), 1
        )
    ]
    try:
        duration = float(info["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        duration = None

    warnings = []
    audio_prefs, subs_prefs = parse_prefs(audio_pref), parse_prefs(subs_pref)
    matched, audio = pick(audios, audio_prefs)
    if not matched:
        if audio_prefs and audios:
            warnings.append(
                "No audio track matches '{}', using the default one".format(audio_pref)
            )
        audio = next((a for a in audios if a.default), audios[0] if audios else None)
    matched, sub = pick(
        [s for s in subs if s.codec in TEXT_SUB_CODECS | IMAGE_SUB_CODECS],
        subs_prefs,
        allow_off=True,
    )
    subs_off = matched and sub is None
    if not matched:
        if subs_prefs and subs:
            warnings.append(
                "No subtitle track matches '{}', using the default".format(subs_pref)
            )
        # Like most players: subtitles flagged as forced (signs, foreign
        # dialogue) or default. A subtitle file next to the video wins.
        sub = None
        if not external_subs:
            sub = next((s for s in subs if s.forced), None) or next(
                (s for s in subs if s.default), None
            )

    width, height = video.get("width") or 0, video.get("height") or 0
    fps = _fps(video)
    # Regular Chromecasts decode 1080p30 and 720p60, but not 1080p60.
    box = (1920, 1080) if fps <= 31 else (1280, 720)
    scale_to = _fit(width, height, *box) if width and height else None
    h264_ok = (
        video.get("codec_name") == "h264"
        and video.get("pix_fmt") in ("yuv420p", "yuvj420p")
        and video.get("profile") in H264_PROFILES
        and scale_to is None
        and (video.get("level") or 0) <= 42
    )
    vp9_ok = video.get("codec_name") in ("vp8", "vp9") and scale_to is None
    burn = sub is not None and sub.is_image
    copy_video = h264_ok and not burn
    copy_audio = _can_copy_audio(audio)

    ext = Path(path).suffix.lower() if container is None else container
    direct_audio = audio is None or (
        audio.codec in ("aac", "mp3", "opus", "vorbis") and audio.channels <= 2
    )
    direct = (
        ext in DIRECT_CONTAINERS
        and (h264_ok or (ext == ".webm" and vp9_ok))
        and direct_audio
        # Players pick the file's first audio track.
        and (audio is None or audio is audios[0])
        and sub is None
    )
    return Plan(
        path=str(path),
        video=video,
        audios=audios,
        subs=subs,
        audio=audio,
        sub=sub,
        duration=duration,
        subs_off=subs_off,
        copy_video=copy_video,
        copy_audio=copy_audio,
        direct=direct,
        scale_to=scale_to,
        warnings=warnings,
    )


def _vaapi_available():
    return os.path.exists(VAAPI_DEVICE) and os.access(VAAPI_DEVICE, os.R_OK | os.W_OK)


class LocalStream(HQStream):
    """Serves a local file as HLS, converting what the Chromecast can't play."""

    def __init__(self, plan, local_ip, port):
        super().__init__(None, None, local_ip, port, duration=plan.duration)
        self.plan = plan
        self._encoder = None
        # Subtitle tracks for the device, and the one to show at first.
        self.tracks = []
        self.active_track = None
        self._extractor = None
        self._subs_error = None

    @property
    def description(self):
        return self.plan.description

    def _wait_until_available(self):
        pass

    def _input_args(self):
        """ffmpeg options to read the video."""
        return []

    def _inputs(self):
        args = [*self._input_args(), "-i", self.plan.path]
        if self.plan.audio_path:
            args += [*self.plan.audio_args, "-i", self.plan.audio_path]
        return args

    def _encoders(self):
        if self.plan.copy_video:
            return ["copy"]
        encoders = []
        if _vaapi_available():
            if not self.plan.burn_subs:
                encoders.append("vaapi")
            encoders.append("vaapi-upload")
        return encoders + ["x264"]

    def _video_args(self, encoder):
        plan = self.plan
        v = plan.video
        gop = str(max(1, round((_fps(v) or 25) * SEGMENT_SECONDS)))
        if encoder == "copy":
            return [
                "-map", "0:{}".format(v["index"]), "-c:v", "copy",
                # See HQStream: SPS/PPS on every keyframe, for seeking.
                "-bsf:v", "h264_mp4toannexb,dump_extra=freq=keyframe",
            ]  # fmt: skip

        args = []
        if encoder == "vaapi":
            args += [
                "-hwaccel", "vaapi", "-hwaccel_device", VAAPI_DEVICE,
                "-hwaccel_output_format", "vaapi",
            ]  # fmt: skip
        elif encoder == "vaapi-upload":
            args += [
                "-init_hw_device",
                "vaapi=va:" + VAAPI_DEVICE,
                "-filter_hw_device",
                "va",
            ]
        args += self._inputs()

        filters = []
        if encoder == "vaapi":
            size = ":w={}:h={}".format(*plan.scale_to) if plan.scale_to else ""
            filters.append("scale_vaapi=format=nv12" + size)
        else:
            if plan.scale_to:
                filters.append("scale={}:{}".format(*plan.scale_to))
            filters.append(
                "format=nv12" if encoder == "vaapi-upload" else "format=yuv420p"
            )
            if encoder == "vaapi-upload":
                filters.append("hwupload")

        if plan.burn_subs:
            # Image subtitles are drawn at the bottom centre of the picture
            # (PGS ones cover the whole frame anyway).
            graph = "[0:{}][0:{}]overlay=(W-w)/2:H-h:eof_action=pass,{}[v]".format(
                v["index"], plan.sub.index, ",".join(filters)
            )
            args += ["-filter_complex", graph, "-map", "[v]"]
        else:
            args += ["-map", "0:{}".format(v["index"]), "-vf", ",".join(filters)]

        if encoder == "x264":
            args += [
                "-c:v", "libx264", "-preset", "superfast", "-crf", "21",
                "-maxrate", "12M", "-bufsize", "24M",
                "-profile:v", "high", "-level:v", "4.1",
            ]  # fmt: skip
        else:
            args += [
                "-c:v", "h264_vaapi", "-rc_mode", "VBR", "-b:v", "8M",
                "-maxrate", "12M", "-profile:v", "high", "-level", "41",
            ]  # fmt: skip
        return args + ["-g", gop, "-bsf:v", "dump_extra=freq=keyframe"]

    def _ffmpeg_args(self):
        args = self._video_args(self._encoder)
        if self._encoder == "copy":
            args = self._inputs() + args
        audio = self.plan.audio
        if audio is not None:
            source = 1 if self.plan.audio_path else 0
            args += ["-map", "{}:{}".format(source, audio.index)]
            if self.plan.copy_audio:
                args += ["-c:a", "copy"]
            else:
                args += ["-c:a", "aac", "-b:a", "192k", "-ac", "2"]
        return args + ["-max_muxing_queue_size", "4096"]

    def start(self):
        errors = []
        for encoder in self._encoders():
            self._encoder = encoder
            try:
                super().start()
                break
            except FormatError as e:
                errors.append("{}: {}".format(encoder, e))
        else:
            raise FormatError("; ".join(errors))
        self._offer_subs()

    @staticmethod
    def _subs_file(sub):
        return "subs{}.vtt".format(sub.number)

    def _offer_subs(self):
        """Every text subtitle track of the file, to switch between them."""
        plan = self.plan
        subs = [s for s in plan.subs if s.codec in TEXT_SUB_CODECS]
        if not subs or plan.burn_subs:
            return
        # The whole file has to be read: only wait for it if one is shown.
        extracting = threading.Thread(target=self._extract_subs, args=(subs,))
        extracting.daemon = True
        extracting.start()
        if plan.sub is not None:
            extracting.join()
            if self._subs_error:
                plan.warnings.append(
                    "Could not extract the subtitles: " + self._subs_error
                )
                return
            self.active_track = plan.sub.number
        for sub in subs:
            self._on_request[self._subs_file(sub)] = extracting.join
            language = sub.language or "und"
            self.tracks.append(
                text_track(
                    sub.number,
                    "http://{}:{}/{}".format(
                        self.local_ip, self.port, self._subs_file(sub)
                    ),
                    "{} ({})".format(sub.title, language) if sub.title else language,
                    language,
                )
            )

    def _extract_subs(self, subs):
        folder = os.path.join(self._dir, "subs")
        try:
            os.mkdir(folder)
            cmd = [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-i", self.plan.path,
            ]  # fmt: skip
            for sub in subs:
                cmd += ["-map", "0:{}".format(sub.index), "-c:s", "webvtt"]
                cmd += ["-f", "webvtt", os.path.join(folder, self._subs_file(sub))]
            # Killed with this process, as its thread ends then.
            process = subprocess.Popen(
                cmd, stderr=subprocess.PIPE, preexec_fn=_die_with_parent
            )
            self._extractor = process
            try:
                _, stderr = process.communicate(timeout=SUBS_TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
            if process.returncode != 0:
                self._subs_error = stderr.decode(errors="replace").strip() or (
                    "exit code {}".format(process.returncode)
                )
                return
            for sub in subs:
                name = self._subs_file(sub)
                os.replace(os.path.join(folder, name), os.path.join(self._dir, name))
        except (subprocess.SubprocessError, OSError, TypeError) as e:
            # TypeError: stopped meanwhile (there is no self._dir).
            self._subs_error = str(e)

    def stop(self):
        if self._extractor and self._extractor.poll() is None:
            self._extractor.kill()
        super().stop()


def tracks_summary(path):
    """Human readable list of a file's audio and subtitle tracks."""
    info = probe(path)
    if info is None:
        raise FormatError("Could not read the file (is ffprobe installed?)")
    plan = make_plan(path, info)
    if plan is None:
        raise FormatError("No video track found")
    lines = ["Audio:"]
    lines += ["  " + a.label for a in plan.audios] or ["  (none)"]
    lines.append("Subtitles:")
    lines += [
        "  " + s.label + ("" if s.codec in TEXT_SUB_CODECS else " [burned in]")
        for s in plan.subs
    ] or ["  (none)"]
    return "\n".join(lines)
