#!/bin/sh
# Local release checks. This does not clear production deployment gates.
set -eu
cd "$(dirname "$0")/.."
PY="${PYTHON:-.venv/bin/python}"
"$PY" -m py_compile server.py shortcuts.py observability.py quotas.py content.py identity.py resolver.py ytdlp.py
node --check web/theme.js
node --check web/app.js
node --check web/download-core.js
node --check web/settings.js
node --check web/ios.js
node --check web/sw.js
node --test tests/js/*.test.mjs
sh -n deploy/start.sh deploy/proxy-start.sh deploy/verify-docker.sh deploy/railway-start.sh deploy/release-check.sh
git diff --check
"$PY" -W error::ResourceWarning -m unittest discover -s tests
