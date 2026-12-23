"""Exercise the SSH boundary in isolated Python subprocesses with a fake local GPU."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ReadOnlyProbeTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.probe = self.root / "probes" / "snapshot.py"
        self.probe.parent.mkdir()
        shutil.copyfile(ROOT / "probes" / "snapshot.py", self.probe)
        dashboard = self.root / "dashboard"
        dashboard.mkdir()
        for name in ("publish.py", "report.py", "validation.py", "progress.py"):
            shutil.copyfile(ROOT / "dashboard" / name, dashboard / name)
        self.local = dashboard / "probe.py"
        self.local.write_text("""
import os
def probe_local(node):
    assert os.environ['PATH'] == '/usr/bin:/bin'
    assert 'SSH_ORIGINAL_COMMAND' not in os.environ
    assert 'EXTRA' not in os.environ
    return dict(online=True, cpu_pct=42, ram_used_gib=1, ram_total_gib=8,
                private='do not emit', gpus=[
                    dict(index=0, uuid='GPU-a', name='Fake', total_mib=1024,
                         used_mib=16, util=10, power_w=20, temp_c=45,
                         compute_pids=[42], private='do not emit')])
""", encoding="utf-8")

    def invoke(self, *args, command="gpu-status"):
        env = {"EXTRA": "ignored"}
        if command is not None:
            env["SSH_ORIGINAL_COMMAND"] = command
        return subprocess.run([sys.executable, "-ISB", str(self.probe), "--id", "worker", *args],
                              env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=5)

    def test_only_exact_literal_is_allowed(self):
        for cmd in (None, "", "sftp", "gpu-status ", "gpu-status\n", "gpu-status --id other",
                    "gpu-status; echo test", "gpu-status --progress-dir /tmp"):
            with self.subTest(command=cmd):
                result = self.invoke(command=cmd)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (64, b"", b""))

    def test_snapshot_filters_fields(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0)
        data = json.loads(result.stdout)
        self.assertEqual((data["id"], data["cpu_pct"]), ("worker", 42))
        self.assertEqual(data["gpus"][0]["compute_pids"], [42])
        self.assertNotIn("progress", data)
        self.assertNotIn(b"do not emit", result.stdout)

    def test_gpu_only_with_fixed_local_progress(self):
        local = self.root / "status.json"
        local.write_text(json.dumps({"stage": "training", "step": 6, "time": 200,
                                     "loss": 0.4, "comment": "private notes"}))
        result = self.invoke("--gpu-only", "--progress-dir", str(self.root))
        self.assertEqual(result.returncode, 0)
        data = json.loads(result.stdout)
        self.assertEqual(data["progress"]["step"], 6)
        self.assertNotIn(b"private notes", result.stdout)
        for field in ("cpu_pct", "ram_total_gib", "ram_used_gib"):
            self.assertIsNone(data[field])
        local.write_text("{")
        self.assertNotIn("progress", json.loads(
            self.invoke("--progress-dir", str(self.root)).stdout))
        self.assertEqual(self.invoke("--progress-dir", "relative").returncode, 64)

    def test_probe_failure_does_not_leak_details(self):
        self.local.write_text("raise RuntimeError('private information')\n")
        result = self.invoke()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, b"", b""))


if __name__ == "__main__":
    unittest.main()
