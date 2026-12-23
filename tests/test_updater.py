"""Exercise the two-service updater in an empty directory without a Docker daemon."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
# A tag tracks the current local image. A running container keeps its own ID
# even after a pull. Failure can occur after Compose has replaced the service.
DOCKER = r"""#!/bin/sh
set -eu
repo=ghcr.io/luchengyu404/gpu-board
bad() { echo "$*" >> unexpected; exit 42; }
case "$1" in
  inspect)
    case "$4" in
      web-board-1) service=board; project=web; tag=stable ;;
      poll-collector-1) service=collector; project=poll; tag=collector-stable ;;
      *) bad "$@" ;;
    esac
    case "$3" in
      *.Mounts*)
        if [ "$service" = board ]; then
          echo 'web_board_data /data true'; echo 'web_board_config_v1 /config false'
        else
          echo "poll_vault /vault $VAULT_RW"
        fi ;;
      *COLLECTOR_JSON*) [ "$service" = collector ] || bad "$@"; echo "COLLECTOR_JSON=$PUBLIC_CONFIG" ;;
      *COLLECTOR_CA_PEM*) [ "$service" = collector ] || bad "$@"; printf 'COLLECTOR_CA_PEM=%s\n' "$PUBLIC_CA" ;;
      *BOARD_ORIGIN*) [ "$service" = board ] || bad "$@"; echo "BOARD_ORIGIN=$ORIGIN" ;;
      *.State.Health.Status*)
        [ "$PIN" != "$service" ] || tag=v1.0.0
        health=healthy
        [ "$UNHEALTHY" != "$service" ] || health=unhealthy
        echo "cid-$(cat "$service") $(cat "$service") $repo:$tag $project $service $health" ;;
      *) bad "$@" ;;
    esac ;;
  image)
    case "$4" in
      *.Id*) cat "tag-${5##*:}" ;;
      *version*)
        case "$5" in
          old-*) echo "$OLD_VERSION" ;;
          new-collector) echo "$COLLECTOR_VERSION" ;;
          new-board) echo v1.1.0 ;;
          *) bad "$@" ;;
        esac ;;
      *title*) if [ "$5" = new-board ]; then echo gpu-board; else echo gpu-board-collector; fi ;;
      *revision*) if [ "$5" = new-collector ]; then echo "$COLLECTOR_SHA"; else echo "$SHA"; fi ;;
      *) bad "$@" ;;
    esac ;;
  pull)
    tag=${3##*:}
    [ "$tag" != "$OFFLINE" ] || exit 1
    case "$tag" in
      stable|v1.1.0) echo new-board ;;
      collector-v1.1.0) echo new-collector ;;
      collector-stable) echo "$CHANNEL" ;;
      *) bad "$@" ;;
    esac > "tag-$tag" ;;
  tag) echo "$2" > "tag-${3##*:}" ;;
  compose)
    case "$3:$(cat)" in
      web:board-template) service=board; tag=stable ;;
      poll:collector-template)
        [ "$COLLECTOR_JSON" = "$PUBLIC_CONFIG" ] && [ "$COLLECTOR_CA_PEM" = "$PUBLIC_CA" ] || bad settings
        service=collector; tag=collector-stable ;;
      *) bad "$@" ;;
    esac
    id=$(cat "tag-$tag")
    echo "$id" > "$service"
    echo "$id" >> applied
    [ "$id" != "$FAIL" ] ;;
  *) bad "$@" ;;
esac
"""


class UpdaterTests(unittest.TestCase):
    def simulate(self, expected=(), rounds=1, board='old-board', collector='old-collector', **flags):
        script = (ROOT/'deploy/watch.sh').read_text()
        origin = 'https://board.example:8787'
        for key, value in dict(BOARD='web', COLLECTOR='poll', IP='board.example',
                               BOARD_YAML='board-template', COLLECTOR_YAML='collector-template').items():
            script = script.replace('__' + key + '__', value)
        # Keep the real loop, including its in-memory failed-image guard.
        script = 'sleep() { rounds=$((rounds-1)); [ "$rounds" -gt 0 ] || exit 0; }\n' + script
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for command in 'cat date sort sed grep tail cut'.split():
                (root/command).symlink_to(shutil.which(command))
            (root/'docker').write_text(DOCKER)
            (root/'docker').chmod(0o700)
            (root/'board').write_text(board)
            (root/'collector').write_text(collector)
            (root/'applied').touch()
            env = dict(PATH=tmp, rounds=str(rounds), VAULT_RW='false', PIN='', OFFLINE='', FAIL='', UNHEALTHY='',
                       SHA='a'*40, COLLECTOR_SHA='a'*40, OLD_VERSION='v1.0.1', COLLECTOR_VERSION='v1.1.0',
                       CHANNEL='new-collector', ORIGIN=origin, PUBLIC_CA='line one\nline two==',
                       PUBLIC_CONFIG='{"text":"$KEEP_ME x=y"}')
            env.update(flags)
            run = subprocess.run(['/bin/sh'], input=script, env=env, cwd=tmp, text=True,
                                 timeout=10, capture_output=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stderr, '')
            self.assertFalse((root/'unexpected').exists(), run.stdout)
            self.assertEqual((root/'applied').read_text().splitlines(), list(expected), run.stdout)
            self.assertNotIn(env['PUBLIC_CONFIG'], run.stdout)
            return run.stdout

    def test_update_and_bootstrap(self):
        self.assertIn('healthy board and collector', self.simulate(['new-board', 'new-collector']))
        self.simulate(['new-board'], collector='new-collector')
        self.simulate(['new-collector'], board='new-board')
        self.assertIn('unchanged', self.simulate(board='new-board', collector='new-collector'))

    def test_never_apply_incomplete_or_unexpected_pair(self):
        for flags in [dict(PIN='board'), dict(PIN='collector'), dict(VAULT_RW='true'),
                      dict(UNHEALTHY='collector'), dict(UNHEALTHY='board'),
                      dict(ORIGIN='https://other.example:8787'), dict(PUBLIC_CA=''),
                      dict(COLLECTOR_SHA='b'*40), dict(COLLECTOR_VERSION='v1.0.2'),
                      dict(OFFLINE='collector-v1.1.0'), dict(CHANNEL='old-collector'),
                      dict(OLD_VERSION='v1.2.0')]:
            with self.subTest(flags=flags):
                self.simulate(**flags)

    def test_only_changed_services_roll_back_and_failure_blocks_retry(self):
        self.simulate(['new-board', 'old-board'], FAIL='new-board')
        log = self.simulate(['new-board', 'new-collector', 'old-board', 'old-collector'],
                            FAIL='new-collector', rounds=2)
        self.assertIn('restored board', log)
        self.assertIn('previous failure', log)
