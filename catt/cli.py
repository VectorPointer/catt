# -*- coding: utf-8 -*-
import configparser
import random
import re
import signal
import sys
import threading
import time

try:
    from importlib.metadata import version
except ImportError:
    # We're running a Python < 3.8
    from importlib_metadata import version  # type: ignore
from pathlib import Path
from threading import Thread
from urllib.parse import urlparse

import click
import requests

from . import __codename__
from .controllers import CastState
from .controllers import setup_cast
from .controllers import StateFileError
from .controllers import StateMode
from .discovery import cast_ip_exists
from .discovery import get_cast_infos
from .error import CastError
from .error import CattUserError
from .error import CliError
from .error import ExtractionError
from .hq_stream import FULL_REMUX_WAIT
from .hq_stream import HLS_CONTENT_TYPE
from .hq_stream import HLS_MEDIA_INFO
from .hq_stream import HQStream
from .joined import MAX_CROSSFADE
from .local_stream import LocalStream
from . import local_stream
from .error import FormatError
from .http_server import serve_file
from .lyrics import is_song
from .mpris import MprisBridge
from .outage import Outage
from .playqueue import Entry
from .playqueue import fetch_entries
from .playqueue import MAX_ENTRIES
from .playqueue import MIX_ENTRIES
from .playqueue import PlaylistLink
from .playqueue import PlayQueue
from .queue_player import QueuePlayer
from .remote import RemoteServer
from .remote_stream import RemoteStream
from . import remote as remote_page
from . import remote_stream
from . import browser
from . import captions
from . import instances
from . import resume as resume_store
from . import sponsorblock as sponsorblock_api
from . import tunnel
from . import watched
from .resume import resume_key
from .subs_info import SubsInfo
from .util import echo_json
from .util import echo_progress
from .util import echo_started
from .util import echo_status
from .util import echo_thumbnail
from .util import echo_warning
from .util import get_local_ip
from .util import human_time
from .util import hunt_subtitles
from .util import is_ipaddress

CONFIG_DIR = Path(click.get_app_dir("catt"))
CONFIG_PATH = Path(CONFIG_DIR, "catt.cfg")
STATE_PATH = Path(CONFIG_DIR, "state.json")

WAIT_PLAY_TIMEOUT = 30
LOAD_ERROR_GRACE = 2
# Id of a subtitle file next to a video, among the tracks of the video.
EXTERNAL_TRACK = 500

PROGRAM_NAME = "catt"
try:
    VERSION = version(PROGRAM_NAME)
except Exception:
    VERSION = "0.0.0u"


class CattTimeParamType(click.ParamType):
    def convert(self, value, param, ctx):
        try:
            tdesc = [int(x) for x in value.split(":")]
            tlen = len(tdesc)
            if (tlen > 1 and any(t > 59 for t in tdesc)) or tlen > 3:
                raise ValueError
        except ValueError:
            self.fail("{} is not a valid time description.".format(value))

        tdesc.reverse()
        return sum(tdesc[p] * 60**p for p in range(tlen))


CATT_TIME = CattTimeParamType()


class YtdlOptParamType(click.ParamType):
    def convert(self, value, param, ctx):
        if "=" not in value:
            self.fail("{} is not a valid key/value pair.".format(value))

        ykey, yval = value.split("=", 1)
        yval_stripped = yval.strip()
        if yval_stripped.startswith("[") and yval_stripped.endswith("]"):
            inner = yval_stripped[1:-1].strip()
            if inner:
                yval = [item.strip() for item in inner.split(",")]
            else:
                yval = []
        else:
            yval = {"true": True, "false": False}.get(yval_stripped.lower(), yval)
        return (ykey, yval)


YTDL_OPT = YtdlOptParamType()

STREAM_TYPE = click.Choice(["NONE", "BUFFERED", "LIVE"], case_sensitive=False)


def process_url(ctx, param, value: str):
    if value == "-":
        stdin_text = click.get_text_stream("stdin")
        if not stdin_text.isatty():
            value = stdin_text.read().strip()
        else:
            raise CliError("No input received from stdin")
    if "://" not in value:
        if ctx.info_name != "cast":
            raise CliError("Local file not allowed as argument to this command")
        if not Path(value).is_file():
            raise CliError("The chosen file does not exist")
    return value


def process_path(ctx, param, value):
    path = Path(value) if value else None
    if path and (path.is_dir() or not path.parent.exists()):
        raise CliError("The specified path is invalid")
    return path


def process_subtitles(ctx, param, value):
    if not value:
        return None
    pval = urlparse(value).path if "://" in value else value
    if "://" not in value and not pval.lower().endswith((".srt", ".vtt", ".ttml")):
        raise CliError(
            "Invalid subtitle format. Only srt, vtt, and ttml are supported.\n"
            "(Timing, bold/italics, and positioning are honored; other styling is dropped.)"
        )
    if "://" not in value and not Path(value).is_file():
        raise CliError("Subtitles file [{}] does not exist".format(value))
    return value


def process_device(device_desc, aliases):
    """
    Resolve real device name when value is an alias.

    :param device_desc: Can be an ip-address or a name (alias or real name).
    :type device_desc: str
    :param aliases: Dictionary of device aliases and their corresponding real names.
    :type aliases: Dict[str, str]
    """
    if is_ipaddress(device_desc):
        return device_desc
    else:
        if device_desc:
            return aliases.get(device_desc.lower(), device_desc)
        else:
            return device_desc


def fail_if_no_ip(ipaddr):
    if not ipaddr:
        raise CliError("Local IP-address could not be determined")


def create_server_thread(filename, address, port, content_type=None, single_req=False):
    thr = Thread(
        target=serve_file, args=(filename, address, port, content_type, single_req)
    )
    thr.setDaemon(True)
    thr.start()
    return thr


CONTEXT_SETTINGS = dict(help_option_names=["-h", "--help"])


@click.group(context_settings=CONTEXT_SETTINGS)
@click.option("-d", "--device", metavar="NAME_OR_IP", help="Select Chromecast device.")
@click.version_option(
    version=VERSION,
    prog_name=PROGRAM_NAME,
    message="%(prog)s v%(version)s, " + __codename__ + ".",
)
@click.pass_context
def cli(ctx, device):
    device_from_config = ctx.obj["options"].get("device")
    ctx.obj["selected_device"] = process_device(
        device or device_from_config, ctx.obj["aliases"]
    )
    ctx.obj["selected_device_is_from_cli"] = bool(device)


