import unittest

from catt.local_stream import make_plan
from catt.local_stream import parse_prefs


def video(codec="h264", width=1920, height=1080, fps="24000/1001", **extra):
    return {
        "index": 0,
        "codec_type": "video",
        "codec_name": codec,
        "width": width,
        "height": height,
        "avg_frame_rate": fps,
        "pix_fmt": extra.pop("pix_fmt", "yuv420p"),
        "profile": extra.pop("profile", "High"),
        "level": extra.pop("level", 41),
        **extra,
    }


def audio(index, codec="aac", lang="", channels=2, default=False, title=""):
    return {
        "index": index,
        "codec_type": "audio",
        "codec_name": codec,
        "channels": channels,
        "tags": {"language": lang, "title": title},
        "disposition": {"default": int(default)},
    }


def sub(index, codec="subrip", lang="", default=False, forced=False, title=""):
    return {
        "index": index,
        "codec_type": "subtitle",
        "codec_name": codec,
        "tags": {"language": lang, "title": title},
        "disposition": {"default": int(default), "forced": int(forced)},
    }


def info(*streams, duration="600"):
    return {"streams": list(streams), "format": {"duration": duration}}


ANIME = info(
    video("hevc", pix_fmt="yuv420p10le", profile="Main 10"),
    audio(1, "ac3", "jpn", 6, default=True),
    audio(2, "aac", "spa", 2, title="Castellano"),
    audio(3, "eac3", "spa", 6, title="Latino"),
    sub(4, "ass", "spa", title="Castellano"),
    sub(5, "subrip", "eng", default=True),
    sub(6, "hdmv_pgs_subtitle", "spa", forced=True, title="Forzados"),
)


class TestPrefs(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_prefs(" ja, ES ,,2"), ["ja", "es", "2"])
        self.assertEqual(parse_prefs(None), [])


class TestPlan(unittest.TestCase):
    def plan(self, data=ANIME, path="a.mkv", **kw):
        return make_plan(path, data, **kw)

    def test_defaults(self):
        plan = self.plan()
        self.assertEqual(plan.audio.language, "jpn")  # default disposition
        self.assertEqual(plan.sub.index, 6)  # forced wins over default
        self.assertTrue(plan.burn_subs)
        self.assertFalse(plan.copy_video)
        self.assertFalse(plan.copy_audio)  # AC3 5.1
        self.assertTrue(plan.needs_processing)
        self.assertEqual(plan.duration, 600.0)

    def test_choose_by_language_number_and_name(self):
        self.assertEqual(self.plan(audio_pref="es").audio.index, 2)
        self.assertEqual(self.plan(audio_pref="spa").audio.index, 2)
        self.assertEqual(self.plan(audio_pref="3").audio.index, 3)
        self.assertEqual(self.plan(audio_pref="latino").audio.index, 3)
        self.assertEqual(self.plan(audio_pref="japonés").audio.index, 1)
        self.assertEqual(self.plan(subs_pref="en").sub.index, 5)
        self.assertEqual(self.plan(subs_pref="castellano").sub.index, 4)

    def test_preference_order(self):
        self.assertEqual(self.plan(audio_pref="fr,es").audio.index, 2)

    def test_no_match_falls_back_with_warning(self):
        plan = self.plan(audio_pref="fr")
        self.assertEqual(plan.audio.index, 1)
        self.assertEqual(len(plan.warnings), 1)

    def test_subs_off(self):
        plan = self.plan(subs_pref="off")
        self.assertIsNone(plan.sub)
        self.assertTrue(plan.subs_off)

    def test_external_subs_win_over_default_track(self):
        data = info(video(), audio(1), sub(2, lang="eng", default=True))
        self.assertIsNone(self.plan(data, external_subs=True).sub)
        # ...unless a track is asked for explicitly.
        self.assertEqual(
            self.plan(data, external_subs=True, subs_pref="en").sub.index, 2
        )

    def test_compatible_mp4_is_cast_directly(self):
        data = info(video(), audio(1), audio(2, lang="spa"))
        self.assertFalse(self.plan(data, path="a.mp4").needs_processing)
        # The second audio track needs a remux (copy, no conversion).
        plan = self.plan(data, path="a.mp4", audio_pref="2")
        self.assertTrue(plan.needs_processing)
        self.assertFalse(plan.converts)

    def test_compatible_mkv_is_remuxed(self):
        plan = self.plan(info(video(), audio(1)), path="a.mkv")
        self.assertTrue(plan.needs_processing)
        self.assertFalse(plan.converts)

    def test_limits(self):
        # 4K is scaled down to 1080p
        plan = self.plan(info(video(width=3840, height=2160), audio(1)), path="a.mp4")
        self.assertEqual(plan.scale_to, (1920, 1080))
        self.assertFalse(plan.copy_video)
        # 1080p60 to 720p60
        plan = self.plan(info(video(fps="60/1"), audio(1)), path="a.mp4")
        self.assertEqual(plan.scale_to, (1280, 720))
        # 10-bit H.264
        plan = self.plan(info(video(pix_fmt="yuv420p10le", profile="High 10")))
        self.assertFalse(plan.copy_video)

    def test_webm_vp9_direct(self):
        data = info(video("vp9", profile=None), audio(1, "opus"))
        self.assertFalse(self.plan(data, path="a.webm").needs_processing)

    def test_not_a_video(self):
        self.assertIsNone(self.plan(info(audio(0))))
        cover = video("mjpeg", disposition={"attached_pic": 1})
        self.assertIsNone(self.plan(info(cover, audio(1))))
        self.assertIsNone(make_plan("a.mkv", None))


if __name__ == "__main__":
    unittest.main()
