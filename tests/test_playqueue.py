import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from catt import queue_player
from catt import resume
from catt.playqueue import Entry
from catt.playqueue import PlaylistLink
from catt.playqueue import PlayQueue
from catt.queue_player import QueuePlayer
from catt.sponsorblock import Segment

A, B, C, D = ("aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "ddddddddddd")
WATCH = "https://www.youtube.com/watch?v="


def entries(*ids):
    return [Entry(i, title=i[0], duration=10, playlist_id="PL1") for i in ids]


class TestLink(unittest.TestCase):
    def test_playlists(self):
        link = PlaylistLink.parse(WATCH + A + "&list=PL1&index=3&t=42s")
        self.assertEqual((link.video_id, link.playlist_id), (A, "PL1"))
        self.assertEqual(link.video_url, WATCH + A + "&t=42s")
        link = PlaylistLink.parse("https://www.youtube.com/playlist?list=PL1")
        self.assertEqual((link.video_id, link.playlist_id), (None, "PL1"))
        link = PlaylistLink.parse("https://youtu.be/{}?list=PL1".format(A))
        self.assertEqual((link.video_id, link.playlist_id), (A, "PL1"))

    def test_music_song(self):
        link = PlaylistLink.parse("https://music.youtube.com/watch?v=" + A)
        self.assertEqual((link.video_id, link.playlist_id), (A, None))

    def test_others(self):
        for url in (
            WATCH + A,
            "https://www.youtube.com/@someone",
            "https://vimeo.com/1?list=PL1",
            "/home/me/video.mp4",
            WATCH + "bad&list=PL1",
        ):
            self.assertIsNone(PlaylistLink.parse(url), url)
        link = PlaylistLink.parse(WATCH + A + "&t=9", single=True)
        self.assertEqual((link.video_id, link.video_url), (A, WATCH + A + "&t=9"))


class TestHostileLink(unittest.TestCase):
    def test_ids(self):
        for query in ("v={}%0A", "v={}&list=PL1%26a=b", "v={}&list=PL%23__youtubedl"):
            url = "https://www.youtube.com/watch?" + query.format("a" * 11)
            self.assertIsNone(PlaylistLink.parse(url, single=True), url)


class TestQueue(unittest.TestCase):
    def test_starts_at_the_video(self):
        link = PlaylistLink.parse(WATCH + B + "&list=PL1&t=9")
        queue = PlayQueue.from_playlist(entries(A, B, C), link)
        self.assertEqual((queue.current.video_id, queue.position), (B, "2/3"))
        self.assertEqual(queue.current.url, WATCH + B + "&t=9")
        self.assertTrue(queue.has_previous)

    def test_video_not_in_the_playlist(self):
        link = PlaylistLink.parse(WATCH + D + "&list=PL1")
        queue = PlayQueue.from_playlist(entries(A, B), link)
        self.assertEqual([e.video_id for e in queue.entries], [D, A, B])

    def test_shuffle_keeps_the_video_first(self):
        link = PlaylistLink.parse(WATCH + B + "&list=PL1")
        queue = PlayQueue.from_playlist(entries(A, B, C, D), link, shuffle=True)
        self.assertEqual(queue.current.video_id, B)
        self.assertEqual({e.video_id for e in queue.entries}, {A, B, C, D})

    def test_autoplay(self):
        more = mock.Mock(side_effect=[entries(A, B, C), entries(A, B, C)])
        queue = PlayQueue(entries(A, B), more=more)
        self.assertTrue(queue.advance())
        more.assert_not_called()
        self.assertTrue(queue.advance())
        self.assertEqual(queue.current.video_id, C)
        # Nothing new: that's the end.
        self.assertTrue(queue.has_next)
        self.assertFalse(queue.advance())
        self.assertFalse(queue.has_next)

    def test_autoplay_after_a_guest(self):
        for guest in False, True:
            last = Entry(A, guest=guest)
            queue = PlayQueue([last], more=lambda _: entries(B, C))
            queue.peek()
            self.assertEqual([e.guest for e in queue.entries], [guest] * 3)

    def test_drop(self):
        queue = PlayQueue(entries(A, B, C))
        queue.drop(queue.peek())
        self.assertEqual(queue.upcoming.video_id, C)
        queue.drop(queue.current)
        self.assertEqual(queue.current.video_id, A)


class TestResume(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patch = mock.patch.dict(os.environ, {"XDG_STATE_HOME": folder.name})
        patch.start()
        self.addCleanup(patch.stop)

    def test_ignores_what_was_cast_by_mistake(self):
        self.assertIsNone(resume.last())
        resume.save("a", "url-a", "A", 3, 200, queue="1", played=600)
        resume.save("b", "url-b", "B", 5, 200, queue="2", played=5)
        self.assertEqual(resume.last()["url"], "url-a")
        resume.save("b", "url-b", "B", 5, 200, queue="2", played=50)
        self.assertEqual(resume.last()["queue"], "2")

    def test_queue_keeps_its_order(self):
        queue = PlayQueue(entries(C, A, B))
        resume.save_queue("1", [e.to_dict() for e in queue.entries])
        again = [Entry(**e) for e in resume.load_queue("1")]
        link = PlaylistLink.parse(WATCH + A + "&list=PL1", single=True)
        queue = PlayQueue.from_playlist(again, link)
        self.assertEqual((queue.current.video_id, queue.upcoming.video_id), (A, B))
        for missing in ("2", None):
            self.assertIsNone(resume.load_queue(missing))


class TestChanges(unittest.TestCase):
    def setUp(self):
        self.queue = PlayQueue(entries(A, B, C, D))
        self.queue.advance()

    def ids(self):
        return "".join(e.video_id[0] for e in self.queue.entries)

    def test_only_what_is_yet_to_play_changes(self):
        a, b, c, d = self.queue.entries
        self.assertFalse(self.queue.move(a))
        self.assertFalse(self.queue.move(d, before=b))
        self.assertFalse(self.queue.remove(b))
        self.assertTrue(self.queue.move(d, before=c))
        self.assertEqual(self.ids(), "abdc")
        self.assertTrue(self.queue.move(d))
        self.assertEqual(self.ids(), "abcd")
        self.assertTrue(self.queue.remove(c))
        self.assertEqual((self.ids(), self.queue.current), ("abd", b))

    def test_the_next_is_settled_once_given(self):
        _, _, c, d = self.queue.entries
        self.assertFalse(self.queue.give(d))
        self.assertTrue(self.queue.give(c))
        self.assertFalse(self.queue.remove(c))
        self.assertFalse(self.queue.move(d, before=c))
        self.queue.add(entries(A), following=True)
        self.assertEqual(self.ids(), "abcad")
        self.queue.clear()
        self.assertEqual(self.ids(), "abc")
        self.queue.advance()
        self.assertIsNone(self.queue.settled)

    def test_versions_and_limit(self):
        before = self.queue.version
        self.queue.add(entries(A))
        self.assertGreater(self.queue.version, before)
        with mock.patch("catt.playqueue.MAX_QUEUE", 6):
            self.assertEqual(self.queue.add(entries(B, C, D)), 1)

    def test_jump(self):
        a = self.queue.entries[0]
        self.assertTrue(self.queue.jump(a))
        self.assertEqual(self.queue.current, a)
        self.assertFalse(self.queue.jump(entries(A)[0]))


class FakeCast:
    """A device that plays what it is told, until the test says otherwise."""

    cc_name = "TV"
    app_active = is_connected = True
    other_app = False
    losses = 0

    def __init__(self):
        self.loaded, self.seeks, self.killed = [], [], False
        self.rejects = set()
        self.media_status = self.status(None, "UNKNOWN")

    @staticmethod
    def status(content_id, state, position=0, reason=None):
        return SimpleNamespace(
            content_id=content_id,
            player_state=state,
            idle_reason=reason,
            adjusted_current_time=position,
            duration=10,
        )

    def add_media_listener(self, listener):
        pass

    def play_media_url(self, url, current_time=None, **kwargs):
        self.loaded.append((url, current_time))
        if url in self.rejects:
            self.media_status = self.status(url, "IDLE", reason="ERROR")
        else:
            # Like the real one: at first, with the end of the previous video.
            self.media_status = self.status(url, "IDLE", reason="INTERRUPTED")
            playing = self.status(url, "PLAYING", current_time or 0)
            threading.Timer(
                0.15, lambda: setattr(self, "media_status", playing)
            ).start()

    def seek(self, position):
        self.seeks.append(position)
        self.at(position)

    def at(self, position):
        url = self.media_status.content_id
        self.media_status = self.status(url, "PLAYING", position)

    def finish(self, reason="FINISHED"):
        url = self.media_status.content_id
        self.media_status = self.status(url, "IDLE", reason=reason)

    def kill(self):
        self.killed = True


class FakePrepared:
    broken = ()
    segments_of = {}
    stopped = []
    made = 0
    hq = None
    is_song = has_lyrics_track = drawing = quick = False
    lyrics = None
    delays = {}

    def __init__(self, get_entry, *args):
        self.get_entry, self.entry, self.error = get_entry, None, None
        self.stream = self.hq = self.port = self.lyrics_kind = None
        self.tracks, self.media_info = [], {}
        self.mode, self.base = args[-2:]
        FakePrepared.made += 1
        # Not the list of all those stopped.
        self.stopped = False
        self.full_screen = self.mode == "karaoke"
        self.segments = []
        self.ready = threading.Event()
        self.complete = True
        self.delay = 0

    def set_delay(self, seconds):
        self.delay = seconds

    def start(self):
        self.entry = self.get_entry()
        if self.entry:
            vid = self.entry.video_id
            if vid in self.broken:
                self.error = "unavailable"
            self.delay = self.delays.get(vid, 0)
            self.segments = [Segment(*s) for s in self.segments_of.get(vid, ())]
            self.stream = SimpleNamespace(
                video_url=vid, video_title=vid[0], video_id=vid, port=1, start_time=None,
                guessed_content_type=None, video_thumbnail=None, stream_type="BUFFERED",
                media_info=None, auto_tracks=[], uploader="x", duration=10, is_local_file=False,
                extractor="youtube",
            )  # fmt: skip
        self.ready.set()

    def wants_full_screen(self, mode):
        return mode == "karaoke"

    def stop(self):
        if self.entry:
            FakePrepared.stopped.append(self.entry.video_id)


class TestPlayer(unittest.TestCase):
    def setUp(self):
        FakePrepared.broken, FakePrepared.segments_of = (), {}
        FakePrepared.stopped, FakePrepared.made = [], 0
        FakePrepared.lyrics, FakePrepared.delays = None, {}
        self.captions = mock.Mock()
        self.mode = "auto"
        self.store = mock.Mock()
        self.store.get_position.return_value = None
        for name, value in (
            ("Prepared", FakePrepared),
            ("MprisBridge", mock.Mock()),
            ("resume_store", self.store),
            ("captions.Captions", lambda cst: self.captions),
            ("captions.get_mode", lambda: self.mode),
            ("captions.get_delay", lambda vid: FakePrepared.delays.get(vid, 0)),
            ("DELAY_SETTLES", 0.1),
            ("POLL_INTERVAL", 0.01),
            ("IDLE_GRACE", 0.1),
        ):
            patch = mock.patch("catt.queue_player." + name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.cast = FakeCast()
        self.superseded = None
        self.error = None
        self.thread = None
        # Before the patches end: it would go on during the next test.
        self.addCleanup(self.end)

    def end(self):
        if self.thread and self.thread.is_alive():
            self.superseded = time.monotonic() - 1
            self.thread.join(5)

    def play(self, queue, **kwargs):
        self.player = QueuePlayer(
            self.cast, None, queue, lambda: self.superseded, 0.05, **kwargs
        )

        def run():
            try:
                self.player.run()
            except Exception as e:
                self.error = e

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def wait_loaded(self, *ids):
        self.wait(lambda: [u for u, _ in self.cast.loaded] == list(ids), ids)
        if ids[-1] not in self.cast.rejects:
            self.wait(lambda: self.cast.media_status.player_state == "PLAYING")
            time.sleep(0.15)

    def wait(self, condition, what=""):
        deadline = time.monotonic() + 5
        while not condition():
            self.assertLess(time.monotonic(), deadline, (what, self.cast.loaded))
            time.sleep(0.01)

    def wait_end(self):
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())

    def test_learns_the_title(self):
        queue = PlayQueue([Entry(A)])
        self.play(queue)
        self.wait_loaded(A)
        entry = queue.current
        self.assertEqual((entry.title, entry.channel, entry.duration), ("a", "x", 10))

    def test_plays_in_order_and_ends(self):
        self.play(PlayQueue(entries(A, B)))
        self.wait_loaded(A)
        self.cast.finish()
        self.wait_loaded(A, B)
        self.cast.finish()
        self.wait_end()
        self.assertIsNone(self.error)
        self.assertEqual(set(FakePrepared.stopped), {A, B})

    def test_next_and_previous(self):
        self.play(PlayQueue(entries(A, B, C)))
        self.wait_loaded(A)
        self.player.request("next")
        self.wait_loaded(A, B)
        # Well into it: starts it over. At its beginning: goes back.
        self.cast.at(8)
        self.player.request("previous")
        self.wait(lambda: self.cast.seeks == [0])
        self.player.request("previous")
        self.wait_loaded(A, B, A)
        # On the first one there is nothing before.
        self.player.request("previous")
        self.wait(lambda: self.cast.seeks == [0, 0])

    def test_jump_and_changes_while_playing(self):
        queue = PlayQueue(entries(A, B, C, D))
        a, b, c, d = queue.entries
        self.play(queue)
        self.wait_loaded(A)
        # The one that was ready is not the next anymore.
        queue.move(d, before=b)
        self.wait(lambda: B in FakePrepared.stopped)
        self.cast.finish()
        self.wait_loaded(A, D)
        self.player.jump(c)
        self.wait_loaded(A, D, C)
        self.player.jump(a)
        self.wait_loaded(A, D, C, A)
        self.assertEqual(queue.current, a)
        self.assertEqual(self.player.playing.entry, a)
        self.cast.finish("CANCELLED")
        self.wait_end()
        self.assertIsNone(self.error)

    def test_goes_on_after_an_outage(self):
        self.cast.prep_app = mock.Mock()
        self.cast.ask_status = lambda callback: callback()
        self.play(PlayQueue(entries(A, B)))
        self.wait_loaded(A)
        self.cast.at(7)
        time.sleep(0.1)
        with mock.patch("catt.queue_player.UNFINISHED", 1):
            with mock.patch("catt.outage.STOPPED_WAIT", 0.1):
                self.cast.media_status = self.cast.status(None, "UNKNOWN")
                self.cast.app_active = False
                self.cast.losses += 1
                self.wait(self.cast.prep_app.mock_calls.__len__)
                self.cast.app_active = True
                self.wait_loaded(A, A)
        self.assertEqual(self.cast.loaded[-1], (A, 7))
        self.assertIsNone(self.error)

    def test_does_not_wait_for_the_lyrics(self):
        """The video plays until they are drawn; skipping it stops drawing them."""
        slow = []

        class Drawn(FakePrepared):
            def start(self):
                super().start()
                self.full_screen = not self.quick
                if self.quick:
                    self.stream.video_url += "-video"
                elif self.entry:
                    self.drawing = True
                    self.ready.clear()
                    slow.append(self)

        self.mode = "karaoke"
        with mock.patch.object(queue_player, "Prepared", Drawn):
            self.play(PlayQueue(entries(A, B, C)), show_lyrics=True)
            self.wait_loaded(A + "-video")
            self.cast.at(4)
            time.sleep(0.05)
            slow[0].ready.set()
            self.wait_loaded(A + "-video", A)
            self.assertAlmostEqual(self.cast.loaded[-1][1], 4, delta=1)
            self.player.request("next")
            self.wait_loaded(A + "-video", A, B + "-video")
            self.player.request("next")
            self.wait_loaded(A + "-video", A, B + "-video", C + "-video")
            self.assertIn(B, FakePrepared.stopped)
            self.cast.finish("CANCELLED")
            self.wait_end()
        self.assertIsNone(self.error)

    def test_lyrics_found_later_are_added(self):
        slow, adopted = [], []

        class Looking(FakePrepared):
            is_song = True

            def start(self):
                super().start()
                if not self.quick:
                    self.drawing = True
                    self.ready.clear()
                    slow.append(self)

            def adopt_lyrics(self, other):
                adopted.append((self.quick, other))

        with mock.patch.object(queue_player, "Prepared", Looking):
            self.play(PlayQueue(entries(A)), show_lyrics=True)
            self.wait_loaded(A)
            shown = self.captions.show.call_count
            slow[0].ready.set()
            self.wait(lambda: adopted)
            self.assertEqual(adopted, [(True, slow[0])])
            self.wait(lambda: self.captions.show.call_count > shown)
            self.assertEqual(len(self.cast.loaded), 1)
            self.cast.finish()
            self.wait_end()
        self.assertIsNone(self.error)

    def test_going_back_reuses_the_streams(self):
        class WithStream(FakePrepared):
            def start(self):
                super().start()
                if self.entry:
                    self.hq = mock.Mock(
                        description="HD", url=self.entry.video_id, succeeded=False
                    )

        with mock.patch.object(queue_player, "Prepared", WithStream):
            self.play(PlayQueue(entries(A, B)))
            self.wait_loaded(A)
            self.player.request("next")
            self.wait_loaded(A, B)
            self.player.request("previous")
            self.wait_loaded(A, B, A)
            self.player.request("next")
            self.wait_loaded(A, B, A, B)
            self.assertEqual((FakePrepared.made, FakePrepared.stopped), (2, []))
            self.cast.finish("CANCELLED")
            self.wait_end()
        self.assertEqual(set(FakePrepared.stopped), {A, B})

    def test_stop_or_replaced(self):
        for end in (
            lambda: self.cast.finish("CANCELLED"),
            lambda: setattr(
                self.cast, "media_status", FakeCast.status("other", "PLAYING")
            ),
            lambda: setattr(self, "superseded", time.monotonic()),
        ):
            self.cast, self.superseded = FakeCast(), None
            self.play(PlayQueue(entries(A, B)))
            self.wait_loaded(A)
            end()
            self.wait_end()
            self.assertEqual(len(self.cast.loaded), 1)
            self.assertFalse(self.cast.killed)
            self.assertTrue(self.store.save.called)

    def test_skips_what_cannot_be_played(self):
        FakePrepared.broken = (B,)
        self.cast.rejects = {C}
        self.play(PlayQueue(entries(A, B, C, D)))
        self.wait_loaded(A)
        self.cast.finish()
        self.wait_loaded(A, C, D)

    def test_gives_up(self):
        FakePrepared.broken = (A, B, C, D)
        self.play(PlayQueue(entries(A, B, C, D, "eeeeeeeeeee")))
        self.wait_end()
        self.assertIn("unavailable", str(self.error))

    def test_non_music_parts(self):
        FakePrepared.segments_of = {
            A: [
                (0, 3, "music_offtopic", "auto"),
                (5, 6, "music_offtopic", "auto"),
                (8, 10, "music_offtopic", "auto"),
            ]
        }
        self.play(PlayQueue(entries(A, B)), sb_actions={"music_offtopic": "auto"})
        self.wait_loaded(A)
        self.assertEqual(self.cast.loaded[0], (A, 3))
        time.sleep(0.1)
        self.cast.at(5.1)
        self.wait(lambda: self.cast.seeks == [6])
        time.sleep(1.1)
        self.cast.at(8.1)
        self.wait_loaded(A, B)
        self.assertEqual(self.cast.seeks, [6])

    def test_changing_how_the_lyrics_are_shown(self):
        self.play(PlayQueue(entries(A, B)), show_lyrics=True)
        self.wait_loaded(A)
        self.cast.at(4)
        # Under the video: nothing to load again.
        self.mode = "under"
        self.wait(lambda: self.captions.show_lyrics.call_args == mock.call(True))
        self.assertEqual(self.cast.loaded, [(A, 0)])
        # Full screen: the same video goes on where it was.
        self.mode = "karaoke"
        self.wait_loaded(A, A)
        self.assertEqual(self.cast.loaded[1], (A, 4))
        self.assertIsNotNone(self.player._playing.base)
        self.cast.finish()
        self.wait_loaded(A, A, B)
        self.assertTrue(self.player._playing.full_screen)

    def test_says_when_it_really_plays(self):
        said = []
        with mock.patch(
            "catt.queue_player.echo_started",
            lambda: said.append(self.cast.media_status.player_state),
        ):
            self.play(PlayQueue(entries(A, B)))
            self.wait_loaded(A)
            self.wait(lambda: said)
        self.assertEqual(said, ["PLAYING"])

    def test_delaying_the_lyrics(self):
        FakePrepared.lyrics = SimpleNamespace(synced=True)
        self.play(PlayQueue(entries(A, B)), show_lyrics=True)
        self.wait_loaded(A)
        # As subtitles: only written again.
        FakePrepared.delays[A] = 0.5
        self.wait(lambda: self.player._playing.delay == 0.5)
        self.assertEqual(self.cast.loaded, [(A, 0)])
        # Drawn: another version, once.
        self.mode = "karaoke"
        self.wait_loaded(A, A)
        self.cast.at(4)
        FakePrepared.delays[A] = -1
        self.wait_loaded(A, A, A)
        self.assertEqual(self.player._playing.delay, -1)
        time.sleep(0.3)
        self.assertEqual(self.cast.loaded[2:], [(A, 4)])

    def test_a_delay_that_fails_is_not_tried_forever(self):
        FakePrepared.lyrics = SimpleNamespace(synced=True)
        self.mode = "karaoke"
        self.play(PlayQueue(entries(A, B)), show_lyrics=True)
        self.wait_loaded(A)
        made = FakePrepared.made
        FakePrepared.broken = (A,)
        FakePrepared.delays[A] = 1
        time.sleep(0.6)
        self.assertLessEqual(FakePrepared.made - made, 2)
        self.assertEqual(self.cast.loaded, [(A, 0)])

    def test_resumes_only_the_first(self):
        self.store.get_position.return_value = 7
        self.play(PlayQueue(entries(A, B)), resume=True)
        self.wait_loaded(A)
        self.cast.finish()
        self.wait_loaded(A, B)
        self.assertEqual(self.cast.loaded, [(A, 7), (B, 0)])


if __name__ == "__main__":
    unittest.main()