@cli.command(short_help="Send a video to a Chromecast for playing.")
@click.argument("video_url", callback=process_url)
@click.option(
    "-s",
    "--subtitles",
    callback=process_subtitles,
    metavar="SUB",
    help="Specify a subtitles file.",
)
@click.option(
    "-f",
    "--force-default",
    is_flag=True,
    help="Force use of the default Chromecast app (use if a custom app doesn't work).",
)
@click.option(
    "-r",
    "--random-play",
    is_flag=True,
    help="Play random item from playlist, if applicable. With -H, play a "
    "YouTube playlist in random order.",
)
@click.option(
    "--no-subs",
    is_flag=True,
    default=False,
    help="Don't try to load subtitles automatically from the local folder.",
)
@click.option(
    "-n",
    "--no-playlist",
    is_flag=True,
    help="Play only video, if url contains both video and playlist ids.",
)
@click.option(
    "-y",
    "--ytdl-option",
    type=YTDL_OPT,
    multiple=True,
    metavar="OPT",
    help="yt-dlp option. "
    "Should be passed as `-y option=value`, and can be specified multiple times (implies --force-default).",
)
@click.option(
    "-t",
    "--seek-to",
    type=CATT_TIME,
    metavar="TIME",
    help="Start playback at specific timestamp.",
)
@click.option(
    "-l",
    "--title",
    metavar="TITLE",
    help="Specify a title for the media file.",
)
@click.option(
    "-v",
    "--volume",
    type=click.IntRange(0, 100),
    metavar="LVL",
    help="Set volume (0-100).",
)
@click.option(
    "-b",
    "--block",
    is_flag=True,
    help="Keep catt process alive until playback has ended. "
    "Only useful when casting remote files, as catt is already running a server when casting local files. "
    "Exits after playback of single media, except for YouTube playlists with -H.",
)
@click.option(
    "--stream-type",
    type=STREAM_TYPE,
    help="Treat as a live stream or fixed-length video (for debugging).",
)
@click.option(
    "-H",
    "--hq",
    is_flag=True,
    help="High quality: combine the separate HD video and audio tracks (YouTube etc.) "
    "with ffmpeg on this computer and serve them to the Chromecast. "
    "Bypasses the site's own app, so no ads. Keeps catt running during playback "
    "(implies --force-default).",
)
@click.option(
    "--resume",
    is_flag=True,
    help="Continue from where this video was left the last time it was cast "
    "(positions are remembered while catt blocks: with -b, -H or local files).",
)
@click.option(
    "--sponsorblock",
    is_flag=True,
    help="Skip sponsored segments of YouTube videos, as marked on SponsorBlock "
    "(needs catt to keep running: -b or -H).",
)
@click.option(
    "--sb-actions",
    metavar="CAT=ACTION,...",
    help="What to do with each SponsorBlock category: auto (skip it the first "
    "time; offer it if you seek back), manual (offer to skip it with the 'next' "
    "button of media widgets / media keys) or off. Default: sponsor=auto and "
    "manual for the rest (selfpromo, interaction, intro, outro, preview, hook, "
    "music_offtopic, filler); 'all=ACTION' sets every category.",
)
@click.option(
    "--mark-watched",
    metavar="BROWSER[+KEYRING][:PROFILE]",
    help="Once playback starts, mark the YouTube video as watched in your "
    "history, using the cookies of BROWSER (where you are signed in to YouTube), "
    "e.g. brave, firefox or brave+gnomekeyring. Needs the secretstorage package "
    "for Chromium-based browsers on GNOME keyring.",
)
@click.option(
    "--audio-track",
    metavar="LANG|N[,...]",
    help="Local videos: audio track to play, by language (es, ja, spa...), "
    "number or part of its name; comma separated in order of preference, "
    "e.g. 'ja,es'. List them with `catt tracks FILE`.",
)
@click.option(
    "--subs-track",
    metavar="LANG|N|off[,...]",
    help="Local videos: subtitle track to show, like --audio-track; 'off' for "
    "none. Default: the file's forced or default track, or a subtitle file "
    "next to the video.",
)
@click.option(
    "--autoplay",
    is_flag=True,
    help="With -H: when a YouTube playlist (or a YouTube Music song) ends, go on "
    "with the videos YouTube recommends after it, until stopped.",
)
@click.option(
    "--lyrics",
    is_flag=True,
    help="With -H: show the lyrics of the songs cast from YouTube, instead of the "
    "cover if they have no video. Choose how with `catt lyrics`, also while casting.",
)
@click.option(
    "--crossfade",
    type=click.FloatRange(0, MAX_CROSSFADE),
    default=0,
    metavar="SECONDS",
    help="With -H: mix the end of each song of a queue with the start of the next "
    "one. Without it they go one right after the other.",
)
@click.option(
    "--remote",
    is_flag=True,
    help="With -H: serve a web page to control the queue from a phone in the same "
    "network (see `catt remote`).",
)
@click.option(
    "--remote-tunnel",
    is_flag=True,
    help="Like --remote, and make the page available on the internet too, through "
    "Cloudflare (needs `cloudflared`, not an account): for phones that can't connect "
    "to other devices of their network. Only who has the link can use it.",
)
@click.pass_obj
def cast(settings, **kwargs):
    try:
        _cast(settings, **kwargs)
    except Superseded:
        click.echo("Replaced by a newer cast on this device.")
    finally:
        if _RUN["device_id"]:
            instances.release(_RUN["device_id"])


class Superseded(Exception):
    """A newer catt process took over the device before we started playing."""


# State of this process' cast, shared with signal handlers.
_RUN = {"device_id": None, "playing": False, "superseded_at": None}
# Once superseded while playing, keep serving our video until the new one
# replaces it on the device, but no longer than this.
SUPERSEDE_GRACE = 120


def _mark_watched(stream, browser, background):
    """Mark the video as watched in the user's YouTube history."""
    if stream.extractor != "youtube" or not stream.video_id:
        return

    music = is_song(stream.info)

    def run():
        try:
            watched.mark_watched(stream.video_id, browser, music=music)
            click.echo("Marked as watched in your YouTube history.")
        except Exception as e:
            echo_warning("Could not mark as watched on YouTube: {}".format(e))

    if background:
        threading.Thread(target=run, daemon=True).start()
    else:
        run()


def _on_superseded(signum, frame):
    if not _RUN["playing"]:
        raise Superseded()
    _RUN["superseded_at"] = time.monotonic()


def _prepare_hls(hq_stream, verb):
    """Start ffmpeg and wait (a bounded time) for the whole stream to be ready."""
    click.echo("{} {} with ffmpeg...".format(verb, hq_stream.description))
    show = sys.stderr.isatty()

    def on_progress(done):
        echo_progress(done)
        if show:
            click.echo(f"\r  {done:4.0%}", nl=False, err=True)

    try:
        hq_stream.start()
        done = hq_stream.wait_until_remuxed(FULL_REMUX_WAIT, on_progress)
    except BaseException:
        hq_stream.stop()
        raise
    finally:
        if show:
            click.echo("\r" + " " * 8 + "\r", nl=False, err=True)
    if not done:
        echo_warning(
            "{} is taking long, starting playback early: seeking will be "
            "limited to the part ready so far".format(verb)
        )


