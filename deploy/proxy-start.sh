#!/bin/sh
set -eu
# nft failure stops startup; the proxy never runs without the egress policy.
nft delete table inet sharesave_proxy 2>/dev/null || true
nft -f /app/deploy/proxy-egress.nft
chown -R 10002:10002 /data /config
exec setpriv --reuid=10002 --regid=10002 --clear-groups --bounding-set=-chown,-net_admin,-setuid,-setgid,-setpcap caddy run --config /etc/caddy/Caddyfile --adapter caddyfile
