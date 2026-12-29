"""Exercise remote GPU extensions with synthetic data and no provider access."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
from remote_gpu import attach, describe_remote, verified, MAX_FILE


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.src = json.loads((ROOT / "examples/remote-gpu.example.json").read_text())
        self.now = self.src["sampled_at"]

    def describe(self, dt=0):
        return describe_remote(self.src, "node", self.now, self.now + dt)

    def test_expiry_is_per_source(self):
        self.assertEqual(self.describe()["status"], "allocated")
        self.assertIsNotNone(self.describe(79)["gpu"])
        self.assertIsNone(self.describe(80)["gpu"])
        self.assertEqual(self.describe(115)["session"]["phase"], "unknown")
        self.assertEqual(self.describe(115)["status"], "allocated")
        self.assertEqual(self.describe(120)["status"], "expired")
        self.assertIsNone(self.describe(120)["queue"])
        self.src["account"]["sampled_at"] = self.now - 181
        self.assertEqual(self.describe()["status"], "expired")
        self.assertEqual(self.describe()["queue"]["ready"], 2)
        self.assertIsNotNone(self.describe()["gpu"])

    def test_no_instance_is_distinct_from_auth_failure(self):
        a = self.src["account"]
        a.update(assignments=0, rate_cu_h=0, accelerators=[], sampled_at=self.now)
        self.assertEqual(self.describe()["status"], "unallocated")
        self.assertIsNone(self.describe()["gpu"])
        a.update(status="auth", balance_cu=None, rate_cu_h=None, assignments=None)
        self.assertEqual(self.describe()["status"], "auth")
        self.assertEqual(verified([self.src], self.now), [self.src])
        self.assertIsNone(self.describe()["account"]["assignments"])

    def test_whitelist_and_independent_slots(self):
        for block, key, value in [
            (None, "slot", False), (None, "provider", "unsupported"),
            (None, "sampled_at", self.now + 10), ("account", "status", "unknown"),
            ("account", "balance_cu", float("nan")), ("account", "rate_cu_h", -1),
            ("account", "assignments", True), ("account", "accelerators", ["user@example.org"]),
            ("account", "credentials", "opaque"), ("session", "step", 101),
            ("session", "phase", "task-name"), ("queue", "running", -1),
            ("gpu", "util", 101), ("gpu", "used_mib", 999999),
            ("gpu", "uuid", "opaque"), ("gpu", "sampled_at", self.now + 42),
        ]:
            with self.subTest(block=block, key=key):
                copy = deepcopy(self.src)
                (copy[block] if block else copy)[key] = value
                self.assertEqual(verified([copy], self.now), [])
        second = dict(self.src, slot=2)
        self.assertEqual(verified([self.src, second, self.src], self.now), [self.src, second])
        self.assertEqual(verified([self.src] * 5, self.now), [])

    def test_never_relay_raw_files_or_block_on_pipes(self):
        report = json.dumps(dict(sampled_at=self.now)).encode()
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / "slot.json"
            self.assertEqual(attach(report, [p]), report)
            for text in ('{"token":"private"}', 'x' * (MAX_FILE + 1), '{"a":1,"a":2}', '[' * 2000):
                p.write_text(text)
                self.assertEqual(attach(report, [p]), report)
            p.unlink()
            p.symlink_to(ROOT / "examples/remote-gpu.example.json")
            self.assertEqual(attach(report, [p]), report)
            p.unlink()
            os.mkfifo(p)
            self.assertEqual(attach(report, [p]), report)
