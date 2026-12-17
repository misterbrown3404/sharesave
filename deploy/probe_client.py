"""Client probes for the private reverse-proxy trial.

Runs inside the compose network. The destination URL is deliberately unroutable
so the requests exercise quota identity without depending on external network.
"""
import json
import ssl
import sys
import urllib.error
import urllib.request

URL_ERROR = 'public HTTPS direct-file link'


def post(url, ca, forwarded):
    data = json.dumps({'url': 'https://127.0.0.1/x'}).encode()
    request = urllib.request.Request(
        url, data=data, method='POST', headers={'Content-Type': 'application/json'})
    if forwarded is not None:
        request.add_header('X-Forwarded-For', forwarded)
    context = ssl.create_default_context(cafile=ca) if url.startswith('https://') else None
    try:
        with urllib.request.urlopen(request, timeout=15, context=context) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def detail(body):
    try:
        return json.loads(body).get('detail', '')
    except (ValueError, AttributeError):
        return ''


def expect_url_error(status, body):
    if status != 400 or URL_ERROR not in detail(body):
        raise AssertionError(f'expected URL validation error, got {status}: {body[:200]!r}')


def expect_quota(status, body):
    if status != 429 or 'Too many requests' not in detail(body):
        raise AssertionError(f'expected per-client rate limit, got {status}: {body[:200]!r}')


def hammer(base, ca, chained):
    count = 0
    if chained:
        # A chained value would be rejected by the app if the proxy appended instead of replacing.
        expect_url_error(*post(base + '/api/inspect', ca, '1.1.1.1, 2.2.2.2'))
        count = 1
    while count < 12:
        expect_url_error(*post(base + '/api/inspect', ca, f'203.0.113.{count + 1}'))
        count += 1
    expect_quota(*post(base + '/api/inspect', ca, '203.0.113.99'))
    print('One client exhausted its 12-request bucket; spoofed forwarding headers created no new buckets.')


def main():
    mode, base = sys.argv[1], sys.argv[2]
    ca = sys.argv[3] if len(sys.argv) > 3 else '-'
    ca = None if ca == '-' else ca
    if mode == 'proxy-hammer':
        hammer(base, ca, chained=True)
    elif mode == 'proxy-other':
        expect_url_error(*post(base + '/api/inspect', ca, '198.51.100.77'))
        print('A distinct client behind the proxy received its own quota bucket.')
    elif mode == 'direct-untrusted':
        hammer(base, None, chained=False)
    else:
        raise SystemExit(f'unknown probe mode: {mode}')


if __name__ == '__main__':
    main()
