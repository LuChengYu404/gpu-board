"""Exercise only ephemeral loopback servers with synthetic reports and keys."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "dashboard"))
from server import FRESH, Hub, make_server, load_devices
import hashlib
import secrets


def sample(node="worker", stamp=None):
    gpu = dict(index=0, uuid="GPU-test", name="Test GPU", total_mib=24576,
               used_mib=75, util=0, power_w=12.0, temp_c=35, compute_pids=[])
    return dict(id=node, sampled_at=int(time.time()) if stamp is None else stamp,
                online=True, gpus=[gpu], cpu_pct=1, ram_used_gib=4, ram_total_gib=32,
                error=None)


class BoardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.storage = Path(temp.name)
        self.config = self.storage / "devices.json"
        self.config.write_text(json.dumps([{"id": "worker", "policy": "open"},
                                           {"id": "service", "policy": "reserved", "port": 8080,
                                            "monitor_only": True, "experiment": {"name": "demo", "period": 1000}},
                                           {"id": "shortjob", "policy": "short"}]))
        self.admin = "Basic " + secrets.token_urlsafe(32)
        self.agent = "Bearer " + secrets.token_urlsafe(32)
        self.publishers = {k: "Bearer " + secrets.token_urlsafe(32) for k in load_devices(self.config)}
        headers = {"admin": self.admin, "agent": self.agent, **{"node-"+k:v for k,v in self.publishers.items()}}
        digests = {k:hashlib.sha256(v.encode()).hexdigest() for k,v in headers.items()}
        (self.storage/"auth.json").write_text(json.dumps(digests))
        self.start()
        self.addCleanup(self.stop)

    def start(self):
        self.hub = Hub(self.config, self.storage)
        self.http = make_server(self.hub, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.http.serve_forever, args=(0.01,), daemon=True)
        self.thread.start()

    def stop(self):
        self.http.shutdown()
        self.thread.join(timeout=3)
        self.http.server_close()

    def request(self, path, auth=None, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=4)
        h = {"Content-Type": "application/json", **(headers or {})}
        if auth:
            h["Authorization"] = auth
        try:
            conn.request("GET" if body is None else "POST", path,
                         None if body is None else json.dumps(body), h)
            with conn.getresponse() as response:
                text = response.read().decode()
                return response.status, text if path == "/" else json.loads(text)
        finally:
            conn.close()

    def report(self, node="worker", **overrides):
        return self.request("/api/report/" + node, self.publishers[node],
                            {**sample(node), **overrides})[0]

    def test_remote_gpu_is_visible_but_never_selectable(self):
        slot = json.loads((BASE / 'examples/remote-gpu.example.json').read_text())
        with patch.object(time, 'time', return_value=slot['sampled_at']):
            self.ready()
            self.assertEqual(self.report(remote_gpus=[slot]), 200)
            code, response = self.request('/status.json', self.agent)
            self.assertEqual(code, 200)
            self.assertEqual(len(response["devices"]), 3)
            self.assertEqual(len(response["remote_gpus"]), 1)
            remote = response["remote_gpus"][0]
            self.assertEqual(remote['source'], 'worker')
            self.assertTrue(remote['monitor_only'])
            self.assertFalse(remote['eligible'])
            self.assertNotIn('id', remote)
            self.assertEqual(remote['gpu']['util'], 84)
            self.assertTrue(self.row()['eligible'])
            self.assertNotEqual(self.hold('colab')[0], 200)
            self.assertIn('远程 GPU', self.request('/', self.admin)[1])
            self.assertEqual(self.report(remote_gpus=[dict(slot, token='never relay')]), 200)
            status = self.request('/status.json', self.agent)[1]
            self.assertEqual(status['remote_gpus'], [])
            self.assertNotIn('never relay', str(status))
            self.assertTrue(self.row()['eligible'])

    def ready(self,node="worker"):
        now=int(time.time())
        for delay in (65,35,0):
            self.assertEqual(self.report(node, sampled_at=now-delay),200)

    def hold(self, node="worker", **overrides):
        return self.request("/api/hold", self.agent,
                            {"id": node, "revision": 0, "owner": "tester", **overrides})

    def row(self, node="worker"):
        code, data = self.request("/status.json", self.agent)
        self.assertEqual(code, 200)
        return next(d for d in data["devices"] if d["id"] == node)

    def test_history_is_private_deduplicated_and_persistent(self):
        route = '/history.json?seconds=300'
        for auth in (None, self.agent, self.publishers['worker']):
            self.assertEqual(self.request(route, auth)[0], 401)
        self.assertEqual(self.request('/history.json?seconds=0', self.admin)[0], 404)
        self.assertEqual(self.request(route, self.admin)[1]['series'], [])
        self.ready()
        self.assertEqual(self.report(sampled_at=self.row()['sampled_at']), 200)
        self.stop()
        self.start()
        self.assertFalse(self.row()['online'])
        code, result = self.request(route, self.admin)
        self.assertEqual(code, 200)
        self.assertEqual(len(result['series'][0]['points']), 3)
        self.assertNotIn('compute_pids', str(result))
        self.assertNotIn('series', self.request('/status.json', self.agent)[1])

    def test_history_aggregates_without_bridging_gaps(self):
        start = 1800000000
        with patch.object(time, 'time', return_value=start+90):
            for offset, util in [(0,0), (5,100), (35,20), (40,None)]:
                gpu = sample()['gpus'][0]
                gpu['util'] = util
                self.assertEqual(self.report(sampled_at=start+offset, gpus=[gpu]), 200)
            self.assertEqual(self.report('service'), 200)
            for seconds in (300,1800,7200,86400):
                result = self.request('/history.json?seconds='+str(seconds),self.admin)[1]
                self.assertEqual(len(result['series']),2)
                points = next(s for s in result['series'] if s['id']=='worker')['points']
                if seconds == 86400:
                    self.assertEqual(len(points),2)
                    self.assertEqual(points[0][:3],[start,start+5,50])
                    self.assertEqual(points[0][-1],100)
                    self.assertEqual(points[1][2],20)
                if seconds <= 1800:
                    self.assertEqual(len(points),4)
                    self.assertIsNone(points[-1][2])
        with patch.object(time, 'time', return_value=start+86500):
            self.assertEqual(self.report(), 200)
            self.assertEqual(len(self.request('/history.json?seconds=86400',self.admin)[1]['series']),1)
        with patch.object(time, 'time', return_value=start+90):
            self.assertEqual(self.request('/history.json?seconds=300',self.admin)[1]['series'], [])

    def test_roles(self):
        pub = self.publishers["worker"]
        for auth in (None, pub, self.agent):
            self.assertEqual(self.request("/", auth)[0], 401)
        self.assertEqual(self.request("/status.json", pub)[0], 401)
        self.assertEqual(self.request("/status.json", self.admin)[0], 200)
        for auth in (self.agent, self.admin, self.publishers["service"]):
            self.assertEqual(self.request("/api/report/worker", auth, sample())[0], 403)
        self.ready()
        self.assertTrue(self.row()["eligible"])
        for auth in (pub, self.admin, None):
            for path in ("/api/hold", "/api/release"):
                self.assertEqual(self.request(path, auth, {})[0], 403)

    def test_two_agents_one_hold(self):
        self.ready()
        barrier = threading.Barrier(2, timeout=4)

        def compete(name):
            barrier.wait()
            return self.hold(owner=name)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = sorted(pool.map(compete, ("one", "two")))
        self.assertEqual([code for code, _ in results], [200, 409])
        winner = results[0][1]
        row = self.row()
        self.assertEqual(row["claim"], winner["claim"])
        self.assertFalse(row["eligible"])
        self.assertNotIn(winner["ticket"], json.dumps(row))
        for ticket, expected in (("z"*43, 409), (winner["ticket"], 200), (winner["ticket"], 409)):
            code, _ = self.request("/api/release", self.agent, {"id": "worker", "ticket": ticket})
            self.assertEqual(code, expected)
        self.assertTrue(self.row()["eligible"])

    def test_stale_and_reordered_samples(self):
        now = int(time.time())
        self.assertEqual(self.report(sampled_at=now-FRESH), 409)
        self.assertEqual(self.report(sampled_at=now), 200)
        self.assertEqual(self.report(sampled_at=now-1), 409)
        with patch("server.time.time", return_value=now+FRESH):
            row = self.row()
            self.assertFalse(row["online"])
            self.assertFalse(row["eligible"])
            self.assertEqual(row["candidate_indices"], [])
            self.assertEqual(self.hold()[0], 409)

    def test_manual_policy_survives_restart_but_live_samples_do_not(self):
        self.assertEqual(self.report(), 200)
        code, page = self.request("/", self.admin)
        self.assertEqual(code, 200)
        csrf = re.search(r'"csrf":\s*"([A-Za-z0-9_-]+)"', page).group(1)
        headers = {"Origin": f"http://127.0.0.1:{self.http.server_port}", "X-Board-Key": csrf}
        mark = {"id": "worker", "policy": "paused", "note": "手动暂停", "revision": 0}
        self.assertEqual(self.request("/mark", self.agent, mark, headers)[0], 403)
        self.assertEqual(self.request("/mark", self.admin, mark, {"Origin": headers["Origin"]})[0], 403)
        self.assertEqual(self.request("/mark", self.admin, mark, headers)[0], 200)
        self.assertEqual(self.request("/mark", self.admin, mark, headers)[0], 409)
        self.stop()
        self.start()
        self.assertFalse(self.row()["online"])
        self.assertEqual(self.report(), 200)
        row = self.row()
        self.assertEqual((row["policy"], row["note"], row["revision"]), ("paused", "手动暂停", 1))
        self.assertEqual(self.hold(revision=1)[0], 409)

    def test_reserved_and_short(self):
        self.assertEqual(self.report("service", port_open=True), 200)
        self.assertTrue(self.row("service")["port_open"])
        self.assertEqual(self.hold("service", short=True)[0], 409)
        self.ready("shortjob")
        self.assertEqual(self.hold("shortjob")[0], 409)
        self.assertEqual(self.hold("shortjob", short="true")[0], 409)
        self.assertEqual(self.hold("shortjob", short=True)[0], 200)


    def test_idle_window_resets_on_busy_or_missing_sample(self):
        now = int(time.time())
        self.assertEqual(self.report(sampled_at=now-70), 200)
        self.assertEqual(self.report(sampled_at=now-10), 200)
        self.assertFalse(self.row()["eligible"])
        gpu = sample()["gpus"][0]
        gpu["compute_pids"]=[123]
        self.assertEqual(self.report(gpus=[gpu]), 200)
        self.assertFalse(self.row()["eligible"])
        self.assertEqual(self.report(), 200)
        self.assertFalse(self.row()["eligible"])

    def test_monitor_lock_and_progress(self):
        self.ready("service")
        data = dict(stage="training",step=73,loss=0.23,updated_at=int(time.time()),
                    last_dev_step=0,last_dev_ema=None,best_ema=None,lr=None,seconds_per_step=1.2)
        self.assertEqual(self.report("service",progress=data),200)
        self.assertEqual(self.row("service")["progress"],data)
        self.assertEqual(self.row("service")["candidate_indices"],[])
        self.assertEqual(self.report("worker",progress=data),409)
        self.assertEqual(self.report("service",progress={**data, "path":"ignored"}),409)
        with self.assertRaises(ValueError):
            self.hub.change("mark",dict(id="service",policy="open",note="",revision=0))
        self.assertEqual(self.hold("service")[0],409)
        self.assertEqual(self.row("service")["policy"],"reserved")
        with patch("server.time.time",return_value=int(time.time())+FRESH+1):
            self.assertIsNone(self.row("service")["progress"])

    def test_bad_config_and_escaped_display_values(self):
        from board import html
        self.assertNotIn("</script><x>",html({"name":"</script><x>"}))
        for item in ({"id":"worker","policy":"open","monitor_only":True},
                     {"id":"work","policy":"reserved","experiment":{"name":"bad","period":0}}):
            self.config.write_text(json.dumps([item]))
            with self.assertRaises(ValueError):
                load_devices(self.config)


if __name__ == "__main__":
    unittest.main()
