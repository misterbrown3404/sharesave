"""Privacy-aware, bounded operational counters and metrics authorization.

Counters live only in process memory and use fixed route, method, status-family,
latency-bucket and error-code labels. Raw URLs, query strings, hosts, filenames,
tokens, client addresses and exception messages are never recorded here.
"""
import secrets
import threading
import time

OPS_TOKEN_MIN = 16
OPS_TOKEN_MAX = 256

EXACT_ROUTES = {
    '/': '/',
    '/index.html': '/',
    '/ios': '/ios',
    '/share': '/share',
    '/healthz': '/healthz',
    '/api/inspect': '/api/inspect',
    '/api/resolve': '/api/resolve',
    '/api/file': '/api/file',
    '/api/mastodon': '/api/mastodon',
    '/api/thumbnail': '/api/thumbnail',
    '/api/shortcut/download': '/api/shortcut/download',
    '/api/ios/config': '/api/ios/config',
    '/api/ops/metrics': '/api/ops/metrics',
}
STATIC_PATHS = frozenset({
    '/app.js', '/theme.js', '/style.css', '/sw.js', '/manifest.json', '/icon.svg',
    '/icon-192.png', '/icon-512.png', '/ios.css', '/ios.js',
})
ROUTE_PREFIXES = (
    ('/api/shortcut/job/', '/api/shortcut/job/{job_id}'),
    ('/api/shortcut/file/', '/api/shortcut/file/{token}/{filename}'),
)
METHODS = frozenset({'GET', 'POST', 'HEAD', 'OPTIONS'})
DURATION_BUCKETS = (
    ('le_50', 50.0),
    ('le_250', 250.0),
    ('le_1000', 1000.0),
    ('le_5000', 5000.0),
    ('gt_5000', None),
)
ERROR_CODES = frozenset({
    'not_found', 'unauthorized', 'invalid_request', 'invalid_url',
    'metadata_changed', 'file_too_large', 'rate_limited', 'server_busy',
    'timeout', 'request_rejected', 'misconfigured', 'shortcut_busy',
    'link_expired', 'link_not_found', 'job_expired', 'job_not_found',
    'method_not_allowed', 'server_error', 'server_restarted',
    'extractor_unavailable', 'extraction_failed', 'auth_required',
    'login_required', 'drm_protected', 'region_restricted', 'platform_blocked',
    'ffmpeg_required', 'unsupported_source', 'format_unavailable',
    'no_downloadable_formats', 'unavailable', 'invalid_format',
    'invalid_media', 'unsupported_container', 'extractor_output_limit',
    'extractor_invalid_response', 'unsupported_download',
    'playlist_unsupported', 'live_unsupported', 'stream_aborted',
    'upstream_error', 'http_error',
})
STATUS_ERRORS = {
    400: 'invalid_url',
    401: 'unauthorized',
    403: 'request_rejected',
    404: 'not_found',
    405: 'method_not_allowed',
    409: 'metadata_changed',
    410: 'link_expired',
    413: 'file_too_large',
    422: 'request_rejected',
    429: 'rate_limited',
    502: 'upstream_error',
    503: 'server_busy',
    504: 'timeout',
}


def iso_utc(timestamp):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(timestamp))


def route_label(path):
    if path in EXACT_ROUTES:
        return EXACT_ROUTES[path]
    if path in STATIC_PATHS:
        return '/static'
    for prefix, label in ROUTE_PREFIXES:
        if path.startswith(prefix):
            return label
    return '/other'


def method_label(method):
    value = str(method or '').upper()
    return value if value in METHODS else 'OTHER'


def status_family(status):
    try:
        code = int(status)
    except (TypeError, ValueError):
        return 'other'
    if 200 <= code < 300:
        return '2xx'
    if 300 <= code < 400:
        return '3xx'
    if 400 <= code < 500:
        return '4xx'
    if 500 <= code < 600:
        return '5xx'
    return 'other'


def duration_bucket(duration_ms):
    value = max(0.0, float(duration_ms))
    for label, limit in DURATION_BUCKETS:
        if limit is None or value <= limit:
            return label
    return 'gt_5000'


def http_error_code(status, detail):
    if isinstance(detail, dict):
        code = detail.get('code')
        if isinstance(code, str) and code in ERROR_CODES:
            return code
    return STATUS_ERRORS.get(status, 'http_error')


def validate_ops_token(raw):
    if raw is None:
        return None, None
    value = str(raw).strip()
    if not value:
        return None, None
    if (not (OPS_TOKEN_MIN <= len(value) <= OPS_TOKEN_MAX) or
            any(not (32 <= ord(char) <= 126) or char.isspace() for char in value)):
        return None, f'SHARESAVE_OPS_TOKEN must be {OPS_TOKEN_MIN}–{OPS_TOKEN_MAX} visible ASCII characters without spaces.'
    return value, None


def authorization_token(header):
    if not isinstance(header, str):
        return None
    scheme, separator, value = header.partition(' ')
    if not separator or scheme.lower() != 'bearer' or not value:
        return None
    return value


def token_matches(supplied, expected):
    if not supplied or not expected:
        return False
    try:
        return secrets.compare_digest(supplied.encode('utf-8'), expected.encode('ascii'))
    except UnicodeError:
        return False


class Metrics:
    def __init__(self):
        self.started_at = time.time()
        self._lock = threading.Lock()
        self._requests = {}
        self._latency = {label: 0 for label, _ in DURATION_BUCKETS}
        self._errors = {}

    def record_request(self, method, path, status, duration_ms=0.0):
        route = route_label(path)
        verb = method_label(method)
        family = status_family(status)
        bucket = duration_bucket(duration_ms)
        with self._lock:
            routes = self._requests.setdefault(route, {})
            methods = routes.setdefault(verb, {})
            methods[family] = methods.get(family, 0) + 1
            self._latency[bucket] = self._latency.get(bucket, 0) + 1

    def record_error(self, code):
        safe = code if isinstance(code, str) and code in ERROR_CODES else 'http_error'
        with self._lock:
            self._errors[safe] = self._errors.get(safe, 0) + 1

    def snapshot(self):
        with self._lock:
            requests = {
                route: {
                    verb: {family: methods[family] for family in sorted(methods)}
                    for verb, methods in sorted(routes.items())
                }
                for route, routes in sorted(self._requests.items())
            }
            latency = {label: self._latency.get(label, 0) for label, _ in DURATION_BUCKETS}
            errors = {code: self._errors[code] for code in sorted(self._errors)}
            total = sum(
                count
                for routes in requests.values()
                for methods in routes.values()
                for count in methods.values()
            )
        now = time.time()
        return {
            'started_at': iso_utc(self.started_at),
            'uptime_seconds': max(0, int(now - self.started_at)),
            'request_total': total,
            'requests': requests,
            'latency_ms': latency,
            'errors': errors,
        }