def _search_page(settings, url, options, error):
    """Look in a page that yt-dlp doesn't support for a video that it does."""
    click.echo("Looking for a video in the page...")
    title, found = remote_stream.find_media(url)
    result = _first_that_works(settings, options, [(u, url) for u in found])
    if not result and _worth_a_browser(url):
        click.echo("Opening the page in a hidden browser...")
        title, found = browser.find_playing(url)
        result = _first_that_works(settings, options, found)
    if not result:
        raise error
    return (title, *result)


def _first_that_works(settings, options, candidates):
    for candidate, referer in candidates:
        ytdl_options = {
            "quiet": True,
            "no_warnings": True,
            "logger": _NoLogger(),
            **dict(options["ytdl_options"] or {}),
            # The site may only serve it to its own pages.
            "http_headers": {
                "Referer": referer,
                "User-Agent": remote_stream.USER_AGENT,
            },
        }
        try:
            return setup_cast(
                settings["selected_device"],
                video_url=candidate,
                **{**options, "ytdl_options": ytdl_options},
            )
        except (ExtractionError, FormatError):
            continue
    return None


def _worth_a_browser(url):
    # yt-dlp knows YouTube better than anyone: if it can't, the video isn't available.
    host = urlparse(url).hostname or ""
    return not re.search(r"(^|\.)(youtube\.com|youtu\.be)$", host)


class _NoLogger:
    def debug(self, message):
        pass

    info = warning = error = debug


def _relay(stream, page_url):
    """How to cast a video without separate HD tracks: (a stream served from here,
    None), or (None, its URL) if the device can play it by itself."""
    info = stream.info
    formats = info and remote_stream.pick_formats(info)
    if not formats:
        return None, None
    fail_if_no_ip(stream.local_ip)
    args = stream.local_ip, stream.port, stream.cookies_for
    try:
        relay = RemoteStream(info, formats, *args)
        better = remote_stream.better_file(page_url, relay)
        if better:
            relay = RemoteStream(info, (better, None), *args)
    except ValueError:
        # Not a video, or there is no ffprobe: let the device try.
        return None, None
    if relay.plan.direct:
        click.echo("Casting {}.".format(relay.description))
        return None, relay.url_of_video
    _prepare_hls(relay, "Converting" if relay.plan.converts else "Remuxing")
    return relay, None


