#!/bin/sh
set -eu
DB="${SHARESAVE_QUOTA_DB:-/data/sharesave-quota.sqlite3}"
if [ "$(id -u)" = "0" ]; then
    umask 077
    DB_DIR=$(dirname "$DB")
    mkdir -p "$DB_DIR"
    case "$DB_DIR" in
        /tmp|/var/tmp) ;;
        *) chown 10001:10001 "$DB_DIR" ;;
    esac
    export SHARESAVE_QUOTA_DB="$DB"
    exec setpriv --reuid=10001 --regid=10001 --clear-groups --bounding-set=-all \
        uvicorn server:app --host 0.0.0.0 --port "${PORT:-8000}" --no-access-log --no-proxy-headers
fi
export SHARESAVE_QUOTA_DB="$DB"
exec uvicorn server:app --host 0.0.0.0 --port "${PORT:-8000}" --no-access-log --no-proxy-headers
