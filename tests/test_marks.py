import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dashboard'))
import multiprocessing
import tempfile
import unittest
from unittest.mock import patch

from marks import Marks


def _compete(args):
    path, owner = args
    try:
        return Marks(path).take("gpu", owner, 1, 0, "open", "")
    except ValueError:
        return None


class MarkTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "marks.db"
        self.m = Marks(self.path)

    def status(self):
        return self.m.get("gpu", "open", "默认")

    def test_initial_state_and_optimistic_updates(self):
        self.assertEqual(self.status(), dict(policy="open", note="默认", revision=0, claim=None))
        self.assertIsNone(self.m.edit("gpu", "short", "", 0))
        other = Marks(self.path)
        with self.assertRaises(ValueError):
            other.edit("gpu", "paused", "旧页面", 0)
        self.assertEqual(other.get("gpu", "paused", "默认"),
                         dict(policy="short", note="", revision=1, claim=None))

    def test_policy_and_short_opt_in(self):
        for policy in ("paused", "reserved", "short"):
            for flag in (False, "true", 1):
                with self.assertRaises(ValueError):
                    self.m.take("gpu", "agent", 5, 0, policy, "", short=flag)
        for policy in ("paused", "reserved"):
            with self.assertRaises(ValueError):
                self.m.take("gpu", "agent", 5, 0, policy, "", short=True)
        self.m.edit("gpu", "short", "仅短任务", 0)
        with self.assertRaises(ValueError):
            self.m.take("gpu", "agent", 5, 1, "open", "")
        self.m.take("gpu", "agent", 5, 1, "open", "", short=True)
        self.assertEqual(self.status()["claim"]["owner"], "agent")

    def test_validation(self):
        for minutes in (0, 31, 1.5, True, "1"):
            with self.assertRaises(ValueError):
                self.m.take("gpu", "agent", minutes, 0, "open", "")
        for owner in ("!x", "a/b", "foo bar", "", "x"*65, "a\n", None):
            with self.assertRaises(ValueError):
                self.m.take("gpu", owner, 1, 0, "open", "")
        for policy, note, revision in (("bad", "", 0), ("paused", "甲"*101, 0),
                                      ("open", None, 0), ("open", "", False)):
            with self.assertRaises(ValueError):
                self.m.edit("gpu", policy, note, revision)
        self.m.edit("gpu", "open", "甲"*100, 0)
        self.assertEqual(self.status()["revision"], 1)

    @patch("marks.time.time", return_value=100)
    def test_edit_respects_live_claim_and_release_requires_ticket(self, _clock):
        ticket = self.m.take("gpu", "a_1.b-c", 30, 0, "open", "")
        self.m.edit("gpu", "paused", "维护", 1)
        self.assertEqual(self.status(), dict(policy="paused", note="维护", revision=2,
                                             claim={"owner": "a_1.b-c", "expires": 1900}))
        for node, value in (("other", ticket), ("gpu", "x"*43), ("gpu", ""), ("gpu", None)):
            with self.assertRaises(ValueError):
                self.m.release(node, value)
        self.m.release("gpu", ticket)
        with self.assertRaises(ValueError):
            self.m.release("gpu", ticket)
        self.assertEqual(self.status(), dict(policy="paused", note="维护", revision=3, claim=None))

    @patch("marks.time.time", return_value=100)
    def test_expiry_and_reuse(self, clock):
        old = self.m.take("gpu", "a", 1, 0, "open", "")
        with self.assertRaises(ValueError):
            self.m.take("gpu", "a", 1, 1, "open", "")
        clock.return_value = 160
        self.assertIsNone(self.status()["claim"])
        with self.assertRaises(ValueError):
            self.m.release("gpu", old)
        new = self.m.take("gpu", "b", 1, 1, "open", "")
        self.assertNotEqual(old, new)
        with self.assertRaises(ValueError):
            self.m.release("gpu", old)
        self.assertEqual(self.status()["claim"]["owner"], "b")

    def test_processes_share_one_hold(self):
        with multiprocessing.get_context("spawn").Pool(3) as pool:
            results = pool.map(_compete, [(self.path, str(i)) for i in range(6)])
        tickets = [r for r in results if r]
        self.assertEqual(len(tickets), 1)
        self.assertEqual(self.status()["revision"], 1)
        self.m.release("gpu", tickets[0])


if __name__ == "__main__":
    unittest.main()
