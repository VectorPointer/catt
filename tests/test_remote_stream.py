import unittest
from types import SimpleNamespace
from unittest import mock

from catt import remote_stream
from catt.error import CastError
from catt.remote_stream import better_file
from catt.remote_stream import has_drm
from catt.remote_stream import input_args
from catt.remote_stream import media_in
from catt.remote_stream import pick_formats

BASE = "https://site.test/news/1"


def fmt(name, **extra):
    return {
        "format_id": name,
        "url": "https://cdn.test/" + name,
        "protocol": "https",
        "ext": "mp4",
        **extra,
    }


def picked(*formats):
    result = pick_formats({"formats": list(formats)})
    return result and tuple(f and f["format_id"] for f in result)


class PickFormats(unittest.TestCase):
    def test_h264_over_more_resolution(self):
        h264 = fmt("a", vcodec="avc1.64001f", acodec="mp4a.40.2", height=720)
        vp9 = fmt("b", vcodec="vp9", acodec="opus", height=1080)
        self.assertEqual(picked(h264, vp9), ("a", None))

    def test_unknown_codec_prefers_mp4(self):
        self.assertEqual(
            picked(fmt("a", height=360), fmt("b", ext="avi", height=720)), ("a", None)
        )

    def test_separate_audio(self):
        video = fmt("v", vcodec="avc1.64001f", acodec="none", height=1080)
        opus = fmt("o", vcodec="none", acodec="opus", abr=160)
        aac = fmt("m", vcodec="none", acodec="mp4a.40.2", abr=128)
        self.assertEqual(picked(video, opus, aac), ("v", "m"))
        low, medium = fmt("l", vcodec="none"), fmt("h", vcodec="none")
        self.assertEqual(picked(low, medium, video), ("v", "h"))

    def test_nothing_to_play(self):
        self.assertIsNone(picked(fmt("a", has_drm=True, height=720)))
        self.assertIsNone(picked(fmt("a", protocol="mhtml")))
        self.assertIsNone(picked(fmt("a", height=2160)))


class InputArgs(unittest.TestCase):
    def test_playlists_cannot_read_files(self):
        args = input_args(fmt("a", protocol="m3u8_native"))
        protocols = args[args.index("-protocol_whitelist") + 1].split(",")
        self.assertNotIn("file", protocols)

    def test_reconnects_only_to_files(self):
        self.assertIn("-reconnect", input_args(fmt("a")))
        self.assertNotIn("-reconnect", input_args(fmt("a", protocol="m3u8_native")))

    def test_headers_cannot_add_others(self):
        args = input_args(fmt("a", http_headers={"Referer": "x\r\nEvil: 1"}))
        self.assertEqual(args[args.index("-headers") + 1].count("\r\n"), 1)


class Unreadable(unittest.TestCase):
    def open(self, data, errors):
        def probe(url, args, found):
            found.extend(errors)
            return data

        video = fmt("a", height=720)
        with mock.patch.object(remote_stream, "probe", side_effect=probe):
            remote_stream.RemoteStream({}, (video, None), "127.0.0.1", 1)

    def test_says_the_cause(self):
        with self.assertRaisesRegex(CastError, "can't be read: HTTP error 403"):
            self.open(None, ["HTTP error 403 Forbidden"])

    def test_not_a_video(self):
        with self.assertRaises(ValueError):
            self.open({"streams": []}, [])


class HasDrm(unittest.TestCase):
    def check(self, key):
        page = SimpleNamespace(text="#EXTM3U\n{}\n#EXTINF:6,\na.ts\n".format(key))
        with mock.patch.object(remote_stream.requests, "get", return_value=page):
            return has_drm(fmt("a", protocol="m3u8_native"))

    def test_playlists(self):
        fairplay = '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://x",KEYFORMAT="com.apple"'
        self.assertTrue(self.check(fairplay))
        self.assertFalse(self.check('#EXT-X-KEY:METHOD=AES-128,URI="key.bin"'))
        self.assertFalse(self.check("#EXT-X-VERSION:3"))


class MediaIn(unittest.TestCase):
    def test_json_ld(self):
        page = """<script type="application/ld+json">{"@graph": [{"@type":
        "VideoObject", "contentUrl": "https://cdn.test/v.mp4"}]}</script>"""
        self.assertEqual(media_in(page, BASE), ["https://cdn.test/v.mp4"])

    def test_tags(self):
        page = """<meta property="og:video" content="/player?id=1&amp;b=2">
        <video><source src='/v/1.m3u8'></video>
        <iframe src="//player.test/embed/7"></iframe>"""
        self.assertEqual(
            media_in(page, BASE),
            [
                "https://site.test/v/1.m3u8",
                "https://site.test/player?id=1&b=2",
                "https://player.test/embed/7",
            ],
        )

    def test_scripts(self):
        page = r'<script>x = {"u": "https:\/\/cdn.test\/a.m3u8?t=1"}</script>'
        self.assertEqual(media_in(page, BASE), ["https://cdn.test/a.m3u8?t=1"])

    def test_extension_in_the_middle(self):
        url = "https://cdn.test/a_,500,800,.mp4.csmil/master.m3u8"
        self.assertEqual(media_in('<script>x="%s"</script>' % url, BASE), [url])

    def test_images_are_not_videos(self):
        page = '<meta property="og:video" content="/favicon.ico">'
        self.assertEqual(media_in(page, BASE), [])

    def test_nothing(self):
        page = '<script type="application/ld+json">{bad</script><p>javascript:</p>'
        self.assertEqual(media_in(page, BASE), [])


class BetterFile(unittest.TestCase):
    def find(self, height, duration, current=404):
        stream = SimpleNamespace(
            plan=SimpleNamespace(video={"height": current}, duration=600),
            url_of_video="https://cdn.test/low.mp4",
            is_hls=False,
        )
        data = {
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": height * 16 // 9,
                    "height": height,
                }
            ],
            "format": {"duration": str(duration)},
        }
        found = ("t", ["https://cdn.test/high.mp4"])
        with (
            mock.patch.object(remote_stream, "find_media", return_value=found),
            mock.patch.object(remote_stream, "probe", return_value=data),
        ):
            result = better_file(BASE, stream)
        return result and result["url"]

    def test_same_video(self):
        self.assertEqual(self.find(1080, 601), "https://cdn.test/high.mp4")

    def test_another_video(self):
        self.assertIsNone(self.find(1080, 90))

    def test_not_better(self):
        self.assertIsNone(self.find(360, 600))
        self.assertIsNone(self.find(2160, 600))
        self.assertIsNone(self.find(1080, 600, current=720))


if __name__ == "__main__":
    unittest.main()
