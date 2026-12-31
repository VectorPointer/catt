Cast All The Things
===================

[![image](https://img.shields.io/pypi/v/catt.svg)](https://pypi.python.org/pypi/catt)

Cast All The Things allows you to send videos from many, many online
sources (YouTube, Vimeo, and a few hundred others) to your Chromecast.
It also allows you to cast local files or render websites.

> **About this fork.** This is a personal, Linux-only fork of
> [skorokithakis/catt](https://github.com/skorokithakis/catt). It adds
> **ad-free HD casting** of YouTube and other sites, **SponsorBlock** (skips
> sponsored segments inside videos), **local MKV/HEVC files** with audio and
> subtitle track selection, resume and an MPRIS bridge (see below).
> It is not affiliated with upstream and these features are not meant to be
> merged there as is: they rely on `fcntl`, Unix signals and `/proc`, and have
> no tests yet.
> Use upstream catt on Windows or macOS.

Fork features
-------------

### HD casting (`cast -H`)

YouTube only offers 360p as a single combined file; higher qualities come as
separate video and audio tracks, which the Chromecast's default receiver cannot
play together. With `-H/--hq`, catt picks the best H.264 video (up to 1080p; at
most 30 fps above 720p, which is what older Chromecasts can decode) and AAC
audio, remuxes them with `ffmpeg -c copy` (no re-encoding) into an HLS stream
and serves it on your LAN:

    catt cast -H "https://www.youtube.com/watch?v=..."

**No ads:** plain catt sends YouTube links to the YouTube app on the
Chromecast, which plays YouTube's ads. With `-H` the video plays in the
Chromecast's default media receiver instead, from a stream catt serves, so
there are no YouTube ads. For sponsored segments that creators put inside
their videos, add `--sponsorblock` (see below).

It needs `ffmpeg` and keeps running while it serves the stream (stopping catt
stops playback). Downloads are fetched in parallel chunks, so a long video is
ready in seconds to a minute.

### Other websites (`-H`)

`-H` works with any site that yt-dlp supports, not only YouTube. If the
Chromecast can play the site's file by itself, it does; otherwise (HLS, separate
audio, other codecs, files that need certain headers) ffmpeg relays it,
converting only what is needed. Live streams work too: only the last 90 seconds
are kept, and they can't be resumed.

If yt-dlp doesn't know the page, catt looks in it for a video: the one it
declares to search engines or social networks, its `<video>` tags, its player's
scripts or an embedded player. If there is none, and a Chromium-based browser is
installed (Brave, Chromium, Chrome...; or set `CATT_BROWSER`), it opens the page
in it without a window for up to 20 seconds, plays it and casts what it loads.
That browser has an empty profile, deleted afterwards: it doesn't use your
cookies or sessions. When a page declares a
better version of the same video, that one is used. Videos protected with DRM
can't be cast.

### YouTube playlists and recommendations (`-H`, `--autoplay`)

A link with a playlist is played whole, starting at its video:

    catt cast -H "https://www.youtube.com/playlist?list=..."
    catt cast -H --autoplay "https://www.youtube.com/watch?v=...&list=..."

catt keeps the queue itself, so the videos have no ads and the same quality as
single ones. The next one is prepared while the current one plays; videos that
can't be played are skipped. "Next" and "previous" work from media widgets,
`playerctl` and media keys (see MPRIS below). `catt resume` goes on with the
same queue (also if it was in random order) at the video where it was stopped.
Something cast for less than 20 seconds doesn't count: it was likely a mistake.

- `--autoplay`: at the end, go on with the videos YouTube recommends after the
  last one (its "mix"), until you stop it. Also works from a single YouTube
  Music song.
- `-r`: random order. `-n`: only the video, not its playlist.
- With `--mark-watched BROWSER`, playlists and recommendations are read as the
  account signed in there: your private playlists work, and mixes are personal.
- For music videos, `--sponsorblock --sb-actions music_offtopic=auto` skips the
  parts without music (intros, dialogues...).

There is no gap between the videos: catt casts them as a single stream, which grows
as they play. `--crossfade SECONDS` also mixes the end of each song with the start of
the next one, sound and picture, leaving out the silence around them. This means:

- To the device it is a live stream: other apps (Google Home, `catt status`...) don't
  know the title or the length of what plays after the first video. Desktop media
  widgets do, through MPRIS.
- "Next" doesn't cut the song either: with `--crossfade`, it goes on for some 15 to 20
  seconds, which is what the device already has plus the time to prepare the mix, and
  is mixed into the next one. "Next" again, meanwhile, jumps at once (a few seconds of
  loading). So does choosing any video of the queue in the remote, plus the time that
  it takes to download it.
- The device is only given some 25 seconds in advance. Jumping further ahead, or
  going back to the previous video, loads it, which takes a few seconds. So do videos
  over 20 minutes.

Songs are played equally loud, whatever the volume they were published with: it is
corrected for the whole song, as YouTube's own player does. Only the audio of those that
need it is encoded again. Videos that aren't music, or over 20 minutes, are left as they
are.

### If the computer is suspended or loses the network

The device goes on for some 10 seconds, with what it had downloaded. If the computer is
back within two minutes, `cast -H` or `-b` goes on from where it was. After that it
ends, and `catt resume` can be used.

The device also closes what has been paused for some 20 minutes. A YouTube video or
playlist cast with `-H` waits then for up to 12 hours: press play (in a media widget, the
remote...) and it is loaded again where it was. `catt stop` ends it.

### Remote for the phone (`--remote`, `catt remote`)

    catt cast -H --remote "https://www.youtube.com/watch?v=...&list=..."
    catt remote | qrencode -t ANSIUTF8

With `--remote`, catt serves a web page while it casts a YouTube playlist or video,
at port 47800 of the computer. `catt remote` prints its link; open it on a phone in
the same network to:

- play, pause, seek, skip, and change the volume, the lyrics and the subtitles;
- reorder, remove, shuffle and jump to what is next in the queue;
- search YouTube, or paste the link of a video or playlist, and add it now, next or at
  the end;
- paste a Spotify link of a song, album or public playlist: its songs are looked for on
  YouTube. Spotify only shows the first 100 of a playlist;
- add a list of songs, as text or as a CSV exported from Spotify. Each one is looked
  for on YouTube.

The link has a key that is always the same, so it can be kept in the home screen.
Whoever has it, in your network, can control the queue; `catt remote --new-key` makes
another. When nothing is being cast with `--remote` there is nothing listening.

The page is served with HTTPS (it needs `openssl`). No public authority certifies
local addresses, so the browser warns the first time; go on, or install the
certificate that the page offers (`/catt.crt`) in the phone as a CA certificate. It
can't be used for other sites: the key that signed it is not kept.

Some phones can't open it: those with a firewall that isolates them from the local
network, or that refuse certificates like this one. `--remote-tunnel`, instead of
`--remote`, also makes the page available through a [quick
tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/trycloudflare/)
of Cloudflare. It needs `cloudflared`, but no account (it never uses yours), and:

- the page is on the internet while something is being cast. Only who has the link
  can use it, thanks to its key;
- the traffic goes through Cloudflare, which could read it, key included;
- the address is another one each time, so the link has to be opened again. `catt
  remote` prints it, and `catt remote --lan` the one for the local network.

A [funnel of Tailscale](https://tailscale.com/kb/1223/funnel) does the same with an
address that is always the same, and that Tailscale can't read the traffic of. It needs
a free account, but nothing in the phone. Set it up once, and use plain `--remote`:

    tailscale funnel --bg https+insecure://127.0.0.1:47800

`catt remote` finds it and prints its address. `tailscale funnel --https=443 off`
removes it.

Your private playlists can only be added from the local network, not through a tunnel.
With `--mark-watched`, what is added through a tunnel, and what is recommended after it,
is not marked as watched: it may be somebody else's. What is added from the local
network is.

What the device already has can't be changed, so the next song may be settled some
time before it starts.

### Lyrics (`--lyrics`, `catt lyrics`)

    catt cast -H --lyrics "https://music.youtube.com/watch?v=..."
    catt lyrics karaoke

With `-H --lyrics`, catt looks for the lyrics of the songs cast from YouTube in
[LRCLIB](https://lrclib.net), a free lyrics database (it is sent the title and the
artist). `catt lyrics MODE` chooses how they are shown, and is remembered. A change
also applies to the song being cast, without stopping it: subtitles at once, and
going to or from full screen in about half a minute.

- `auto` (default): full screen, next to the cover and coloured as they are sung,
  for songs whose video is just a picture. Real videos are left alone.
- `under`: like `auto`, and as subtitles of the songs with a video.
- `video`: always the video, even if it is a still picture (`video-under`: with the
  lyrics as subtitles).
- `karaoke`: always full screen, instead of the video.

If the database doesn't have them with their times, the subtitles of the song are used,
if its author wrote them in its own language.

If there are no lyrics the video (or the cover) is shown as usual. The start of each
line is exact; within the line, the words are coloured at an estimated pace unless
the database has their times.
Lyrics are matched by length, and moved around the parts without music that
SponsorBlock knows (`music_offtopic`), so they stay in time in music videos.
Music videos have more scenes than the recording that the lyrics are timed for: catt
compares the sound of both (it takes the recording from YouTube Music) and moves the
lyrics to where each part is sung. Lyrics that nobody has timed scroll slowly.

Drawing them takes some 10 seconds per song; in a playlist, it is done while the
previous one plays.

For desktop widgets, `$XDG_RUNTIME_DIR/catt/now-playing.json` has the lyrics and
subtitle tracks of what is being cast with `-H`, with the address of their text
(WebVTT); `catt subs` switches between them.

YouTube's automatic captions are offered too ("(auto)" in their name), in the
language of the video, English and Spanish, when there are no proper subtitles in
that language. English and Spanish need the video to have a dub in them: YouTube
rejects most requests for its machine translations.

### Local videos: MKV, HEVC, AC3/DTS, picking tracks

The Chromecast only plays MP4/WebM with H.264 (up to 1080p30 or 720p60) or
VP8/VP9, and AAC/MP3/Opus/Vorbis audio. Local files it can play are served as
they are, like upstream catt. For the rest (MKVs, HEVC or 10-bit video, 4K,
AC3/DTS/5.1 audio, embedded subtitles, a second audio track...) catt turns the
file into an HLS stream with ffmpeg on the fly:

- video is copied if the Chromecast can decode it, otherwise encoded to H.264
  on the GPU with VAAPI (falls back to x264). On a Ryzen laptop that is about
  6x real time for 1080p HEVC; a plain H.264 MKV is just remuxed in seconds;
- audio is copied if AAC stereo, otherwise converted to it;
- text subtitles (SRT, ASS...) are extracted and shown as subtitles; image
  ones (PGS, VobSub) are burned into the picture.

Choose tracks by language (ISO code or name), number or part of the track
name, in order of preference; `catt tracks FILE` lists them:

    catt tracks movie.mkv
    catt cast --audio-track ja,es --subs-track es movie.mkv
    catt cast --audio-track latino --subs-track off movie.mkv

By default catt plays the file's default audio track and its forced or default
subtitles (a subtitle file next to the video wins). `catt resume` keeps the
tracks you chose. The VAAPI device can be set with `CATT_VAAPI_DEVICE`
(default `/dev/dri/renderD128`).

Converting a long video takes a while: playback starts as soon as the first
seconds are ready, and until the conversion catches up you can only seek
within the part converted so far.

### Resume (`--resume`, `catt resume`)

While catt keeps running (`-H`, `-b` or local files), it saves the playback
position every few seconds in `~/.local/state/catt/resume.json`. Casting the
same video again with `--resume` continues where it stopped, even if catt was
killed; `catt resume` resumes the last video.

A link to a moment, such as YouTube's `&t=610s`, starts playback there, even
over a saved position (`-t/--seek-to` still wins over both).

### Mark as watched on YouTube (`--mark-watched`)

catt fetches videos without signing in, so they don't show up in your YouTube
history. With `--mark-watched BROWSER`, once playback has started catt marks
the video as watched, using the cookies of a browser where you are signed in
to YouTube (only for that request: the video is still fetched anonymously):

    catt cast -H -b --mark-watched firefox URL
    catt cast -H -b --mark-watched chrome URL

Supported browsers: brave, chrome, chromium, edge, firefox, opera, vivaldi
and whale. The syntax is yt-dlp's `--cookies-from-browser`,
`BROWSER[+KEYRING][:PROFILE][::CONTAINER]`, for example `chrome:Profile 1` or
`firefox::Personal` (a Firefox container). Chromium-based browsers encrypt
their cookies with a key kept in GNOME keyring or KWallet: if yt-dlp can't
tell which one your desktop uses (Hyprland, Sway, i3...), catt tries both, so
naming it (`brave+gnomekeyring`) is rarely needed. Only YouTube is supported,
and it records the video as watched, not how far you got.

Songs are marked as played in YouTube Music, which has its own history.

### SponsorBlock (`--sponsorblock`)

Skips segments of YouTube videos using the crowdsourced
[SponsorBlock](https://sponsor.ajay.app) database, through its privacy
preserving hash-prefix API. Each category has an action, as in the browser
extension:

- `auto`: skip it the first time playback enters it. If you seek back into it,
  it is offered instead.
- `manual`: offer to skip it, via the MPRIS "next" button (media widget or
  media keys).
- `off`: ignore it.

When playing a queue (a playlist or `--autoplay`), `auto` segments are not even sent: the video
goes on without them, with no seek or pause. Press "previous" right after one (within
15 seconds) to watch it.

By default sponsors are `auto` and every other category is `manual`:

    catt cast -H --sponsorblock --sb-actions "selfpromo=auto,filler=off" URL

Categories: `sponsor`, `selfpromo`, `interaction`, `intro`, `outro`,
`preview`, `hook`, `music_offtopic`, `filler`, or `all`.

### MPRIS

catt shows what it is casting as an MPRIS player, so desktop media widgets,
`playerctl` and media keys can play, pause, seek, change the volume and skip
SponsorBlock segments. It stays in sync with changes made from other devices,
such as a phone.

### One process per device

Starting a new cast on a Chromecast tells the previous catt process for that
device to step aside, so old processes don't linger or take the TV back.
Casts to different devices are independent.

### Installing the fork

    pipx install git+https://github.com/VectorPointer/catt@hq-cast

You also need `ffmpeg` (for `-H`) and, for YouTube, a JavaScript runtime that
yt-dlp uses to solve YouTube's challenges: `deno` (recommended), `node` or
`bun`. YouTube often changes in ways that need the latest yt-dlp; if it stops
working, upgrade it, or try the nightly:

    pipx upgrade catt
    pipx runpip catt install -U --pre "yt-dlp[default]"

### Example: cast the URL in the clipboard

A desktop shortcut can run something like this (Wayland, `wl-paste`):

```sh
#!/bin/sh
url=$(wl-paste --no-newline)
case "$url" in
    http*://*) exec catt -d "Living room TV" cast -H -b --resume --sponsorblock "$url" ;;
    *)         exec catt -d "Living room TV" resume ;;
esac
```

Installation
------------

You can run Cast All The Things with uv without installing:

    uvx catt

You can install Cast All The Things with pipx:

    pipx install catt

Or with pip, but that's not as good:

    pip3 install catt

`catt` requires Python 3.11 or higher. For older Python versions,
you can install `catt` version 0.12.x which supports Python 3.7+.

Usage
-----

To use Cast All The Things, just specify a URL:

    catt cast "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

`catt` supports any service that yt-dlp supports, which includes most
online video hosting services.

`catt` can also cast local files (if they're in a format the Chromecast
supports natively):

    catt cast ./myvideo.mp4

You can also control your Chromecast through `catt` commands, for
example with `catt pause`. Try running `catt --help` to see the full
list of commands.

If you have subtitles and the name is similar to the name of the local
file, `catt` will add them automatically. You can, of course, specify
any other subtitle if you want. Although Chromecast only supports
WEBVTT, TTML and Line 21 subtitles, `catt` conveniently converts SRTs to
WEBVTT for you on the fly. Here is how to use it:

    catt cast -s ./mysubtitle.srt /myvideo.mp4

`catt` can also tell your Chromecast to display any website:

    catt cast_site https://en.wikipedia.org/wiki/Rickrolling

Please note that the Chromecast has a slow CPU but a reasonably recent
version of Google Chrome. The display resolution is 1280x720.

If you want to pass yt-dlp options to catt through the [-y]{.title-ref}
command-line flag, you need to use yt-dlp's [internal option
name](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/__init__.py#L620),
rather than its command-line name.

If you notice that catt stops working with video sites (YouTube, Vimeo,
etc), just upgrade yt-dlp with [pip install -U yt-dlp]{.title-ref} and
that will probably fix it. This is because sites keep changing and
yt-dlp is updated very regularly to keep them all working.

You can also run `catt` in Docker, if you prefer:

    docker run --net=host --rm -it python:3.7 /bin/bash -c "pip install catt; catt cast 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'"

### Configuration file

CATT can utilize a config-file stored at `~/.config/catt/catt.cfg`
(`%APPDATA%\catt\catt.cfg` on Windows, `~/Library/Application Support/catt/catt.cfg` on macOS).

The format is as following:

```ini
[options]
device = chromecast_one

[aliases]
one = chromecast_one
two = chromecast_two
```

In the `[options]` section, `device` denotes the default device that
will be selected, when you have not selected a device via the cli.

You can write your choice of default device to `catt.cfg` by doing:

    catt -d <name_of_chromecast> set_default

In the `[aliases]` section, you can specify aliases for the names of
your chromecasts. You can then select a device just by doing:

    catt -d <alias> <command>

You can write an alias name for a device to `catt.cfg` by doing:

    catt -d <name_of_chromecast> set_alias <alias>

Firewall
--------

For the casting of local files to work you need to allow in the port range 45000-47000 over tcp.

Contributing
------------

If you want to contribute a feature to `catt`, please open an issue (or
comment on an existing one) first, to make sure it's something that the
maintainers are interested in. Afterwards, just clone the repository and
hack away!

To run `catt` in development, you can use the following command:

    python -m catt.cli --help

Before committing, please make sure you install `pre-commit` and install
its hooks:

    pip install pre-commit
    pre-commit install

That's all, now you can commit and the hooks will run. Black (which is
used to format the code) requires Python 3.6 to run, but please make the
effort, as our CI will yell at you if the code is not formatted, and
nobody wants that.

Thanks!

Info
----

-   Free software: BSD license

Features
--------

- Casts videos to Chromecast
- From [many, many online
  sources](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md)
- Casts local files (videos, photos and music)
- Casts any website to Chromecast

Thanks
------

Catt would not be possible without these great projects:

- [pychromecast](https://github.com/balloob/pychromecast) - Library
  for Python 3 to communicate with the Google Chromecast
- [yt-dlp](https://github.com/yt-dlp/yt-dlp) - Command-line program to
  download videos from YouTube.com and other video sites
- [casttube](https://github.com/ur1katz/casttube) - YouTube Chromecast
  API
