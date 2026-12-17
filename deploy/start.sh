#!/bin/sh
set -eu
# nft failure stops startup; the application never runs without the egress policy.
nft delete table inet sharesave 2>/dev/null || true
nft -f /app/deploy/egress.nft
exec setpriv --reuid=10001 --regid=10001 --clear-groups --bounding-set=-net_admin uvicorn server:app --host 0.0.0.0 --port 8000 --no-access-log --no-proxy-headers
