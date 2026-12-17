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
export SHARESAVE_HOST_PORT=18080
trap 'docker_trial compose -p sharesave-egress-check -f deploy/compose.private.yml down' EXIT HUP INT TERM
docker_trial compose -p sharesave-egress-check -f deploy/compose.private.yml up -d --build
# Prove that the firewall loaded, then probe from the same unprivileged UID as the app.
if ! docker_trial compose -p sharesave-egress-check -f deploy/compose.private.yml exec -T sharesave nft list chain inet sharesave output; then
  docker_trial compose -p sharesave-egress-check -f deploy/compose.private.yml logs --no-color sharesave
  exit 1
fi
docker_trial compose -p sharesave-egress-check -f deploy/compose.private.yml exec -T -u 10001:10001 sharesave python /app/deploy/check_egress.py
python3 - <<'PY'
import json
from urllib.request import urlopen, Request
with urlopen('http://127.0.0.1:18080/', timeout=8) as response:
    assert response.status == 200
print('Container homepage returned HTTP 200.')
source = 'https://raw.githubusercontent.com/python/cpython/main/LICENSE'
payload = json.dumps({'url': source}).encode()
def post(path):
    request = Request('http://127.0.0.1:18080' + path, data=payload, headers={'Content-Type': 'application/json'})
    with urlopen(request, timeout=50) as response:
        return response.read()
meta = json.loads(post('/api/inspect'))
assert meta['name'] == 'LICENSE' and meta['mime'] == 'text/plain' and meta['size'] > 0
file_bytes = post('/api/file')
assert len(file_bytes) == meta['size']
print(f"Direct-file inspection and transfer passed ({len(file_bytes)} bytes).")
PY