def _cast(
    settings,
    video_url: str,
    subtitles,
    force_default: bool,
    random_play: bool,
    no_subs: bool,
    no_playlist: bool,
    ytdl_option,
    seek_to: str,
    title: str,
    volume: int,
    stream_type: str,
    block: bool = False,
    hq: bool = False,
    resume: bool = False,
    sponsorblock: bool = False,
    sb_actions: str = None,
    mark_watched: str = None,
    audio_track: str = None,
    subs_track: str = None,
    autoplay: bool = False,
    lyrics: bool = False,
    crossfade: float = 0,
    remote: bool = False,
    remote_tunnel: bool = False,
    queue: list = None,
):
    remote = remote or remote_tunnel
    if mark_watched:
        try:
            mark_watched = watched.parse_browser(mark_watched)
        except ValueError as e:
            raise CliError(str(e))
    link = PlaylistLink.parse(video_url) if hq and not no_playlist else None
    if (lyrics or remote) and hq and not link and not title and not subtitles:
        link = PlaylistLink.parse(video_url, single=True)
        if link:
            link.playlist_id = None
            autoplay = False
    if queue:
        # Resuming one: it is the same whatever its playlist has become.
        link = PlaylistLink.parse(video_url, single=True)
    if link and (link.playlist_id or autoplay or lyrics or remote or queue):
        _cast_queue(
            settings,
            link,
            shuffle=random_play,
            autoplay=autoplay,
            ytdl_option=ytdl_option,
            seek_to=seek_to,
            volume=volume,
            resume=resume,
            sponsorblock=sponsorblock,
            sb_actions=sb_actions,
            mark_watched=mark_watched,
            lyrics=lyrics,
            crossfade=crossfade,
            remote=remote,
            remote_tunnel=remote_tunnel,
            saved=queue,
        )
        return
    controller = "default" if force_default or ytdl_option or hq else None
    playlist_playback = False
    remote_url = None
    st_thr = su_thr = subs = hq_stream = None
    options = dict(
        prep="app",
        controller=controller,
        ytdl_options=ytdl_option,
        stream_type=stream_type,
    )
    try:
        cst, stream = setup_cast(
            settings["selected_device"], video_url=video_url, **options
        )
    except ExtractionError as e:
        if not hq:
            raise
        page_title, cst, stream = _search_page(settings, video_url, options, e)
        title = title or page_title
    media_is_image = stream.guessed_content_category == "image"
    local_or_remote = "local" if stream.is_local_file else "remote"

    # Processes that keep running register per device; a new cast on the same
    # device makes the previous one step aside (see instances.py).
    will_track = not media_is_image and (stream.is_local_file or block or hq)
    if will_track:
        _handle_signals()
    _RUN["device_id"] = cst.device_id
    instances.claim(cst.device_id, stay_alive=will_track)

    if stream.is_local_file:
        fail_if_no_ip(stream.local_ip)
        plan = None
        if not media_is_image:
            if not subtitles and not no_subs:
                subtitles = hunt_subtitles(video_url)
            plan = local_stream.make_plan(
                video_url,
                local_stream.probe(video_url),
                audio_track,
                subs_track,
                external_subs=bool(subtitles),
            )
        if plan is not None:
            for warning in plan.warnings:
                echo_warning(warning)
            if plan.subs_off or plan.sub is not None:
                # No subtitles, or the file's own: not a subtitle file next to it.
                subtitles = None
                no_subs = True
        if plan is not None and plan.needs_processing:
            hq_stream = LocalStream(plan, stream.local_ip, stream.port)
            shown = len(plan.warnings)
            _prepare_hls(hq_stream, "Converting" if plan.converts else "Remuxing")
            for warning in plan.warnings[shown:]:
                echo_warning(warning)
        else:
            if (audio_track or subs_track) and plan is None:
                echo_warning("Could not read the file's tracks (is ffprobe installed?)")
            st_thr = create_server_thread(
                video_url,
                stream.local_ip,
                stream.port,
                stream.guessed_content_type,
                single_req=media_is_image,
            )
    elif stream.is_playlist and not (no_playlist and stream.video_id):
        if stream.playlist_length == 0:
            cst.kill(idle_only=True)
            raise CliError("Playlist is empty")
        if not random_play and cst.playlist_capability and stream.playlist_all_ids:
            playlist_playback = True
        else:
            if random_play:
                entry = random.randrange(0, stream.playlist_length)
            else:
                echo_warning("Playlist playback not possible, playing first video")
                entry = 0
            stream.set_playlist_entry(entry)

    if hq and not stream.is_local_file and not playlist_playback and not media_is_image:
        formats = stream.hq_formats
        if formats:
            fail_if_no_ip(stream.local_ip)
            hq_stream = HQStream(
                *formats, stream.local_ip, stream.port, duration=stream.duration,
                level=is_song(stream.info or {}),
            )  # fmt: skip
            _prepare_hls(hq_stream, "Remuxing")
        else:
            hq_stream, remote_url = _relay(stream, video_url)

    key = resume_key(stream, video_url)
    # A link to a moment (YouTube's &t=610s) wins over the saved position.
    if seek_to is None and not playlist_playback and stream.start_time:
        seek_to = stream.start_time
        click.echo("Starting at {} (from the link).".format(human_time(int(seek_to))))
    live = hq_stream is not None and hq_stream.live
    if resume and seek_to is None and not playlist_playback and not live:
        seek_to = resume_store.get_position(key)
        if seek_to:
            click.echo("Resuming at {}.".format(human_time(int(seek_to))))

    tracking = not media_is_image and (stream.is_local_file or block or hq_stream)

    skipper = None
    if sponsorblock and stream.extractor == "youtube" and stream.video_id:
        if not tracking:
            echo_warning("SponsorBlock needs catt to keep running: add -b or -H")
        else:
            try:
                actions = sponsorblock_api.parse_actions(sb_actions)
            except ValueError as e:
                raise CliError(str(e))
            try:
                segments = sponsorblock_api.fetch_segments(stream.video_id, actions)
            except requests.RequestException as e:
                echo_warning("SponsorBlock unavailable ({}), not skipping".format(e))
                segments = []
            if segments:
                click.echo(
                    "SponsorBlock: {} segment(s): {}.".format(
                        len(segments),
                        ", ".join(
                            "{} at {} ({})".format(
                                seg.name, human_time(int(seg.start)), seg.action
                            )
                            for seg in segments
                        ),
                    )
                )
                skipper = sponsorblock_api.Skipper(segments)
    content_id = mpris = published = None
    try:
        if playlist_playback:
            click.echo("Casting remote playlist {}...".format(video_url))
            video_id = stream.video_id or stream.playlist_all_ids[0]
            cst.play_playlist(stream.playlist_id, video_id=video_id)
        else:
            if not subtitles and not no_subs and stream.is_local_file:
                subtitles = hunt_subtitles(video_url)
            if subtitles:
                subs = SubsInfo(subtitles, stream.local_ip, stream.port + 1)
                if subs.local_subs:
                    fail_if_no_ip(stream.local_ip)
                    su_thr = create_server_thread(
                        subs.file,
                        subs.local_ip,
                        subs.port,
                        single_req=True,
                    )

            click.echo("Casting {} file {}...".format(local_or_remote, video_url))
            echo_thumbnail(stream.video_thumbnail)
            announcement = '{} "{}" on "{}"...'.format(
                "Showing" if media_is_image else "Playing",
                title or stream.video_title,
                cst.cc_name,
            )
            # If we wait for it to start, don't say it before it does.
            click.echo("Waiting for the device..." if tracking else announcement)
            if volume is not None:
                cst.volume(volume / 100.0)

            if hq_stream:
                content_id = hq_stream.url
                hq_tracks = list(getattr(hq_stream, "tracks", ()))
                active_track = getattr(hq_stream, "active_track", None)
                if subs:
                    active_track = EXTERNAL_TRACK
                    hq_tracks.insert(
                        0, captions.text_track(EXTERNAL_TRACK, subs.url, "File")
                    )
                media_info = {**HLS_MEDIA_INFO, **(stream.media_info or {})}
                if hq_tracks:
                    media_info["tracks"] = hq_tracks
                    media_info["textTrackStyle"] = captions.TEXT_STYLE
            elif cst.info_type == "url":
                content_id = remote_url or stream.video_url
            elif cst.info_type == "id":
                content_id = stream.video_id
            else:
                raise ValueError("Invalid or undefined info type")

            def play(position):
                if hq_stream:
                    cst.play_media_url(
                        content_id,
                        title=title or stream.video_title,
                        content_type=HLS_CONTENT_TYPE,
                        thumb=stream.video_thumbnail,
                        current_time=None if hq_stream.live else position or 0,
                        stream_type="LIVE" if hq_stream.live else "BUFFERED",
                        media_info=media_info,
                    )
                elif cst.info_type == "url":
                    cst.play_media_url(
                        content_id,
                        title=title or stream.video_title,
                        content_type=(
                            remote_stream.content_type(remote_url)
                            if remote_url
                            else stream.guessed_content_type
                        ),
                        subtitles=subs.url if subs else None,
                        thumb=stream.video_thumbnail,
                        current_time=position,
                        stream_type=getattr(stream, "stream_type", None),
                        media_info=getattr(stream, "media_info", None),
                    )
                else:
                    cst.play_media_id(content_id, current_time=position)

            play(seek_to)

        if stream.is_local_file or (subs is not None and subs.local_subs):
            click.echo("Serving local file(s).")
        if hq_stream:
            click.echo("Serving high quality stream. Stop with Ctrl+C or `catt stop`.")
        if tracking:
            if not _wait_until_playing(cst, content_id, WAIT_PLAY_TIMEOUT):
                raise CliError("Playback of {} file has failed".format(local_or_remote))
            _RUN["playing"] = True
            click.echo(announcement)
            echo_started()
            if hq_stream:
                published = captions.Captions(cst)
                published.show(content_id, media_info.get("tracks", ()))
                published.settle(active_track)
            if mark_watched:
                _mark_watched(stream, mark_watched, background=True)
            # Show up in desktop media widgets / playerctl, and take their commands.
            mpris = MprisBridge(
                cst,
                content_id,
                title=title or stream.video_title,
                device_name=cst.cc_name,
                url=None if stream.is_local_file else video_url,
                artist=stream.uploader,
                art_url=stream.video_thumbnail,
                duration=stream.duration or (hq_stream and hq_stream.duration),
                skipper=skipper,
            )
            if not mpris.start():
                mpris = None

            def cast_again(position):
                # The app may have been closed.
                cst.prep_app()
                play(position)
                if not _wait_until_playing(cst, content_id, WAIT_PLAY_TIMEOUT):
                    raise CastError("The connection with the device was lost")
                if published:
                    published.settle(active_track)

            _track_position(
                cst,
                stream,
                key,
                video_url,
                title,
                hq_stream is not None,
                seek_to or 0,
                content_id,
                skipper,
                tracks={"audio_track": audio_track, "subs_track": subs_track},
                served=hq_stream,
                cast_again=cast_again,
            )
        elif mark_watched:
            # Without -b catt exits right away: mark it before leaving.
            _mark_watched(stream, mark_watched, background=False)
        if not tracking and ((stream.is_local_file and media_is_image) or subs):
            while (st_thr and st_thr.is_alive()) or (su_thr and su_thr.is_alive()):
                time.sleep(1)
    except BaseException:
        # The stream dies with this process (Ctrl+C or a failed load), so don't
        # leave the TV stuck on the cast screen.
        # Only if our video is the one on screen: never stop another one that
        # was cast over it.
        if hq_stream:
            try:
                if _is_ours(cst.media_status, content_id):
                    cst.kill()
            except Exception:
                pass
        raise
    finally:
        if mpris:
            mpris.stop()
        if published:
            published.clear()
        if hq_stream:
            hq_stream.stop()


