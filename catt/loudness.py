"""Plays every song equally loud.

Some songs are 10 dB louder than others. YouTube's own player corrects it, but its
files have the original volume. It is measured the way it does (EBU R128, for the
whole song) and corrected by the same amount from start to end, so that the quiet
parts of a song are still quieter than the rest of it.
"""

import re
import subprocess

# What YouTube, Spotify... aim for.
TARGET = -14.0
# Nobody would notice less than this: the audio is left as it is.
TOLERANCE = 1.0
# The highest that peaks may be, and how much they may be flattened to raise the rest.
CEILING = -1.0
MAX_LIMITING = 6.0
# There is nothing but noise.
SILENT = -50.0
TIMEOUT = 60


def measure(path):
    """Loudness (LUFS) and highest peak (dBFS) of an audio file, or None."""
    try:
        report = subprocess.run(
            [
                "ffmpeg", "-nostdin", "-hide_banner", "-i", path, "-map", "0:a:0",
                "-af", "ebur128=peak=sample:framelog=quiet", "-f", "null", "-",
            ],
            capture_output=True, timeout=TIMEOUT, check=True,
        ).stderr.decode(errors="replace")  # fmt: skip
    except (subprocess.SubprocessError, OSError):
        return None
    loudness = re.search(r"^\s*I:\s*(-?[\d.]+) LUFS", report, re.M)
    peak = re.search(r"^\s*Peak:\s*(-?[\d.]+) dBFS", report, re.M)
    if not loudness or not peak:
        return None
    return float(loudness.group(1)), float(peak.group(1))


def correction(loudness, peak):
    """The gain, in dB, that a song needs."""
    if loudness < SILENT:
        return 0.0
    gain = min(TARGET - loudness, CEILING + MAX_LIMITING - peak)
    # A song with high peaks is not made even quieter because of them.
    if loudness < TARGET:
        gain = max(0.0, gain)
    return gain if abs(gain) >= TOLERANCE else 0.0


def codec_args(path):
    """ffmpeg arguments to encode an audio file with the volume corrected, or to copy
    it if there is no need."""
    measured = measure(path)
    gain = correction(*measured) if measured else 0.0
    if not gain:
        return ["-c:a", "copy"]
    audio_filter = "volume={:.2f}dB".format(gain)
    if measured[1] + gain > CEILING:
        audio_filter += ",alimiter=limit={}dB:level=false:latency=true".format(CEILING)
    return ["-af", audio_filter, "-c:a", "aac", "-b:a", "256k"]
