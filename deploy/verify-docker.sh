#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

docker_cmd=${DOCKER_BIN:-docker}
docker_helper_dir=
if ! command -v "$docker_cmd" >/dev/null 2>&1 && [ -x /Applications/Docker.app/Contents/Resources/bin/docker ]; then
  docker_cmd=/Applications/Docker.app/Contents/Resources/bin/docker
  docker_helper_dir=/Applications/Docker.app/Contents/Resources/bin
fi
docker_trial() {
  if [ -n "$docker_helper_dir" ]; then
    env PATH="$docker_helper_dir:$PATH" "$docker_cmd" "$@"
  else
    "$docker_cmd" "$@"
  fi
}
dc() { docker_trial compose -p sharesave-egress-check -f deploy/compose.private.yml "$@"; }

PORT=${SHARESAVE_HTTPS_PORT:-18443}
export SHARESAVE_HTTPS_PORT=$PORT
CA=$(mktemp "${TMPDIR:-/tmp}/sharesave-ca.XXXXXX")
FILE_TMP=$(mktemp "${TMPDIR:-/tmp}/sharesave-file.XXXXXX")
HEADERS_TMP=$(mktemp "${TMPDIR:-/tmp}/sharesave-headers.XXXXXX")
OUTSIDE_NET="sharesave-outside-check-$$"
cleanup() {
  dc down -v >/dev/null 2>&1 || true
  docker_trial network rm "$OUTSIDE_NET" >/dev/null 2>&1 || true
  rm -f "$CA" "$FILE_TMP" "$HEADERS_TMP"
}
trap cleanup EXIT HUP INT TERM

dc up -d --build

attempt=0
until dc exec -T proxy cat /data/caddy/pki/authorities/local/root.crt > "$CA" 2>/dev/null && [ -s "$CA" ]; do
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 40 ]; then
    echo "Proxy internal CA did not appear." >&2
    dc logs --no-color >&2 || true
    exit 1
  fi
  sleep 1
done

BASE="https://sharesave.test:$PORT"
RESOLVE="sharesave.test:$PORT:127.0.0.1"
attempt=0
until curl -fsS --cacert "$CA" --resolve "$RESOLVE" "$BASE/" -o /dev/null 2>/dev/null; do
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 40 ]; then
    echo "Proxy did not serve HTTPS." >&2
    dc logs --no-color >&2 || true
    exit 1
  fi
  sleep 1
done

# Firewall loaded, app capabilities dropped, and egress policy enforced.
if ! dc exec -T sharesave nft list chain inet sharesave output; then
  dc logs --no-color sharesave >&2 || true
  exit 1
fi
dc exec -T -u 10001:10001 sharesave python /app/deploy/check_egress.py

# The app is not published; only the proxy is bound to localhost.
if docker_trial port "$(dc ps -q sharesave)" 8000/tcp >/dev/null 2>&1; then
  echo "App port is published directly." >&2
  exit 1
fi
docker_trial network create "$OUTSIDE_NET" >/dev/null
if docker_trial run --rm --network "$OUTSIDE_NET" python:3.12-slim python -c "import socket,sys; s=socket.socket(); s.settimeout(2); sys.exit(0 if s.connect_ex(('172.28.0.2',8000))==0 else 1)"; then
  echo "App was reachable directly from an outside network." >&2
  exit 1
fi
docker_trial network rm "$OUTSIDE_NET" >/dev/null
echo 'App port is not published and is unreachable from an outside bridge network.'

HEADERS=$(curl -fsS --cacert "$CA" --resolve "$RESOLVE" -D - -o /dev/null "$BASE/")
printf '%s' "$HEADERS" | grep -qi '^content-security-policy:'
printf '%s' "$HEADERS" | grep -qi '^x-content-type-options: nosniff'
printf '%s' "$HEADERS" | grep -qi '^referrer-policy: no-referrer'
if printf '%s' "$HEADERS" | grep -qi '^server:'; then
  echo "Upstream Server header leaked through the proxy." >&2
  exit 1
fi
echo 'TLS homepage returned HTTP 200 with verified certificate and hardened headers.'

TOKEN="sharesave-url-token-$$"
curl -fsS --cacert "$CA" --resolve "$RESOLVE" -o /dev/null "$BASE/?token=$TOKEN"
if dc logs --no-color proxy 2>&1 | grep -q "$TOKEN"; then
  echo "Proxy logs contained the request URL." >&2
  exit 1
fi
echo 'Proxy access logs do not contain request URLs.'

CODE=$(python3 -c "print('x' * 131072)" | curl -sS --cacert "$CA" --resolve "$RESOLVE" -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' --data-binary @- "$BASE/api/inspect")
if [ "$CODE" != 413 ]; then
  echo "Proxy body limit failed: HTTP $CODE" >&2
  exit 1
fi
echo 'Proxy rejected a 128 KiB request body (HTTP 413).'

SOURCE='https://raw.githubusercontent.com/python/cpython/main/LICENSE'
INSPECT=$(curl -fsS --cacert "$CA" --resolve "$RESOLVE" -H 'Content-Type: application/json' --data "{\"url\":\"$SOURCE\"}" "$BASE/api/inspect")
FILE_PAYLOAD=$(python3 - "$INSPECT" "$SOURCE" <<'PY'
import json, sys
meta = json.loads(sys.argv[1])
print(json.dumps({'url': sys.argv[2], 'expected_name': meta['name'], 'expected_mime': meta['mime'], 'expected_size': meta['size']}))
PY
)
STALE_PAYLOAD=$(python3 - "$INSPECT" "$SOURCE" <<'PY'
import json, sys
meta = json.loads(sys.argv[1])
print(json.dumps({'url': sys.argv[2], 'expected_name': meta['name'], 'expected_mime': meta['mime'], 'expected_size': meta['size'] + 1}))
PY
)
STALE_CODE=$(curl -sS --cacert "$CA" --resolve "$RESOLVE" -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' --data "$STALE_PAYLOAD" "$BASE/api/file")
if [ "$STALE_CODE" != 409 ]; then
  echo "Changed inspection metadata was not rejected: HTTP $STALE_CODE" >&2
  exit 1
fi
echo 'Changed inspection metadata rejected with HTTP 409.'
curl -fsS --cacert "$CA" --resolve "$RESOLVE" -H 'Content-Type: application/json' --data "$FILE_PAYLOAD" -D "$HEADERS_TMP" "$BASE/api/file" -o "$FILE_TMP"
grep -qi '^x-sharesave-name: LICENSE' "$HEADERS_TMP"
grep -qi '^x-sharesave-mime: text/plain' "$HEADERS_TMP"
python3 - "$INSPECT" "$FILE_TMP" <<'PY'
import json
import sys
meta = json.loads(sys.argv[1])
with open(sys.argv[2], 'rb') as handle:
    data = handle.read()
assert meta['name'] == 'LICENSE' and meta['mime'] == 'text/plain' and meta['size'] == len(data) and data
print(f'Direct-file inspection and transfer through the TLS proxy passed ({len(data)} bytes).')
PY

dc run --rm --no-deps -T probe-a proxy-hammer https://sharesave.test:8443 /caddy-data/caddy/pki/authorities/local/root.crt
dc run --rm --no-deps -T probe-b proxy-other https://sharesave.test:8443 /caddy-data/caddy/pki/authorities/local/root.crt
dc run --rm --no-deps -T probe-c direct-untrusted http://sharesave:8000 -