def _handle_signals():
    # Closing the terminal (SIGHUP) or `kill` (SIGTERM) would otherwise skip the
    # cleanup when playback ends: turn them into a normal exit.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda signum, frame: sys.exit(128 + signum))
    signal.signal(instances.SUPERSEDE_SIGNAL, _on_superseded)


def _cast_queue(
    settings,
    link,
    shuffle,
    autoplay,
    ytdl_option,
    seek_to,
    volume,
    resume,
    sponsorblock,
    sb_actions,
    mark_watched,
    lyrics,
    crossfade=0,
    remote=False,
    remote_tunnel=False,
    saved=None,
):
    """Cast the videos of a YouTube playlist one after another (see playqueue.py)."""
    try:
        actions = sponsorblock_api.parse_actions(sb_actions) if sponsorblock else None
    except ValueError as e:
        raise CliError(str(e))

    def recommended(entry):
        try:
            return fetch_entries(
                "RD" + entry.video_id, entry.video_id, mark_watched, MIX_ENTRIES
            )[1]
        except RuntimeError as e:
            echo_warning("Could not get recommendations: {}".format(e))
            return []

    entries = [Entry(**e) for e in saved or ()]
    if not entries and link.playlist_id:
        mix = link.playlist_id.startswith("RD")
        try:
            name, entries = fetch_entries(
                link.playlist_id,
                link.video_id,
                mark_watched,
                MIX_ENTRIES if mix else MAX_ENTRIES,
            )
            if entries:
                click.echo('Playlist "{}": {} videos.'.format(name, len(entries)))
        except RuntimeError as e:
            if not link.video_id:
                raise CliError("Could not read the playlist: {}".format(e))
            echo_warning("Could not read the playlist ({}), one video only".format(e))
    if not entries:
        if not link.video_id:
            raise CliError("Playlist is empty")
        entries = [Entry(link.video_id, url=link.video_url)]
    queue = PlayQueue.from_playlist(
        entries, link, shuffle=shuffle, more=recommended if autoplay else None
    )

    cst = setup_cast(settings["selected_device"], prep="app", controller="default")
    _handle_signals()
    _RUN["device_id"] = cst.device_id
    instances.claim(cst.device_id, stay_alive=True)
    if volume is not None:
        cst.volume(volume / 100.0)

    def on_playing(stream):
        _RUN["playing"] = True
        if mark_watched and not queue.current.guest:
            _mark_watched(stream, mark_watched, background=True)

    player = QueuePlayer(
        cst,
        cst.device_info,
        queue,
        superseded=lambda: _RUN["superseded_at"],
        supersede_grace=SUPERSEDE_GRACE,
        on_playing=on_playing,
        ytdl_options=ytdl_option,
        sb_actions=actions,
        seek_to=seek_to,
        resume=resume,
        show_lyrics=lyrics,
        crossfade=crossfade,
        # It wasn't cast by mistake.
        played=resume_store.MIN_PLAYED if saved else 0,
    )
    server = None
    if remote:
        address = get_local_ip(cst.device_info.host)
        if address:
            server = RemoteServer(
                player, address, mark_watched, tunnelled=remote_tunnel
            )
            server.start()
        else:
            echo_warning("Local IP-address could not be determined: no remote")
    try:
        player.run()
    finally:
        if server:
            server.close()


RESUME_SAVE_INTERVAL = 5
# After losing the connection, a video that ends this far from its end was cut.
UNFINISHED = 10
SEGMENT_POLL_INTERVAL = 1


def _is_ours(status, content_id):
    # content_id is None until we load our media: "nothing loaded" isn't ours.
    return (
        content_id is not None
        and status is not None
        and status.content_id == content_id
    )


def _wait_until_playing(cst, content_id, timeout):
    """Wait until *our* media is playing. Another video may still be playing on
    the device when we load ours, so its PLAYING state must not count."""
    deadline = time.monotonic() + timeout
    failed_at = None
    while time.monotonic() < deadline:
        status = cst.media_status
        ours = _is_ours(status, content_id)
        if ours and status.player_state == "PLAYING":
            return True
        if ours and status.player_state == "IDLE" and status.idle_reason == "ERROR":
            # For a moment, it may be about the same video cast before.
            failed_at = failed_at or time.monotonic()
            if time.monotonic() - failed_at > LOAD_ERROR_GRACE:
                return False
        else:
            failed_at = None
        cst.wait_for(["PLAYING"], timeout=1)
        time.sleep(0.2)
    return False


def _why_it_failed(status, served):
    """The cause, if playback didn't stop because it ended or someone stopped it."""
    reason = status.idle_reason
    cut = served and served.problem
    if reason == "ERROR":
        cause = cut or "it can't play this video, or lost the connection to it"
        return "The Chromecast stopped with an error: " + cause
    if cut and reason != "CANCELLED":
        return "Playback stopped too early: " + cut
    return None


