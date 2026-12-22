"""Skill client tests with mocked HTTP and synthetic, temporary credentials only."""
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "gpu-lab" / "scripts"))
import board_client as client


class ClientTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.key = self.root / "agent.key"
        self.token = secrets.token_urlsafe(32)
        self.ticket = secrets.token_urlsafe(32)
        self.key.write_text(self.token, encoding="ascii")
        self.key.chmod(0o600)
        self.receipt = self.root / "holds" / "node.trial.json"
        self.now = int(time.time())
        self.gpu = dict(index=0, uuid="GPU-test", util=1, free_mib=8192, compute_pids=[],
                        observed_idle_seconds=90, no_compute_process=True)
        self.row = dict(id="node", eligible=True, online=True, revision=0, policy="open",
                        sampled_at=self.now, valid_until=self.now + 120, claim=None,
                        monitor_only=False, gpus=[self.gpu], candidate_indices=[0])
        self.data = dict(mode="live", now=self.now, devices=[self.row])
        env = patch.dict(os.environ, GPU_BOARD_URL="https://board.example",
                         GPU_BOARD_TOKEN_FILE=str(self.key), clear=True)
        env.start()
        self.addCleanup(env.stop)
        for field in ("http.client.HTTPConnection", "http.client.HTTPSConnection", "ssl.create_default_context"):
            mocked = patch("board_client." + field)
            setattr(self, field.split(".")[-1], mocked.start())
            self.addCleanup(mocked.stop)
        self.conn = self.HTTPSConnection.return_value
        self.response = self.conn.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.read.side_effect = self.reply

    def reply(self, limit):
        method, path = self.conn.request.call_args.args
        opts = self.conn.request.call_args.kwargs
        self.assertEqual(opts["headers"]["Authorization"], "Bearer " + self.token)
        if path == "/status.json":
            self.assertEqual(method, "GET")
            return json.dumps(self.data).encode()
        self.assertEqual(method, "POST")
        body = json.loads(opts["body"])
        self.assertEqual(body["id"], self.row["id"])
        if path == "/api/hold":
            self.assertEqual(set(body), {"id", "revision", "owner", "minutes", "short"})
            self.assertEqual(body["revision"], self.row["revision"])
            claim = dict(owner=body["owner"], expires=self.now + body["minutes"] * 60)
            self.row.update(eligible=False, candidate_indices=[], claim=claim, revision=body["revision"] + 1)
            return json.dumps(dict(id=body["id"], claim=claim, ticket=self.ticket)).encode()
        self.assertEqual(path, "/api/release")
        self.assertEqual(body["ticket"], self.ticket)
        return b'{"released":true}'

    def invoke(self, action, **kwargs):
        opts = dict(action=action, id="node", owner="trial", minutes=5, short=False, revision=0, gpu=None)
        result = client.run(Namespace(**{**opts, **kwargs}))
        for secret in (self.token, self.ticket, "ticket"):
            self.assertNotIn(secret, json.dumps(result))
        return result

    def test_progress_is_read_only(self):
        progress = dict(stage="training", step=40, loss=0.1, last_dev_step=25, last_dev_ema=0.3,
                        best_ema=0.2, lr=0.01, seconds_per_step=1.5, updated_at=self.now)
        self.row.update(monitor_only=True, progress=progress, experiment={"name": "trial", "period": 25})
        self.assertEqual(self.invoke("status")["devices"][0], self.row)
        with self.assertRaisesRegex(client.BoardError, "只读"):
            self.invoke("hold")
        self.assertTrue(all(c.args[0] == "GET" for c in self.conn.request.call_args_list))
        self.assertFalse(self.receipt.exists())

    def test_hold_check_release(self):
        self.invoke("hold")
        if os.name == "posix":
            self.assertEqual(self.receipt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.invoke("check")["target_gpu"], "GPU-test")
        for change in ({"monitor_only": True}, {"policy": "paused"}, {"revision": 4},
                       {"claim": None}, {"online": False}, {"valid_until": self.now}):
            with patch.dict(self.row, change), self.assertRaises(client.BoardError):
                self.invoke("check")
        self.data["now"] += 1
        self.assertTrue(self.invoke("release")["released"])
        self.assertFalse(self.receipt.exists())

    def test_selected_gpu_remains_required(self):
        other = dict(self.gpu, index=1, uuid="GPU-second")
        self.row.update(gpus=[self.gpu, other], candidate_indices=[0, 1])
        with self.assertRaises(client.BoardError):
            self.invoke("hold")
        self.invoke("hold", gpu="GPU-second")
        self.assertEqual(self.invoke("check")["target_gpu"], "GPU-second")
        for change in ({"uuid": "GPU-changed"}, {"compute_pids": [1]}, {"compute_pids": None},
                       {"no_compute_process": False}, {"util": 41}, {"observed_idle_seconds": 0}):
            with patch.dict(other, change), self.assertRaises(client.BoardError):
                self.invoke("check")

    def test_stale_or_ineligible(self):
        for change in ({"policy": "reserved"}, {"online": False}, {"revision": 1},
                       {"eligible": False}, {"sampled_at": self.now - 120}, {"candidate_indices": []}):
            with patch.dict(self.row, change), self.assertRaises(client.BoardError):
                self.invoke("hold")
        for change in ({"mode": "demo"}, {"now": self.now - 500}):
            with patch.dict(self.data, change), self.assertRaises(client.BoardError):
                self.invoke("status")
        self.assertFalse(self.receipt.exists())
        self.assertTrue(all(c.args[0] == "GET" for c in self.conn.request.call_args_list))

    def test_short_and_expiry(self):
        self.row["policy"] = "short"
        with self.assertRaises(client.BoardError):
            self.invoke("hold")
        with patch("board_client.time.time", return_value=self.now):
            self.invoke("hold", short=True, minutes=1)
            self.invoke("check")
        self.data["now"] += 45
        with patch("board_client.time.time", return_value=self.data["now"]), self.assertRaises(client.BoardError):
            self.invoke("check")

    def test_local_credentials_and_custom_folder(self):
        with patch.dict(os.environ, GPU_BOARD_STATE_DIR=str(self.root / "private")):
            self.invoke("hold")
            self.assertFalse(self.receipt.exists())
            self.assertEqual(self.invoke("check")["target_gpu"], self.gpu["uuid"])
            self.invoke("release")
            self.assertEqual(list((self.root / "private").iterdir()), [])
        self.conn.request.reset_mock()
        if os.name == "posix":
            self.key.chmod(0o644)
            with self.assertRaises(client.BoardError):
                self.invoke("status")
        self.key.unlink()
        with self.assertRaises(FileNotFoundError):
            self.invoke("status")
        self.conn.request.assert_not_called()

    def test_receipt_cannot_be_reused_or_overwritten(self):
        old = deepcopy(self.row)
        self.invoke("hold")
        before = self.receipt.read_bytes()
        with patch.dict(self.row, old), self.assertRaises(client.BoardError):
            self.invoke("hold")
        self.assertEqual(self.receipt.read_bytes(), before)
        with patch.dict(os.environ, GPU_BOARD_URL="https://other.example"), self.assertRaises(ValueError):
            self.invoke("release")
        for value in ("../ticket", "-bad", "x" * 65):
            with self.assertRaises(ValueError):
                self.invoke("release", owner=value)
        self.assertEqual(sum(c.args[0] == "POST" for c in self.conn.request.call_args_list), 1)

    def test_custom_trust_and_local_only_http(self):
        ca = str(self.root / "board.crt")
        os.environ["GPU_BOARD_CA_FILE"] = ca
        self.invoke("status")
        self.create_default_context.assert_called_once_with(cafile=ca)
        self.HTTPSConnection.assert_called_once_with("board.example", None, timeout=8,
                                                    context=self.create_default_context.return_value)
        with self.assertRaises(ValueError):
            client.connect("http://localhost")
        del os.environ["GPU_BOARD_CA_FILE"]
        client.connect("http://localhost")
        self.HTTPConnection.assert_called_once()
        for url in ("http://board.example", "https://a@b", "https://a/p", "http://localhost@a",
                    "https://board.example?x", "https://board.example\n", "https://a:65536"):
            with self.assertRaises(ValueError):
                client.connect(url)

    def test_no_secrets_in_cli_or_failed_hold(self):
        self.response.status = 403
        output = StringIO()
        with redirect_stderr(output), redirect_stdout(output):
            self.assertEqual(client.main(["status"]), 1)
        self.response.status = 200
        with redirect_stderr(output), redirect_stdout(output):
            self.assertEqual(client.main(["hold", "node", "--owner", "trial", "--revision", "0"]), 0)
        for secret in (self.token, self.ticket, "ticket"):
            self.assertNotIn(secret, output.getvalue())
        self.response.status = 409
        with self.assertRaises(client.BoardError):
            self.invoke("release")
        self.assertTrue(self.receipt.is_file())

    def test_failed_hold_cleans_temp_record(self):
        self.response.read.side_effect = [json.dumps(self.data).encode(), b"{}"]
        with self.assertRaises(KeyError):
            self.invoke("hold")
        self.assertFalse(self.receipt.exists())


if __name__ == "__main__":
    unittest.main()
