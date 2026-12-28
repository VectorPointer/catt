import unittest
from types import SimpleNamespace
from unittest import mock

from catt.error import CastError
from catt.outage import Outage


def status(state="PLAYING", reason=None, content_id="x"):
    return SimpleNamespace(
        player_state=state, idle_reason=reason, content_id=content_id
    )


NOTHING = status("UNKNOWN", content_id=None)


class TestOutage(unittest.TestCase):
    def setUp(self):
        self.now = 100
        patch = mock.patch("catt.outage._clock", lambda: self.now)
        patch.start()
        self.addCleanup(patch.stop)
        self.cst = mock.Mock(losses=0, is_connected=True, other_app=False)
        self.outage = Outage(self.cst)

    def judge(self, what, after=0.3, unfinished=True, paused=False):
        self.now += after
        ours = what.content_id == "x"
        return self.outage.judge(what, ours, unfinished, paused)

    def answer(self):
        self.cst.ask_status.call_args[0][0]()

    def test_nothing_happens(self):
        for what in status(), status("IDLE", "ERROR"), NOTHING:
            self.assertIsNone(self.judge(what))
        self.cst.ask_status.assert_not_called()

    def test_suspended_and_it_went_on(self):
        self.assertIsNone(self.judge(status()))
        # What it says is from before.
        self.assertEqual(self.judge(status(), after=12), "wait")
        self.assertEqual(self.judge(status()), "wait")
        self.cst.ask_status.assert_called_once()
        self.answer()
        self.assertIsNone(self.judge(status()))

    def test_it_gave_up(self):
        for ended in (
            NOTHING, status("IDLE", "ERROR"), status("IDLE", "FINISHED"),
            status("BUFFERING"),
        ):  # fmt: skip
            self.judge(status(), after=100)
            self.judge(status(), after=12)
            self.answer()
            self.assertEqual(self.judge(ended), "wait")
            verdicts = [self.judge(ended, after=1) for _ in range(9)]
            self.assertIn("reload", verdicts)
            # Only once: if it goes on failing, it isn't because of this.
            self.assertIsNone(verdicts[-1])

    def test_the_connection_is_lost(self):
        self.cst.is_connected, self.cst.losses = False, 1
        for _ in range(30):
            self.assertEqual(self.judge(NOTHING, after=1), "wait")
        self.cst.is_connected = True
        self.cst.ask_status.side_effect = CastError
        for _ in range(9):
            self.assertEqual(self.judge(NOTHING, after=1), "wait")
        verdicts = [self.judge(NOTHING, after=1) for _ in range(3)]
        self.assertIn("reload", verdicts)

    def test_a_quick_reconnection(self):
        self.cst.losses = 1
        self.assertEqual(self.judge(NOTHING), "wait")
        self.answer()
        self.assertIsNone(self.judge(status()))

    def test_stopped_by_somebody(self):
        for how in (
            {"what": status("IDLE", "CANCELLED")},
            {"what": status("IDLE", "FINISHED"), "unfinished": False},
            {"what": status(content_id="other")},
            {"what": NOTHING, "paused": True},
        ):
            self.judge(status(), after=100)
            self.judge(status(), after=12)
            self.answer()
            self.assertIsNone(self.judge(**how))
        self.cst.other_app = True
        self.assertIsNone(self.judge(NOTHING))

    def test_one_after_the_other(self):
        for _ in range(3):
            self.judge(status(), after=80)
            self.answer()
            self.assertIsNone(self.judge(status()))
        self.judge(status(), after=80)
        self.answer()
        verdicts = [self.judge(NOTHING, after=1) for _ in range(4)]
        self.assertIn("reload", verdicts)

    def test_too_long(self):
        self.judge(status(), after=3600)
        self.answer()
        # It didn't need this computer.
        self.assertIsNone(self.judge(status()))
        with self.assertRaises(CastError):
            for _ in range(5):
                self.judge(NOTHING, after=1)
        self.outage = Outage(self.cst)
        self.cst.is_connected = False
        with self.assertRaises(CastError):
            for _ in range(130):
                self.judge(NOTHING, after=1)


if __name__ == "__main__":
    unittest.main()