def _track_position(
    cst,
    stream,
    key,
    video_url,
    title,
    hq,
    start_position,
    content_id,
    skipper=None,
    tracks=None,
    served=None,
    cast_again=None,
):
    """Block until playback of our media stops, saving the position so it can be
    resumed, and skipping SponsorBlock segments. Returns when it ends, is
    stopped, or another video replaces it; raises CastError if it fails.
    `served`: the HQStream it plays, if any. `cast_again(position)`: loads it."""
    title = title or stream.video_title
    position = start_position
    duration = stream.duration
    last_save = 0.0

    def skip_segments():
        """Seek past a due segment; return how long to wait before checking again."""
        status = cst.media_status
        if not (_is_ours(status, content_id) and status.player_state == "PLAYING"):
            return RESUME_SAVE_INTERVAL
        now = status.adjusted_current_time or 0
        result = skipper.update(now)
        if result:
            what, seg = result
            span = "{} -> {}".format(
                human_time(int(seg.start)), human_time(int(seg.end))
            )
            if what == "skip":
                click.echo("Skipped {} ({}).".format(seg.name, span))
                # Not to the very end, so that playback finishes by itself.
                try:
                    cst.seek(min(seg.end, duration - 1) if duration else seg.end)
                except CastError as e:
                    # It goes on playing: not a reason to stop.
                    echo_warning(str(e))
                # Let the new position show up in the status before checking again.
                return 1.0
            click.echo("Segment: {} ({}), press next to skip.".format(seg.name, span))
        wait = skipper.seconds_until_change(now)
        # Poll at least every second, so seeking back into a segment (from the
        # widget, phone...) offers it right away.
        if wait is None:
            return SEGMENT_POLL_INTERVAL
        return min(SEGMENT_POLL_INTERVAL, max(0.2, wait))

    def save():
        nonlocal position, duration
        status = cst.media_status
        ours = trusted and _is_ours(status, content_id)
        if ours and status.player_state in (
            "PLAYING",
            "PAUSED",
            "BUFFERING",
        ):
            position = status.adjusted_current_time or position
            duration = status.duration or duration
        resume_store.save(
            key, video_url, title, position, duration, hq=hq, tracks=tracks
        )

    outage = Outage(cst)
    trusted, paused = True, False
    try:
        timeout = RESUME_SAVE_INTERVAL
        while True:
            stopped = cst.wait_for(["UNKNOWN", "IDLE"], timeout=min(timeout, 1))
            superseded = _RUN["superseded_at"]
            if superseded and time.monotonic() - superseded > SUPERSEDE_GRACE:
                # The newer cast never took over (it failed, or the device is
                # gone): don't linger forever.
                break
            status = cst.media_status
            # Also if it raises.
            trusted = False
            verdict = outage.judge(
                status,
                _is_ours(status, content_id),
                not duration or position < duration - UNFINISHED,
                paused,
            )
            trusted = not verdict
            if verdict == "reload" and cast_again:
                click.echo(
                    "Connected again, going on from {}.".format(
                        human_time(int(position))
                    )
                )
                cast_again(position)
                continue
            if verdict:
                if superseded:
                    break
                time.sleep(0.3)
                continue
            paused = status.player_state == "PAUSED"
            if status.content_id and not _is_ours(status, content_id):
                # Another video was cast over ours: keep our position and leave
                # the device alone.
                break
            if stopped:
                problem = _why_it_failed(status, served)
                if problem and not superseded:
                    raise CastError(problem)
                if status.idle_reason == "FINISHED":
                    resume_store.forget(key)
                    return
                if not superseded:
                    click.echo("Playback was stopped.")
                break
            timeout = skip_segments() if skipper else RESUME_SAVE_INTERVAL
            if time.monotonic() - last_save >= RESUME_SAVE_INTERVAL:
                save()
                last_save = time.monotonic()
    except BaseException:
        save()
        raise
    save()


@cli.command(short_help="Resume the last video at the position it was left.")
@click.option(
    "--sb-actions",
    metavar="CAT=ACTION,...",
    help="What to do with each SponsorBlock category (see `cast --help`).",
)
@click.option(
    "--mark-watched",
    metavar="BROWSER[+KEYRING][:PROFILE]",
    help="Mark the video as watched in your YouTube history (see `cast --help`).",
)
@click.option(
    "--audio-track",
    metavar="LANG|N[,...]",
    help="Local videos: audio track (see `cast --help`). "
    "Default: the one chosen last time.",
)
@click.option(
    "--subs-track",
    metavar="LANG|N|off[,...]",
    help="Local videos: subtitle track (see `cast --help`). "
    "Default: the one chosen last time.",
)
@click.option(
    "--autoplay",
    is_flag=True,
    help="Go on with YouTube's recommendations after a playlist (see `cast --help`).",
)
@click.option(
    "--lyrics", is_flag=True, help="Show the lyrics of songs (see `cast --help`)."
)
@click.option(
    "--crossfade",
    type=click.FloatRange(0, MAX_CROSSFADE),
    default=0,
    metavar="SECONDS",
    help="Mix the songs of a queue (see `cast --help`).",
)
@click.option(
    "--remote", is_flag=True, help="Control the queue from a phone (see `cast --help`)."
)
@click.option(
    "--remote-tunnel",
    is_flag=True,
    help="The same, on the internet (see `cast --help`).",
)
@click.pass_context
def resume(
    ctx, sb_actions, mark_watched, audio_track, subs_track, autoplay, lyrics, crossfade,
    remote, remote_tunnel,
):  # fmt: skip
    entry = resume_store.last()
    if not entry:
        raise CliError("Nothing to resume")
    tracks = entry.get("tracks") or {}
    ctx.invoke(
        cast,
        video_url=entry["url"],
        hq=entry.get("hq", False),
        block=True,
        resume=True,
        sponsorblock=True,
        sb_actions=sb_actions,
        mark_watched=mark_watched,
        audio_track=audio_track or tracks.get("audio_track"),
        subs_track=subs_track or tracks.get("subs_track"),
        autoplay=autoplay,
        lyrics=lyrics,
        crossfade=crossfade,
        remote=remote,
        remote_tunnel=remote_tunnel,
        queue=resume_store.load_queue(entry.get("queue")),
    )


@cli.command(short_help="Choose how `cast --lyrics` shows the lyrics of songs.")
@click.argument(
    "mode", required=False, type=click.Choice([*captions.MODES, *captions.OLD_MODES])
)
@click.option(
    "--delay",
    metavar="SECONDS",
    help="Show those of the song being cast that much later than now, or before if "
    "it is negative (--delay=-0.5). 0 goes back to how they were. Kept for that video.",
)
def lyrics(mode, delay):
    """Without MODE, print the current one. It applies at once to a song being cast.

    \b
    auto         full screen for songs without a video, nothing for the others
    under        like auto, and under the video for the others
    video        always the video, even if it is a still picture
    video-under  like video, and the lyrics under it
    karaoke      always full screen, instead of the video
    """
    if mode:
        captions.set_mode(mode)
    if delay is not None:
        try:
            change = float(delay)
        except ValueError:
            raise CliError("{} is not a number of seconds".format(delay))
        video_id = captions.published().get("video_id")
        if not video_id:
            raise CliError("No song is being cast")
        total = change and captions.get_delay(video_id) + change
        click.echo("{:+.2f} s".format(captions.set_delay(video_id, total)))
    elif not mode:
        click.echo(captions.get_mode())


@cli.command("remote", short_help="Link to control the queue from a phone.")
@click.option(
    "--new-key", is_flag=True, help="Make a new link: the previous ones stop working."
)
@click.option(
    "--lan", is_flag=True, help="The one for the local network, if there is a tunnel."
)
@click.pass_obj
def remote_link(settings, new_key, lan):
    """Print the link of the page that `cast -H --remote` serves while it casts a
    queue. Whoever has it, in the same network, can control the queue. With
    `--remote-tunnel`, or a funnel of Tailscale to it, from anywhere."""
    device = settings["selected_device"]
    address = remote_page.get_address() or get_local_ip(
        device if is_ipaddress(device) else "192.168.1.1"
    )
    fail_if_no_ip(address)
    if not remote_page.is_served(address):
        echo_warning("Nothing is being cast with --remote: it won't open until then")
    tunnelled = None
    if not lan:
        try:
            tunnelled = tunnel.get_address(remote_page.tunnel_path())
        except CattUserError as e:
            echo_warning("Link for the local network only: {}".format(e))
        else:
            tunnelled = tunnelled or tunnel.get_funnel(remote_page.PORT)
    key = remote_page.get_key(renew=new_key)
    click.echo(remote_page.link(address, key, tunnelled))


