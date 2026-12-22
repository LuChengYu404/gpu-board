"""All platform commands and SSH are mocked; no telemetry or network access."""
import json
import subprocess
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"dashboard"))
from probe import probe_node, probe_local

NODE = {"id": "test", "host": "gpu_room_1", "os": "linux", "port": 8080}
APPS = """GPU-b, 2345
GPU-a, 1520
GPU-b, 2345
GPU-b, 1520
"""
STATS = """Login banner
67, Ignore, 0, 0, 0, 0, 0
CM_READY
1, GPU-b, Another card, 12345, 5432, 1, 88.92, 40
0, GPU-a, Example GPU, 24576, 16384, 3, 67.42, 39
CM_END_GPU
CM_PIDS
""" + APPS + """CM_END_PIDS
MemTotal: 8388608
MemAvailable: 2097152
CM_CPU 100 0 0 300 10 0 2 0
CM_CPU 104 0 0 305 11 0 2 0
CM_PORT 1
"""


class ProbeTest(unittest.TestCase):
    def setUp(self):
        mock = patch("probe.subprocess.run")
        self.run = mock.start()
        self.addCleanup(mock.stop)
        self.run.return_value = subprocess.CompletedProcess([], 0, STATS, "")

    def test_linux(self):
        data = probe_node(NODE, timeout=2.5)
        first = {"index": 0, "name": "Example GPU", "total_mib": 24576,
                 "used_mib": 16384, "util": 3, "power_w": 67.42, "temp_c": 39}
        self.assertEqual(data, {
            "online": True, "gpu": first,
            "gpus": [
                dict(first, uuid="GPU-a", compute_pids=[1520]),
                {"index": 1, "uuid": "GPU-b", "name": "Another card", "total_mib": 12345,
                 "used_mib": 5432, "util": 1, "power_w": 88.92, "temp_c": 40,
                 "compute_pids": [1520, 2345]},
            ],
            "cpu_pct": 40.0, "ram_used_gib": 6.0, "ram_total_gib": 8.0,
            "port_open": True, "error": None, "compute_pids": [1520, 2345],
        })
        args = self.run.call_args.args[0]
        for arg in ("-T", "-a", "-x", "BatchMode=yes", "ConnectTimeout=3", "StrictHostKeyChecking=yes",
                    "ClearAllForwardings=yes", "UpdateHostKeys=no", "PermitLocalCommand=no"):
            self.assertIn(arg, args)
        self.assertIn("127.0.0.1", args[-1])
        self.assertIn("8080", args[-1])
        self.assertIn("--query-gpu=index,uuid,name", args[-1])
        self.assertIn("--query-compute-apps=gpu_uuid,pid", args[-1])
        self.assertEqual(args[-2], NODE["host"])
        self.assertEqual(self.run.call_args.kwargs["timeout"], 2.5)

    def test_distinguish_busy_and_free(self):
        self.run.return_value.stdout = STATS.replace(APPS, "GPU-a, 2345\n")
        data = probe_node(NODE)
        self.assertEqual([g["compute_pids"] for g in data["gpus"]], [[2345], []])
        self.run.return_value.stdout = STATS.replace(APPS, "")
        data = probe_local(NODE)
        self.assertEqual([g["compute_pids"] for g in data["gpus"]], [[], []])
        self.assertEqual(data["compute_pids"], [])

    def test_unknown_process_status_fails_closed(self):
        for malformed in [
            STATS.replace("CM_END_PIDS", ""), STATS.replace("CM_PIDS", ""),
            STATS.replace(APPS, "GPU-a, 1\nGPU-c, 2\n"),
            STATS.replace(APPS, "GPU-b, 0\n"),
            STATS.replace(APPS, "GPU-b, [N/A]\n"),
            STATS.replace(APPS, "Not Supported\n"),
            STATS.replace(APPS, "1520\n"),
            STATS.replace(APPS, "CM_END_PIDS\n"),
        ]:
            with self.subTest(malformed=malformed):
                self.run.return_value.stdout = malformed
                data = probe_node(NODE)
                self.assertIsNone(data["compute_pids"])
                self.assertEqual([g["compute_pids"] for g in data["gpus"]], [None, None])
                self.assertTrue(data["error"])

    def test_inventory_failure(self):
        for malformed in (STATS.replace("CM_END_GPU", ""), STATS.replace("GPU-b", "GPU-a"),
                          STATS.replace("1, GPU-b", "0, GPU-b"), STATS.replace("GPU-b", "[N/A]")):
            self.run.return_value.stdout = malformed
            data = probe_local(NODE)
            self.assertEqual(data["gpus"], [])
            self.assertIsNone(data["gpu"])
            self.assertIsNone(data["compute_pids"])
            self.assertIn("GPU", data["error"])

    def test_linux_cpu_only(self):
        self.run.return_value.stdout = "CM_READY\nCM_NO_SMI\nMemTotal:" + STATS.split("MemTotal:")[1]
        for method in (probe_node, probe_local):
            data = method(NODE)
            self.assertTrue(data["online"])
            self.assertEqual(data["gpus"], [])
            self.assertIsNone(data["gpu"])
            self.assertIsNone(data["compute_pids"])
            self.assertIsNone(data["error"])
            self.assertEqual(data["cpu_pct"], 40)
            self.assertEqual(data["ram_total_gib"], 8)

    def test_windows(self):
        self.run.return_value.stdout = (
            'CM_READY\r\n0, GPU-1, "GeForce, test", 12288, 256, 0, [N/A], 38\r\n'
            'CM_END_GPU\r\nCM_PIDS\r\nGPU-1, 19\r\nCM_END_PIDS\r\nCM_PORT 0\r\n'
        )
        data = probe_node(dict(NODE, os="windows"))
        self.assertIs(data["online"], True)
        self.assertIs(data["port_open"], False)
        self.assertIsNone(data["ram_total_gib"])
        self.assertIsNone(data["cpu_pct"])
        self.assertEqual(data["gpu"]["name"], "GeForce, test")
        self.assertEqual(data["gpus"][0]["compute_pids"], [19])
        self.assertIsNone(data["gpu"]["power_w"])
        self.assertIn("powershell.exe", self.run.call_args.args[0][-1])

    def test_local_uses_no_ssh(self):
        for platform, executable in (("linux", "sh"), ("win32", "powershell.exe")):
            with patch("probe.sys.platform", platform):
                data = probe_local({"host": "ignored"}, timeout=5)
                self.assertEqual(len(data["gpus"]), 2)
                args = self.run.call_args.args[0]
                self.assertEqual(args[0], executable)
                self.assertNotIn("ignored", str(args))
                self.assertNotIn("ssh", str(args))
                self.assertEqual(self.run.call_args.kwargs["timeout"], 5)

    def test_optional_port(self):
        data = probe_node({"host": "gpu_2"})
        self.assertIsNone(data["port_open"])
        self.assertNotIn("127.0.0.1", self.run.call_args.args[0][-1])

    def test_no_gpu(self):
        self.run.return_value.stdout = "CM_READY\nCM_END_GPU\nCM_PORT 1\n"
        data = probe_node(NODE)
        self.assertIs(data["online"], True)
        self.assertIsNone(data["gpu"])
        self.assertIs(data["port_open"], True)
        self.assertIn("GPU", data["error"])

    def test_bad_config(self):
        for data in (None, {}, {"host": ""}, {"host": "-V"}, {"host": "a; echo hi"},
                     dict(NODE, port="80; exit"), dict(NODE, port=True), dict(NODE, port=70000),
                     dict(NODE, os="other")):
            report = probe_node(data)
            self.assertIsNone(report["online"])
            self.assertTrue(report["error"])
        for data in ({"port": "1;exit"}, {"os": "cmd"}):
            self.assertIsNone(probe_local(data)["online"])
        self.run.assert_not_called()

    def test_ssh_failure(self):
        self.run.return_value = subprocess.CompletedProcess([], 255, "", "Permission denied: secret")
        data = probe_node(NODE)
        self.assertIs(data["online"], False)
        self.assertNotIn("secret", json.dumps(data))
        self.run.side_effect = subprocess.TimeoutExpired("ssh", 8)
        self.assertIn("超时", probe_node(NODE)["error"])
        self.assertIn("本地", probe_local({})["error"])
        self.run.side_effect = FileNotFoundError()
        self.assertIsNone(probe_node(NODE)["online"])
        self.assertIsNone(probe_local({})["online"])

    def test_invalid_data(self):
        self.run.return_value.stdout = "CM_READY\n0, GPU-1, card, n/a, 0, 0, NaN, n/a\nCM_END_GPU\n"
        data = probe_node(NODE)
        self.assertIsNone(data["gpu"]["total_mib"])
        self.assertIsNone(data["gpu"]["power_w"])
        self.assertIsNone(data["port_open"])
        self.assertTrue(data["error"])
        json.dumps(data, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
