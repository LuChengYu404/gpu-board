"""Offline contract checks for the independent SSH poller."""
import base64
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from collector import collector as app


class PullTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for key in ('TMP', 'VAULT', 'CONFIG'):
            self.mock(key, self.root)
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        key = b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + bytes(range(32))
        self.node = dict(id='gpu', user='monitor', port=2222, host='worker.example',
                         host_key='ssh-ed25519 ' + base64.b64encode(key).decode())
        self.config = dict(url='https://board.example:8787', interval=5, nodes=[self.node])
        self.raw = b'{"id":"gpu","sampled_at":1000,"online":true,"progress":{"step":42}}'
        self.dest = app.validate(self.config)[0]
        self.key = self.root/'gpu'
        self.key.touch(mode=0o600)
        self.token = 'T' * 43
        (self.root/'gpu.token').write_text(self.token + '\n')

    def mock(self, name, *args, **kwargs):
        p = patch.object(app, name, *args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def test_config_validation(self):
        for url in ['http://board.example', 'https://user@board.example',
                    'https://board.example/a', 'https://board.example?key',
                    'https://board.example:0', 'https://board.example\n']:
            with self.subTest(url=url), self.assertRaises(ValueError):
                app.validate(dict(self.config, url=url))
        for interval in [False, -1, 0, 1.5, 3601]:
            with self.subTest(interval=interval), self.assertRaises(ValueError):
                app.validate(dict(self.config, interval=interval))
        for nodes in [[], [self.node, self.node]]:
            with self.assertRaises(ValueError):
                app.validate(dict(self.config, nodes=nodes))
        for change in [dict(id='../escape'), dict(user='user@host'), dict(host='-oBadOption'),
                       dict(host='host\nother'), dict(port=True), dict(port=65536),
                       dict(host_key=self.node['host_key'] + '\n* fake'), dict(command='other')]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                app.validate(dict(self.config, nodes=[dict(self.node, **change)]))

    def test_config_files_and_environment_are_exclusive(self):
        config = json.dumps(self.config)
        cert = '-----BEGIN CERTIFICATE-----\nexample\n-----END CERTIFICATE-----\n'
        (self.root / 'collector.json').write_text(config)
        (self.root / 'board.crt').write_text(cert)
        with patch.object(ssl, 'SSLContext') as context:
            self.assertEqual(app.settings()[0], self.dest)
            os.environ['COLLECTOR_JSON'] = config
            with self.assertRaises(ValueError):
                app.settings()
            os.environ['COLLECTOR_CA_PEM'] = cert
            self.assertEqual(app.settings()[0], self.dest)
            context.assert_called_with(ssl.PROTOCOL_TLS_CLIENT)
            context.return_value.load_verify_locations.assert_called_with(cadata=cert)
            del os.environ['COLLECTOR_JSON']
            with self.assertRaises(ValueError):
                app.settings()
        os.environ['COLLECTOR_JSON'] = config
        with self.assertRaises(ssl.SSLError):
            app.settings()

    def test_fixed_request_and_host_pin(self):
        argv = app.command(self.node)
        self.assertEqual(argv[-4:], ['-l', 'monitor', 'worker.example', 'gpu-status'])
        for flag in ['-oStrictHostKeyChecking=yes', '-oClearAllForwardings=yes',
                     '-oIdentityAgent=none', '-oIdentitiesOnly=yes']:
            self.assertIn(flag, argv)
        self.assertNotIn(self.token, ' '.join(argv))
        path = self.root/'known-gpu'
        self.assertEqual(path.read_text(), '[worker.example]:2222 ' + self.node['host_key'] + '\n')
        app.command(dict(self.node, port=22))
        self.assertEqual(path.read_text(), 'worker.example ' + self.node['host_key'] + '\n')
        self.key.chmod(0o644)
        with self.assertRaises(ValueError):
            app.command(self.node)

    def test_samples_and_token(self):
        with patch.object(app.time, 'time', return_value=1000):
            self.assertEqual(app.snapshot('gpu', self.raw)['progress']['step'], 42)
            for raw in [self.raw.replace(b'gpu', b'other'), self.raw.replace(b'1000', b'1010'),
                        self.raw.replace(b'1000', b'900'), self.raw + b' ' * 65536,
                        self.raw.replace(b'"id":', b'"id":"gpu","id":')]:
                with self.assertRaises(ValueError):
                    app.snapshot('gpu', raw)
        (self.root/'gpu.token').write_text(self.token + '\nCustom: denied')
        with self.assertRaises(ValueError):
            app.token('gpu')

    def test_authenticated_https_post(self):
        context = object()
        with patch.object(app.http.client, 'HTTPSConnection') as connection:
            client = connection.return_value
            response = client.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"accepted":true}'
            self.assertEqual(app.publish(self.dest, context, 'gpu', self.raw), 200)
            connection.assert_called_once_with('board.example', 8787, timeout=2, context=context)
            client.request.assert_called_once_with('POST', '/api/report/gpu', self.raw,
                {'Content-Type':'application/json', 'Authorization':'Bearer ' + self.token})
            response.status = 403
            self.assertEqual(app.publish(self.dest, context, 'gpu', self.raw), 403)
            response.status = 200
            response.read.return_value = b'{"accepted":false}'
            with self.assertRaises(ValueError):
                app.publish(self.dest, context, 'gpu', self.raw)
            self.assertEqual(client.close.call_count, 3)

    def test_new_collector_retries_legacy_schema_on_board_rollback(self):
        import json
        data = dict(json.loads(self.raw), remote_gpus=[{}])
        self.mock('read_snapshot', return_value=json.dumps(data).encode())
        post = self.mock('publish', side_effect=[409, 200])
        with patch.object(app.time, 'time', return_value=1000), \
             patch.object(app.time, 'sleep', side_effect=KeyboardInterrupt()), \
             redirect_stdout(StringIO()), self.assertRaises(KeyboardInterrupt):
            app.poll('gpu', [], self.dest, None, 5, {})
        self.assertEqual(post.call_count, 2)
        self.assertEqual(json.loads(post.call_args_list[0].args[3]), data)
        self.assertEqual(json.loads(post.call_args_list[1].args[3]), json.loads(self.raw))

    def test_offline_then_recovery_on_fixed_schedule(self):
        self.mock('read_snapshot', side_effect=[subprocess.TimeoutExpired(self.token, 4), self.raw])
        post = self.mock('publish', return_value=200)
        beats, out = {}, StringIO()
        with patch.object(app.time, 'monotonic', side_effect=[0, 4, 5.5]), \
             patch.object(app.time, 'time', return_value=1000), \
             patch.object(app.time, 'sleep', side_effect=[None, KeyboardInterrupt()]) as sleep, \
             redirect_stdout(out), self.assertRaises(KeyboardInterrupt):
            app.poll('gpu', [], self.dest, None, 5, beats)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 4.5])
        post.assert_called_once()
        self.assertEqual(beats['gpu'], 5.5)
        self.assertTrue((self.root/'ok-gpu').exists())
        self.assertIn('accepted 1', out.getvalue())
        self.assertNotIn(self.token, out.getvalue())