@cli.command(short_help="List the audio and subtitle tracks of a local video.")
@click.argument("video_file", type=click.Path(exists=True, dir_okay=False))
def tracks(video_file):
    try:
        click.echo(local_stream.tracks_summary(video_file))
    except FormatError as e:
        raise CliError(str(e))


@cli.command(short_help="List and toggle captions (does not work in the YouTube app).")
@click.argument("track_id", required=False, type=int)
@click.option("-n", "--off", is_flag=True, help="Hides all subtitles")
@click.option("-l", "--list", "list_subs", is_flag=True, help="Lists all subtitles")
@click.pass_obj
def subs(settings, track_id, off, list_subs):
    if not off and not track_id and not list_subs:
        click.echo("Try 'catt subs --help' for help.")
        return
    if off:
        cst = setup_cast(
            settings["selected_device"], action="disable_subtitle", prep="control"
        )
        cst.disable_subtitle()
    if list_subs:
        cst = setup_cast(settings["selected_device"], prep="info")
        for track in cst.info["subtitle_tracks"]:
            if track.get("type") == "TEXT":
                trackId = track["trackId"]
                name = track["name"]
                click.echo(f"{trackId}\t{name}")
    if track_id:
        cst = setup_cast(
            settings["selected_device"], action="enable_subtitle", prep="control"
        )
        cst.enable_subtitle(track_id)


@cli.command("cast_site", short_help="Cast any website to a Chromecast.")
@click.argument("url", callback=process_url)
@click.pass_obj
def cast_site(settings, url):
    cst = setup_cast(
        settings["selected_device"],
        controller="dashcast",
        action="load_url",
        prep="app",
    )
    click.echo('Casting {} on "{}"...'.format(url, cst.cc_name))
    cst.load_url(url)


@cli.command(short_help="Add a video to the queue (YouTube only).")
@click.argument("video_url", callback=process_url)
@click.option(
    "-n",
    "--play-next",
    is_flag=True,
    help="Add video immediately after currently playing video.",
)
@click.pass_obj
def add(settings, video_url, play_next):
    cst, stream = setup_cast(
        settings["selected_device"], video_url=video_url, action="add", prep="control"
    )
    if cst.name != stream.extractor or not (
        stream.is_remote_file or stream.is_playlist_with_active_entry
    ):
        raise CliError("This url cannot be added to the queue")
    click.echo('Adding video id "{}" to the queue.'.format(stream.video_id))
    if play_next:
        cst.add_next(stream.video_id)
    else:
        cst.add(stream.video_id)


@cli.command(short_help="Remove a video from the queue (YouTube only).")
@click.argument("video_url", callback=process_url)
@click.pass_obj
def remove(settings, video_url):
    cst, stream = setup_cast(
        settings["selected_device"],
        video_url=video_url,
        action="remove",
        prep="control",
    )
    if cst.name != stream.extractor or not stream.is_remote_file:
        raise CliError("This url cannot be removed from the queue")
    click.echo('Removing video id "{}" from the queue.'.format(stream.video_id))
    cst.remove(stream.video_id)


@cli.command(short_help="Clear the queue (YouTube only).")
@click.pass_obj
def clear(settings):
    cst = setup_cast(settings["selected_device"], action="clear", prep="control")
    cst.clear()


@cli.command(short_help="Pause a video.")
@click.pass_obj
def pause(settings):
    cst = setup_cast(settings["selected_device"], action="pause", prep="control")
    cst.pause()


@cli.command(short_help="Resume a video after it has been paused.")
@click.pass_obj
def play(settings):
    cst = setup_cast(settings["selected_device"], action="play", prep="control")
    cst.play()


@cli.command("play_toggle", short_help="Toggle between playing and paused state.")
@click.pass_obj
def play_toggle(settings):
    cst = setup_cast(settings["selected_device"], action="play_toggle", prep="control")
    cst.play_toggle()


@cli.command(short_help="Stop playing.")
@click.option(
    "-f",
    "--force",
    is_flag=True,
    help="Launch dummy chromecast app before sending stop command "
    "(for devices that do not respond to stop command under certain circumstances).",
)
@click.pass_obj
def stop(settings, force):
    cst = setup_cast(settings["selected_device"])
    cst.kill(force=force)
    # The catt that was casting may be waiting, after a long pause.
    instances.claim(cst.device_id, stay_alive=False)


@cli.command(short_help="Rewind a video by TIME duration.")
@click.argument(
    "timedesc", type=CATT_TIME, required=False, default="30", metavar="TIME"
)
@click.pass_obj
def rewind(settings, timedesc):
    cst = setup_cast(settings["selected_device"], action="rewind", prep="control")
    cst.rewind(timedesc)


@cli.command(short_help="Fastforward a video by TIME duration.")
@click.argument(
    "timedesc", type=CATT_TIME, required=False, default="30", metavar="TIME"
)
@click.pass_obj
def ffwd(settings, timedesc):
    cst = setup_cast(settings["selected_device"], action="ffwd", prep="control")
    cst.ffwd(timedesc)


@cli.command(short_help="Seek the video to TIME position.")
@click.argument("timedesc", type=CATT_TIME, metavar="TIME")
@click.pass_obj
def seek(settings, timedesc):
    cst = setup_cast(settings["selected_device"], action="seek", prep="control")
    cst.seek(timedesc)


@cli.command(short_help="Skip to end of content.")
@click.pass_obj
def skip(settings):
    cst = setup_cast(settings["selected_device"], action="skip", prep="control")
    cst.skip()


@cli.command(short_help="Set the volume to LVL [0-100].")
@click.argument("level", type=click.IntRange(0, 100), metavar="LVL")
@click.pass_obj
def volume(settings, level):
    cst = setup_cast(settings["selected_device"])
    cst.volume(level / 100.0)


@cli.command(short_help="Turn up volume by a DELTA increment.")
@click.argument(
    "delta", type=click.IntRange(1, 100), required=False, default=10, metavar="DELTA"
)
@click.pass_obj
def volumeup(settings, delta):
    cst = setup_cast(settings["selected_device"])
    cst.volumeup(delta / 100.0)


@cli.command(short_help="Turn down volume by a DELTA increment.")
@click.argument(
    "delta", type=click.IntRange(1, 100), required=False, default=10, metavar="DELTA"
)
@click.pass_obj
def volumedown(settings, delta):
    cst = setup_cast(settings["selected_device"])
    cst.volumedown(delta / 100.0)


@cli.command(short_help="Enable or disable mute on supported devices.")
@click.argument("muted", type=click.BOOL, required=False, default=True, metavar="MUTED")
@click.pass_obj
def volumemute(settings, muted):
    cst = setup_cast(settings["selected_device"])
    cst.volumemute(muted)


