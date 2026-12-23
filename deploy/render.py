"""Render a local, reviewable updater for a specific two-project NAS deployment."""
import argparse
import ipaddress
from pathlib import Path
import re
import textwrap

ROOT = Path(__file__).resolve().parent
HEADER = '''services:
  updater:
    image: docker.io/library/docker:29.10.2-cli@sha256:cc8dfc3346c62e18fef4a763004e6a4a09edbe23c2796b5a531bc416fea27439
    restart: unless-stopped
    init: true
    network_mode: none
    read_only: true
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    tmpfs: ["/tmp:rw,noexec,nosuid,nodev,size=16m"]
    environment:
      DOCKER_CONFIG: /tmp/docker
      COMPOSE_DISABLE_ENV_FILE: "1"
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
    logging:
      options:
        max-size: "2m"
        max-file: "2"
    entrypoint:
      - /bin/sh
      - -c
      - |
'''


def render(board, collector, ip):
    if board == collector or not all(re.fullmatch(r'[a-z0-9][a-z0-9-]{0,48}', p)
                                     for p in (board, collector)):
        raise ValueError('Supply distinct lowercase Compose project names')
    addr = ipaddress.IPv4Address(ip)
    if not any(addr in ipaddress.ip_network(net) for net in (
            '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '127.0.0.0/8')):
        raise ValueError('Expected a private or loopback board address')
    template = (ROOT / 'watch.sh').read_text()
    script = (template.replace('__BOARD__', board).replace('__COLLECTOR__', collector)
              .replace('__BOARD_YAML__', (ROOT / 'board.yaml').read_text().rstrip())
              .replace('__COLLECTOR_YAML__', (ROOT / 'collector.yaml').read_text().rstrip())
              .replace('__IP__', str(addr)))
    return HEADER + textwrap.indent(script.replace('$', '$$'), '        ')


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--board-project', required=True)
    cli.add_argument('--collector-project', required=True)
    cli.add_argument('--board-ip', required=True)
    args = cli.parse_args()
    print(render(args.board_project, args.collector_project, args.board_ip), end='')
