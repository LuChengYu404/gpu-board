"""Offline fixtures. No GPU, real credentials, network requests or SSH processes."""
from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import progress
import publish
import relay


class CollectorTests(unittest.TestCase):
    def mock(self, name, **kwargs):
        p = patch(name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        env = patch.dict(os.environ, {"GPU_BOARD_CA_FILE": ""})
        env.start()
        self.addCleanup(env.stop)
        self.token = self.folder / "node.key"
        self.token.write_text("x" * 43 + "\n")
        self.args = ["--id", "worker-a", "--url", "https://board.example",
                     "--token-file", str(self.token)]
        self.raw = json.dumps(dict(id="worker-a", sampled_at=1000, online=True, gpus=[],
                                   error=None, cpu_pct=25, ram_used_gib=3, ram_total_gib=16)).encode()
        self.sample = self.mock("publish._sample", return_value=self.raw)
        self.tcp = self.mock("socket.create_connection")
        self.process = self.mock("subprocess.Popen")
        self.https = patch("publish.http.client.HTTPSConnection")
        self.addCleanup(self.https.stop)
        self.direct = self.https.start()
        self.direct.return_value.getresponse.return_value.__enter__.return_value.status = 200

    def write(self, name, data):
        path = self.folder / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_default_request(self):
        self.assertEqual(publish.main(self.args), 0)
        self.direct.assert_called_once_with("board.example", None, timeout=8)
        req = self.direct.return_value.request.call_args
        self.assertEqual(req.args, ("POST", "/api/report/worker-a"))
        self.assertEqual(req.kwargs["body"], self.raw)
        self.assertEqual(req.kwargs["headers"]["Authorization"], "Bearer " + "x" * 43)
        self.tcp.assert_not_called()
        self.process.assert_not_called()

    def test_progress_and_port_are_independent_of_host_metrics(self):
        self.write("status.json", dict(stage="training", step=3, updated_at=950, comment="private"))
        (self.folder / "train.jsonl").write_text(
            '{"t":3,"time":950,"seconds":2}\n{"t":4,"time":951,"loss":1.5,"seconds":4}\n{"t":')
        self.assertEqual(publish.main(self.args + [
            "--progress-dir", str(self.folder), "--gpu-only", "--port", "9000"]), 0)
        data = json.loads(self.direct.return_value.request.call_args.kwargs["body"])
        self.assertTrue(data["port_open"])
        self.tcp.assert_called_once_with(("127.0.0.1", 9000), timeout=1)
        self.assertTrue(all(data[k] is None for k in ("cpu_pct", "ram_used_gib", "ram_total_gib")))
        self.assertNotIn("private", str(data))
        self.assertEqual(data["progress"]["step"], 4)
        self.assertEqual(data["progress"]["loss"], 1.5)
        self.assertEqual(data["progress"]["seconds_per_step"], 3)

    def test_completion_uses_history_without_reviving_training(self):
        self.write("status.json", dict(stage="complete", time="2025-01-01 01:02:03"))
        self.write("complete.json", {"step": 7})
        self.write("history.json", [dict(step=3, ema=.1), dict(step=5, ema=.25), dict(step=8, ema=.01)])
        self.write("train.jsonl", dict(t=8, time="2025-01-01 01:02:04", loss=1))
        p = progress.read_progress(self.folder)
        self.assertEqual((p["stage"], p["step"], p["last_dev_step"]), ("complete", 7, 5))
        self.assertEqual((p["last_dev_ema"], p["best_ema"]), (.25, .1))

    def test_invalid_progress_does_not_block_sampling(self):
        for content in ("", "{", "x" * 40000, '{"step":1,"time":3000}'):
            (self.folder / "status.json").write_text(content)
            data = json.loads(publish._payload("worker-a", None, progress_dir=self.folder))
            self.assertNotIn("progress", data)
            self.assertEqual(data["cpu_pct"], 25)
        self.write("status.json", dict(step=1, time=900, stage="sensitive", loss=-1, lr=float("inf")))
        p = progress.read_progress(self.folder)
        self.assertEqual((p["stage"], p["loss"], p["lr"]), ("unknown", None, None))

    def test_interval_skips_missed_ticks(self):
        timer = self.mock("publish.time")
        timer.monotonic.side_effect = [20, 20.3, 36]
        timer.sleep.side_effect = [None, KeyboardInterrupt]
        with self.assertRaises(KeyboardInterrupt):
            publish.main(self.args + ["--interval", "5"])
        self.assertEqual(self.sample.call_count, 2)
        self.assertAlmostEqual(timer.sleep.call_args_list[0].args[0], 4.7)
        self.assertEqual(timer.sleep.call_args_list[1].args[0], 4)

    def config(self, **extra):
        for name in ("identity", "hosts"):
            (self.folder / name).write_text("fixture")
        fields = dict(board_host="board.example", board_port=443, ssh_host="relay.example",
                      ssh_port=22, ssh_user="reporter", known_hosts="hosts", identity_file="identity")
        return self.write("relay.json", {**fields, **extra})

    def test_fixed_ssh_command_and_tls(self):
        self.https.stop()  # Exercise real HTTPSConnection initialization, never connect.
        config = relay.load_relay(self.config())
        self.assertEqual(config.command[-2:], ("reporter@relay.example", "nas-board"))
        for option in ("StrictHostKeyChecking=yes", "IdentityAgent=none", "ForwardAgent=no",
                       "BatchMode=yes", "ClearAllForwardings=yes", "ControlPath=none",
                       "UpdateHostKeys=no", "IdentitiesOnly=yes", "PasswordAuthentication=no"):
            self.assertIn(option, config.command)
        with self.assertRaises(ValueError):
            relay.BoardConnection("different.example", 443, relay=config,
                                  context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
        self.process.assert_not_called()

    def test_relay_rejects_unapproved_paths_and_options(self):
        for fields in ({"command": "custom"}, {"ssh_host": "-V"}, {"ssh_port": True},
                       {"ssh_user": "a@b"}, {"identity_file": "https://example.invalid/key"}):
            with self.assertRaises(ValueError):
                relay.load_relay(self.config(**fields))
        args = self.args + ["--relay-config", str(self.config())]
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            publish.main(args)
        os.environ["GPU_BOARD_CA_FILE"] = str(self.folder / "unused-ca.pem")
        for url in ("http://localhost", "https://board.example:9999"):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                publish.main(args + ["--url", url])
        self.sample.assert_not_called()
        self.process.assert_not_called()

    def test_relay_uses_private_ca(self):
        ca = str(self.folder / "fixture.pem")
        os.environ["GPU_BOARD_CA_FILE"] = ca
        context = self.mock("publish.ssl.create_default_context")
        conn = self.mock("relay.BoardConnection")
        conn.return_value.getresponse.return_value.__enter__.return_value.status = 200
        self.assertEqual(publish.main(self.args + ["--relay-config", str(self.config())]), 0)
        context.assert_called_once_with(cafile=ca)
        self.assertIs(conn.call_args.kwargs["context"], context.return_value)
        self.assertEqual(conn.call_args.kwargs["relay"].host, "board.example")
        self.direct.assert_not_called()

    def test_reject_remote_http_and_secret_echo(self):
        for url in ("http://board.example", "https://user:secret@board.example", "https://board.example/api"):
            with self.assertRaises(ValueError):
                publish._destination(url)
        self.token.write_text("invalid-token")
        with redirect_stderr(StringIO()) as err:
            self.assertEqual(publish.main(self.args), 1)
        self.assertNotIn("invalid-token", err.getvalue())
        self.direct.assert_not_called()
        self.process.assert_not_called()


if __name__ == "__main__":
    unittest.main()