@cli.command(short_help="Show some information about the currently-playing video.")
@click.pass_obj
def status(settings):
    cst = setup_cast(settings["selected_device"], prep="info")
    echo_status(cst.cast_info)


@cli.command(short_help="Show complete information about the currently-playing video.")
@click.option("-j", "--json-output", is_flag=True, help="Output info as json.")
@click.pass_obj
def info(settings, json_output):
    try:
        cst = setup_cast(settings["selected_device"], prep="info")
    except CastError:
        if json_output:
            info = {}
        else:
            raise
    else:
        info = cst.info

    if json_output:
        echo_json(info)
    else:
        for key, value in info.items():
            click.echo("{}: {}".format(key, value))


@cli.command(
    short_help="Scan the local network and show all Chromecasts and their IPs."
)
@click.option("-j", "--json-output", is_flag=True, help="Output scan result as json.")
def scan(json_output):
    if not json_output:
        click.echo("Scanning Chromecasts...")
    devices = get_cast_infos()

    if json_output:
        echo_json(
            {
                d.friendly_name: {
                    "host": d.host,
                    "port": d.port,
                    "uuid": d.uuid,
                    "model_name": d.model_name,
                    "friendly_name": d.friendly_name,
                    "manufacturer": d.manufacturer,
                }
                for d in devices
            }
        )
    else:
        if not devices:
            raise CastError("No devices found")
        for device in devices:
            click.echo(
                f"{device.host} - {device.friendly_name} - {device.manufacturer} {device.model_name}"
            )


@cli.command(short_help="Save the current state of the Chromecast for later use.")
@click.argument(
    "path", type=click.Path(writable=True), callback=process_path, required=False
)
@click.pass_obj
def save(settings, path):
    cst = setup_cast(settings["selected_device"], prep="control")
    if not cst.save_capability or cst.is_streaming_local_file:
        raise CliError("Saving state of this kind of content is not supported")
    elif cst.save_capability == "partial":
        echo_warning("Please be advised that playlist data will not be saved")

    echo_status(cst.cast_info)
    if path and path.is_file():
        click.confirm("File already exists. Overwrite?", abort=True)
    click.echo("Saving...")
    if path:
        state = CastState(path, StateMode.ARBI)
        cc_name = "*"
    else:
        state = CastState(STATE_PATH, StateMode.CONF)
        cc_name = cst.cc_name
    state.set_data(cc_name, {"controller": cst.name, "data": cst.cast_info})


@cli.command(short_help="Return Chromecast to saved state.")
@click.argument(
    "path", type=click.Path(exists=True), callback=process_path, required=False
)
@click.pass_obj
def restore(settings, path):
    if not path and not STATE_PATH.is_file():
        raise CliError("Save file in config dir has not been created")
    cst = setup_cast(settings["selected_device"])
    state = CastState(path or STATE_PATH, StateMode.READ)
    try:
        data = state.get_data(cst.cc_name if not path else None)
    except StateFileError:
        raise CliError("The chosen file is not a valid save file")
    if not data:
        raise CliError("No save data found for this device")

    echo_status(data["data"])
    click.echo("Restoring...")
    cst = setup_cast(
        settings["selected_device"], prep="app", controller=data["controller"]
    )
    cst.restore(data["data"])


@cli.command("write_config", short_help='DEPRECATED: Please use "set_default".')
def write_config():
    raise CliError('DEPRECATED: Please use "set_default"')


@cli.command("set_default", short_help="Set the selected device as default.")
@click.pass_obj
def set_default(settings):
    """
    Set the selected device as default.

    Select the device with the top-level -d option, before the command:

        catt -d <device> set_default
    """
    config = readconfig()
    device = get_device_from_settings(settings)
    config["options"]["device"] = device
    writeconfig(config)


@cli.command("del_default", short_help="Delete the default device.")
@click.pass_obj
def del_default(settings):
    config = readconfig()
    if "device" not in config["options"]:
        raise CliError("No default device is set, so none deleted")
    config["options"].pop("device")
    writeconfig(config)


@cli.command(
    "set_alias",
    short_help="Set an alias name for the selected device (case-insensitive).",
)
@click.argument("name")
@click.pass_obj
def set_alias(settings, name):
    """
    Set NAME as the alias of the selected device (case-insensitive).

    Select the device with the top-level -d option, before the command:

        catt -d <device> set_alias <alias>
    """
    config = readconfig()
    device = get_device_from_settings(settings)
    old_alias = get_alias_from_config(config, device)
    if old_alias:
        config["aliases"].pop(old_alias)
    config["aliases"][name] = device
    writeconfig(config)


@cli.command("del_alias", short_help="Delete the alias name of the selected device.")
@click.pass_obj
def del_alias(settings):
    """
    Delete the alias name of the selected device.

    Select the device with the top-level -d option, before the command:

        catt -d <device> del_alias
    """
    config = readconfig()
    device = get_device_from_settings(settings)
    alias = get_alias_from_config(config, device)
    if not alias:
        raise CliError('No alias exists for "{}", so none deleted'.format(device))
    config["aliases"].pop(alias)
    writeconfig(config)


def get_alias_from_config(config, device):
    try:
        return next(a for a, d in config["aliases"].items() if d == device)
    except StopIteration:
        return None


def get_device_from_settings(settings):
    device_desc = settings["selected_device"]
    if not device_desc or not settings["selected_device_is_from_cli"]:
        command = click.get_current_context().info_name
        raise CliError("No device specified. Use: catt -d <device> {}".format(command))
    is_ip = is_ipaddress(device_desc)
    if is_ip:
        found = cast_ip_exists(device_desc)
    else:
        found = device_desc in [d.friendly_name for d in get_cast_infos()]
    if not found:
        msg = "No device found at {}" if is_ip else 'Specified device "{}" not found'
        raise CliError(msg.format(device_desc))
    return device_desc


def writeconfig(config):
    try:
        CONFIG_DIR.mkdir(parents=True)
    except FileExistsError:
        pass

    with CONFIG_PATH.open("w") as configfile:
        config.write(configfile)


def readconfig():
    config = configparser.ConfigParser()
    # ConfigParser.read does not take path-like objects <3.6.
    config.read(str(CONFIG_PATH))

    for req_section in ("options", "aliases"):
        if req_section not in config.sections():
            config.add_section(req_section)
    return config


def get_config_as_dict():
    """
    Returns a dictionary of the form:
        {"options": {"key": "value"},
         "aliases": {"device1": "device_name"}}
    """

    config = readconfig()
    return {section: dict(config.items(section)) for section in config.sections()}


def main():
    try:
        return cli(obj=get_config_as_dict())
    except CattUserError as err:
        sys.exit("Error: {}.".format(str(err)))


if __name__ == "__main__":
    main()
