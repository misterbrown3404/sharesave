"""Bounded yt-dlp and FFmpeg process integration with SSRF-guarded egress.

yt-dlp is used for metadata extraction and, after an explicit format choice,
download into a private temporary directory. Every extractor/downloader
connection must pass through LocalEgressProxy, which accepts only HTTPS
CONNECT to port 443 after resolving and validating public destination IPs.
No cookies, credentials, browser profiles, external configs or plugins are
loaded. FFmpeg is optional and only used for local merging/remuxing.
"""
import html
import http.client
import ipaddress
import json
import os
import re
import select
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit
import urllib.error
import urllib.request

from resolver import (EXTENSION_MIMES, LIMIT_BYTES, ExtractionError, FORMAT_ID_RE,
                      classify_extractor_error, is_safe_format_id, mime_for_ext,
                      normalize_metadata, platform_for, safe_https_media_url,
                      safe_name, threads_post_code, youtube_video_url)

STDOUT_LIMIT = 4 * 1024 * 1024
STDERR_LIMIT = 64 * 1024
HEADER_LIMIT = 8192
PROXY_METADATA_BYTES = 16 * 1024 * 1024
PROXY_DOWNLOAD_BYTES = 2 * LIMIT_BYTES + 16 * 1024 * 1024


def _executable(path):
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def find_ytdlp():
    configured = os.environ.get('SHARESAVE_YTDLP_BIN')
    if configured:
        return configured if _executable(configured) else None
    sibling = Path(sys.executable).with_name('yt-dlp')
    if _executable(str(sibling)):
        return str(sibling)
    return shutil.which('yt-dlp')


def find_ffmpeg():
    configured = os.environ.get('SHARESAVE_FFMPEG')
    if configured:
        return configured if _executable(configured) else None
    found = shutil.which('ffmpeg')
    if found and _executable(found):
        return found
    return None


class BudgetExceeded(Exception):
    pass


class TrafficBudget:
    def __init__(self, max_bytes):
        self.max_bytes = max_bytes
        self.used = 0
        self.exceeded = False
        self.lock = threading.Lock()

    def take(self, count):
        with self.lock:
            if self.used + count > self.max_bytes:
                self.exceeded = True
                raise BudgetExceeded('egress budget exceeded')
            self.used += count


class LocalEgressProxy:
    """Loopback CONNECT proxy that allows only public HTTPS port 443."""

    def __init__(self, resolve_public, deadline, max_bytes):
        self.resolve_public = resolve_public
        self.deadline = deadline
        self.budget = TrafficBudget(max_bytes)
        self.listener = None
        self.port = None
        self.thread = None
        self.stop_event = threading.Event()
        self.active = set()
        self.lock = threading.Lock()

    def start(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', 0))
        listener.listen(16)
        listener.settimeout(0.2)
        self.listener = listener
        self.port = listener.getsockname()[1]
        self.thread = threading.Thread(target=self._accept_loop, name='sharesave-egress-proxy', daemon=True)
        self.thread.start()
        return 'http://127.0.0.1:' + str(self.port)

    def stop(self):
        self.stop_event.set()
        if self.listener:
            try:
                self.listener.close()
            except OSError:
                pass
        with self.lock:
            for sock in list(self.active):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass
            self.active.clear()
        if self.thread:
            self.thread.join(timeout=1.0)

    def _remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError('egress deadline exceeded')
        return left

    def _accept_loop(self):
        while not self.stop_event.is_set():
            try:
                client, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            client.settimeout(5)
            with self.lock:
                self.active.add(client)
            thread = threading.Thread(target=self._handle, args=(client,), daemon=True)
            thread.start()

    def _respond(self, client, line):
        try:
            client.sendall((line + '\r\n').encode('ascii'))
        except OSError:
            pass

    def _handle(self, client):
        upstream = None
        try:
            data = b''
            while b'\r\n\r\n' not in data:
                if len(data) > HEADER_LIMIT:
                    self._respond(client, 'HTTP/1.1 431 Request Header Fields Too Large\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                    return
                left = self._remaining()
                client.settimeout(min(5.0, left))
                chunk = client.recv(4096)
                if not chunk:
                    return
                data += chunk
            head = data.split(b'\r\n\r\n', 1)[0]
            lines = head.split(b'\r\n')
            try:
                method, target, version = lines[0].decode('ascii').split(' ', 2)
            except (UnicodeDecodeError, ValueError):
                self._respond(client, 'HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                return
            if method != 'CONNECT' or version not in ('HTTP/1.1', 'HTTP/1.0'):
                self._respond(client, 'HTTP/1.1 405 Method Not Allowed\r\nAllow: CONNECT\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                return
            if ':' not in target:
                self._respond(client, 'HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                return
            host, port = target.rsplit(':', 1)
            if port != '443':
                self._respond(client, 'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                return
            if (not host or len(host) > 253 or '.' not in host or
                    not all(label and len(label) <= 63 for label in host.split('.')) or
                    any(not (c.isalnum() or c in '.-') for c in host)):
                self._respond(client, 'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                return
            if self.stop_event.is_set() or time.monotonic() >= self.deadline:
                self._respond(client, 'HTTP/1.1 504 Gateway Timeout\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                return
            try:
                ip = self.resolve_public(host, self.deadline)
                address = ipaddress.ip_address(ip)
                if not address.is_global or address.is_multicast:
                    raise ValueError('non-public address')
            except Exception:
                self._respond(client, 'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                return
            upstream = socket.create_connection((str(address), 443), timeout=min(10.0, self._remaining()))
            upstream.settimeout(min(10.0, self._remaining()))
            with self.lock:
                self.active.add(upstream)
            client.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            self._relay(client, upstream)
        except (OSError, TimeoutError, ValueError):
            pass
        finally:
            if upstream is not None:
                with self.lock:
                    self.active.discard(upstream)
                try:
                    upstream.close()
                except OSError:
                    pass
            with self.lock:
                self.active.discard(client)
            try:
                client.close()
            except OSError:
                pass

    def _relay(self, client, upstream):
        sockets = (client, upstream)
        while not self.stop_event.is_set():
            left = self._remaining()
            readable, _, _ = select.select(sockets, (), (), min(0.2, left))
            for source in readable:
                try:
                    data = source.recv(65536)
                except OSError:
                    return
                if not data:
                    return
                try:
                    self.budget.take(len(data))
                except BudgetExceeded:
                    return
                destination = upstream if source is client else client
                try:
                    destination.sendall(data)
                except OSError:
                    return


def _kill(proc):
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=1)
    except Exception:
        pass


def _stream_reader(stream, limit, target, proc_ref):
    total = 0
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                target['exceeded'] = True
                proc = proc_ref.get('proc')
                if proc:
                    _kill(proc)
                break
            target['data'].extend(chunk)
    except (OSError, ValueError):
        pass


def run_bounded(args, deadline, cwd=None, env_extra=None, stdout_limit=STDOUT_LIMIT, stderr_limit=STDERR_LIMIT):
    if deadline <= time.monotonic():
        raise ExtractionError('timeout', 'Source resolution timed out.', 504)
    env = {
        'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
        'HOME': cwd or '/tmp',
        'TMPDIR': cwd or '/tmp',
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONIOENCODING': 'utf-8',
        'NO_COLOR': '1',
        'LANG': 'C.UTF-8',
        'LC_ALL': 'C.UTF-8',
    }
    if env_extra:
        env.update(env_extra)
    proc_ref = {}
    try:
        proc = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
    except OSError:
        raise ExtractionError('extractor_unavailable', 'The media extractor is not available on the server.')
    proc_ref['proc'] = proc
    out = {'data': bytearray(), 'exceeded': False}
    err = {'data': bytearray(), 'exceeded': False}
    out_thread = threading.Thread(target=_stream_reader, args=(proc.stdout, stdout_limit, out, proc_ref), daemon=True)
    err_thread = threading.Thread(target=_stream_reader, args=(proc.stderr, stderr_limit, err, proc_ref), daemon=True)
    out_thread.start()
    err_thread.start()
    timed_out = False
    try:
        proc.wait(timeout=max(0.1, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill(proc)
    out_thread.join(timeout=1.0)
    err_thread.join(timeout=1.0)
    for stream in (proc.stdout, proc.stderr):
        try:
            stream.close()
        except OSError:
            pass
    if timed_out:
        raise ExtractionError('timeout', 'Source resolution or media download timed out.', 504)
    if out['exceeded'] or err['exceeded']:
        raise ExtractionError('extractor_output_limit', 'The media extractor returned too much output.')
    return proc.returncode, bytes(out['data']), bytes(err['data'])


def _base_command(ytdlp_bin, proxy_url, deadline, cwd):
    remaining = max(1, min(15, int(deadline - time.monotonic())))
    return [
        ytdlp_bin, '--ignore-config', '--no-config-locations', '--no-plugin-dirs',
        '--no-playlist', '--no-warnings', '--no-progress', '--no-cookies',
        '--no-cookies-from-browser', '--no-cache-dir', '--no-mtime',
        '--no-write-thumbnail', '--no-write-info-json', '--no-write-description',
        '--no-write-comments', '--no-write-subs', '--no-exec', '--no-continue',
        '--retries', '0', '--extractor-retries', '0', '--fragment-retries', '0',
        '--socket-timeout', str(remaining), '--proxy', proxy_url,
        '--downloader', 'http,m3u8,dash:native', '--paths', cwd,
    ]


def _proxy_env(proxy_url):
    return {
        'HTTP_PROXY': proxy_url, 'HTTPS_PROXY': proxy_url, 'ALL_PROXY': proxy_url,
        'http_proxy': proxy_url, 'https_proxy': proxy_url, 'all_proxy': proxy_url,
        'NO_PROXY': '', 'no_proxy': '',
    }


FACEBOOK_SHARE_HTML_LIMIT = 128 * 1024
FACEBOOK_SHARE_UA = (
    'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) '
    'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1'
)
FACEBOOK_SHARE_REDIRECT_LIMIT = 3
_ATTRIBUTE_RE = re.compile(r'''([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))''')


def _facebook_host(host):
    host = (host or '').lower().rstrip('.')
    return host == 'facebook.com' or host.endswith('.facebook.com')


def _is_facebook_share_url(raw):
    try:
        parsed = urlsplit(raw)
    except (TypeError, ValueError):
        return False
    return bool(
        parsed.scheme == 'https' and _facebook_host(parsed.hostname) and
        re.fullmatch(r'/share/[vr]/[^/?#]+/?', parsed.path) and
        not parsed.username and not parsed.password and parsed.port in (None, 443) and
        not parsed.fragment
    )


def _tag_attributes(tag):
    attrs = {}
    for match in _ATTRIBUTE_RE.finditer(tag):
        value = match.group(2)
        if value is None:
            value = match.group(3)
        if value is None:
            value = match.group(4)
        attrs[match.group(1).lower()] = html.unescape(value or '')
    return attrs


def _facebook_share_canonical(body):
    """Return a same-site public Facebook post/video URL from share-page metadata."""
    if not isinstance(body, str) or not body:
        return None
    candidates = []
    for tag in re.findall(r'<meta\b[^>]*>', body, re.I):
        attrs = _tag_attributes(tag)
        if (attrs.get('property', '').lower() == 'og:url' or attrs.get('name', '').lower() == 'og:url'):
            if attrs.get('content'):
                candidates.append(attrs['content'])
    for tag in re.findall(r'<link\b[^>]*>', body, re.I):
        attrs = _tag_attributes(tag)
        if 'canonical' in attrs.get('rel', '').lower().split() and attrs.get('href'):
            candidates.append(attrs['href'])
    for raw_candidate in candidates:
        candidate = raw_candidate.strip()
        if not candidate or len(candidate) > 2048:
            continue
        if any(ord(c) < 33 or ord(c) == 127 for c in candidate):
            continue
        try:
            parsed = urlsplit(candidate)
        except (TypeError, ValueError):
            continue
        if (parsed.scheme != 'https' or not _facebook_host(parsed.hostname) or
                parsed.username or parsed.password or parsed.port not in (None, 443) or
                parsed.fragment):
            continue
        parts = [part for part in parsed.path.split('/') if part]
        if len(parts) >= 3 and parts[1] in ('posts', 'videos'):
            return candidate
        if len(parts) >= 2 and parts[0] == 'reel':
            return candidate
        if parts and parts[0] == 'watch':
            return candidate
        if parts and parts[0] in ('video.php', 'permalink.php', 'story.php'):
            return candidate
    return None


class _FacebookShareRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = FACEBOOK_SHARE_REDIRECT_LIMIT
    max_repeats = 2

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target = urljoin(req.full_url, newurl)
            parsed = urlsplit(target)
        except (TypeError, ValueError):
            return None
        if (parsed.scheme != 'https' or not _facebook_host(parsed.hostname) or
                parsed.username or parsed.password or parsed.port not in (None, 443) or
                parsed.fragment or parsed.path.startswith('/login') or
                parsed.path.startswith('/checkpoint') or
                any(ord(c) < 33 or ord(c) == 127 for c in target)):
            return None
        return super().redirect_request(req, fp, code, msg, headers, target)


def _fetch_facebook_share_page(url, proxy_url, deadline):
    """Fetch bounded public share-page HTML through the validated local proxy."""
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({'https': proxy_url}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        _FacebookShareRedirectHandler(),
    )
    request = urllib.request.Request(url, headers={
        'User-Agent': FACEBOOK_SHARE_UA,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-us,en;q=0.5',
        'Accept-Encoding': 'identity',
        'Connection': 'close',
    })
    with opener.open(request, timeout=max(1.0, min(8.0, left))) as response:
        if response.status != 200:
            return None
        content_type = (response.headers.get('Content-Type') or '').split(';')[0].strip().lower()
        if content_type not in ('text/html', 'application/xhtml+xml'):
            return None
        encoding = (response.headers.get('Content-Encoding') or 'identity').lower()
        if encoding not in ('', 'identity'):
            return None
        length = response.headers.get('Content-Length')
        if length is not None and (not re.fullmatch(r'[0-9]+', length) or int(length) > FACEBOOK_SHARE_HTML_LIMIT):
            return None
        body = response.read(FACEBOOK_SHARE_HTML_LIMIT + 1)
        if len(body) > FACEBOOK_SHARE_HTML_LIMIT:
            return None
    try:
        return body.decode('utf-8')
    except UnicodeDecodeError:
        return body.decode('utf-8', 'replace')


def _canonical_facebook_share_url(url, proxy_url, deadline):
    if not _is_facebook_share_url(url) or time.monotonic() >= deadline:
        return None
    try:
        page = _fetch_facebook_share_page(url, proxy_url, deadline)
    except (OSError, ValueError, UnicodeError, http.client.HTTPException):
        return None
    if not page:
        return None
    return _facebook_share_canonical(page)


THREADS_POST_HTML_LIMIT = 4 * 1024 * 1024
THREADS_POST_REDIRECT_LIMIT = 3
THREADS_POST_UA = FACEBOOK_SHARE_UA


def _threads_host(host):
    host = (host or '').lower().rstrip('.')
    return host in ('threads.com', 'threads.net') or any(
        host.endswith('.' + domain) for domain in ('threads.com', 'threads.net'))


class _ThreadsRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = THREADS_POST_REDIRECT_LIMIT
    max_repeats = 2

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target = urljoin(req.full_url, newurl)
            parsed = urlsplit(target)
        except (TypeError, ValueError):
            return None
        if (parsed.scheme != 'https' or not _threads_host(parsed.hostname) or
                parsed.username or parsed.password or parsed.port not in (None, 443) or
                parsed.fragment or parsed.path.startswith('/login') or
                parsed.path.startswith('/checkpoint') or
                any(ord(c) < 33 or ord(c) == 127 for c in target)):
            return None
        return super().redirect_request(req, fp, code, msg, headers, target)


def _threads_post_fetch_url(raw):
    parsed = urlsplit(raw)
    path = parsed.path.rstrip('/')
    if path.endswith('/media'):
        path = path[:-len('/media')]
    return 'https://' + (parsed.hostname or '').lower() + path


def _threads_post_embed_url(raw):
    return _threads_post_fetch_url(raw) + '/embed'


def _fetch_threads_post_page(url, proxy_url, deadline):
    """Fetch bounded public Threads post HTML through the validated local proxy."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise ExtractionError('timeout', 'Source resolution timed out.', 504)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({'https': proxy_url}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        _ThreadsRedirectHandler(),
    )
    request = urllib.request.Request(url, headers={
        'User-Agent': THREADS_POST_UA,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-us,en;q=0.5',
        'Accept-Encoding': 'identity',
        'Connection': 'close',
    })
    try:
        with opener.open(request, timeout=max(1.0, min(10.0, left))) as response:
            if response.status != 200:
                raise ExtractionError('unavailable', 'The Threads post is unavailable or has been removed.')
            content_type = (response.headers.get('Content-Type') or '').split(';')[0].strip().lower()
            if content_type not in ('text/html', 'application/xhtml+xml'):
                raise ExtractionError('extraction_failed', 'Threads did not return a public HTML post page.')
            encoding = (response.headers.get('Content-Encoding') or 'identity').lower()
            if encoding not in ('', 'identity'):
                raise ExtractionError('extraction_failed', 'Threads returned an unsupported compressed page.')
            length = response.headers.get('Content-Length')
            if length is not None and (not re.fullmatch(r'[0-9]+', length) or
                                       int(length) > THREADS_POST_HTML_LIMIT):
                raise ExtractionError('extractor_output_limit', 'The Threads page was too large to inspect.')
            body = response.read(THREADS_POST_HTML_LIMIT + 1)
            if len(body) > THREADS_POST_HTML_LIMIT:
                raise ExtractionError('extractor_output_limit', 'The Threads page was too large to inspect.')
    except ExtractionError:
        raise
    except urllib.error.HTTPError as error:
        if error.code == 401:
            raise ExtractionError('auth_required', 'This Threads post requires login or is not publicly accessible.')
        if error.code == 403:
            raise ExtractionError('platform_blocked', 'Threads is blocking requests from this server.')
        if error.code in (404, 410):
            raise ExtractionError('unavailable', 'The Threads post is unavailable or has been removed.')
        if error.code == 429:
            raise ExtractionError('rate_limited', 'The source is rate-limiting extraction. Try again later.', 503)
        if error.code in (301, 302, 303, 307, 308):
            raise ExtractionError('auth_required', 'This Threads post requires login or is not publicly accessible.')
        raise ExtractionError('extraction_failed', 'Could not read public metadata from this Threads post.')
    except (OSError, ValueError, UnicodeError, http.client.HTTPException):
        if time.monotonic() >= deadline:
            raise ExtractionError('timeout', 'Source resolution timed out.', 504)
        raise ExtractionError('extraction_failed', 'Could not read public metadata from this Threads post.')
    if time.monotonic() >= deadline:
        raise ExtractionError('timeout', 'Source resolution timed out.', 504)
    try:
        return body.decode('utf-8')
    except UnicodeDecodeError:
        return body.decode('utf-8', 'replace')


def _threads_post_objects(body, code):
    objects = []
    if not isinstance(body, str) or not body:
        return objects
    for match in re.finditer(r'<script\b([^>]*)>(.*?)</script>', body, re.I | re.S):
        attrs = _tag_attributes(match.group(1))
        if attrs.get('type', '').lower() != 'application/json':
            continue
        content = match.group(2).strip()
        if not content or len(content) > THREADS_POST_HTML_LIMIT:
            continue
        try:
            root = json.loads(content)
        except (ValueError, RecursionError):
            continue
        stack = [root]
        seen = 0
        while stack:
            seen += 1
            if seen > 250000:
                break
            node = stack.pop()
            if isinstance(node, dict):
                if (node.get('code') == code and
                        ('media_type' in node or 'video_versions' in node or
                         'image_versions2' in node)):
                    objects.append(node)
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)
    return objects


def _threads_dimension(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > 65535:
        return None
    return value


def _threads_video_versions(post):
    raw_versions = post.get('video_versions')
    if not isinstance(raw_versions, list):
        return []
    versions = []
    seen = set()
    for index, raw in enumerate(raw_versions[:64]):
        if not isinstance(raw, dict):
            continue
        url = raw.get('url')
        if not isinstance(url, str) or not (0 < len(url) <= 8192):
            continue
        if not safe_https_media_url(url) or url in seen:
            continue
        version_type = raw.get('type')
        if (isinstance(version_type, bool) or not isinstance(version_type, int) or
                version_type <= 0 or version_type > 10 ** 9):
            fmt_id = 'v' + str(index + 1)
        else:
            fmt_id = 'v' + str(version_type)
        if not FORMAT_ID_RE.fullmatch(fmt_id) or fmt_id in seen:
            continue
        seen.add(fmt_id)
        seen.add(url)
        width = _threads_dimension(raw.get('width'))
        height = _threads_dimension(raw.get('height'))
        versions.append({
            'format_id': fmt_id,
            'url': url,
            'raw': {
                'format_id': fmt_id, 'ext': 'mp4', 'url': url, 'protocol': 'https',
                'vcodec': None, 'acodec': None, 'width': width, 'height': height,
            },
        })
    return versions


def _threads_meta_content(body, names):
    for tag in re.findall(r'<meta\b[^>]*>', body, re.I):
        attrs = _tag_attributes(tag)
        key = (attrs.get('property') or attrs.get('name') or '').lower()
        if key in names and attrs.get('content'):
            return html.unescape(attrs['content'])
    return ''


def _threads_embed_text(body, class_name):
    marker = re.search(r'class="[^"]*\b' + re.escape(class_name) + r'\b[^"]*"[^>]*>', body, re.I)
    if not marker:
        return ''
    window = body[marker.end():marker.end() + 2048]
    span = re.search(r'<span[^>]*>(.*?)</span>', window, re.S | re.I)
    raw = span.group(1) if span else re.match(r'([^<]*)', window).group(1)
    text = re.sub(r'<[^>]+>', ' ', raw)
    return re.sub(r'\s+', ' ', html.unescape(text)).strip()


def _threads_embed_payload(body):
    urls = []
    seen = set()
    for tag in re.findall(r'<(?:source|video)\b[^>]*>', body or '', re.I):
        attrs = _tag_attributes(tag)
        url = attrs.get('src')
        if (isinstance(url, str) and 0 < len(url) <= 8192 and
                safe_https_media_url(url) and url not in seen):
            seen.add(url)
            urls.append(url)
    versions = []
    if urls:
        versions.append({
            'format_id': 'embed',
            'url': urls[0],
            'raw': {
                'format_id': 'embed', 'ext': 'mp4', 'url': urls[0], 'protocol': 'https',
                'vcodec': None, 'acodec': None,
            },
        })
    caption = _threads_embed_text(body, 'BodyTextContainer')
    uploader = _threads_embed_text(body, 'AuthorIdentity')
    if not uploader:
        uploader = _threads_embed_text(body, 'NameContainer')
    title = caption or ('Threads post by ' + uploader if uploader else 'Threads video')
    return {
        'title': title,
        'uploader': uploader,
        'duration': None,
        'video_versions': versions,
    }


def _threads_post_payload(body, code):
    objects = _threads_post_objects(body, code)
    if not objects:
        raise ExtractionError('extraction_failed',
                              'Could not read public post metadata from this Threads page.')
    rated = [(len(_threads_video_versions(obj)), len(obj), obj) for obj in objects]
    versions = _threads_video_versions(max(rated, key=lambda item: (item[0], item[1]))[2])
    caption = ''
    uploader = ''
    duration = None
    for obj in objects:
        caption_obj = obj.get('caption')
        if isinstance(caption_obj, dict) and not caption:
            text = caption_obj.get('text')
            if isinstance(text, str) and text.strip():
                caption = text
        user = obj.get('user')
        if isinstance(user, dict) and not uploader:
            name = user.get('full_name') or user.get('username')
            if isinstance(name, str) and name.strip():
                uploader = name.strip()
        if duration is None:
            raw_duration = obj.get('video_duration')
            if (not isinstance(raw_duration, bool) and
                    isinstance(raw_duration, (int, float)) and raw_duration >= 0):
                duration = int(raw_duration)
    if not caption:
        caption = _threads_meta_content(body, {'og:description', 'description', 'twitter:description'})
    title = caption.strip() or ('Threads post by ' + uploader if uploader else 'Threads video')
    return {
        'title': title,
        'uploader': uploader,
        'duration': duration,
        'video_versions': versions,
    }


def _threads_output_limit(budget):
    if budget is not None and budget.exceeded:
        raise ExtractionError('extractor_output_limit', 'The source returned too much metadata traffic.')


def _threads_payload(url, proxy_url, deadline, code, budget=None):
    """Read public Threads post metadata, falling back to its public embed page."""
    main_url = _threads_post_fetch_url(url)
    try:
        body = _fetch_threads_post_page(main_url, proxy_url, deadline)
    except ExtractionError as primary:
        _threads_output_limit(budget)
        if primary.code not in ('extraction_failed', 'rate_limited', 'platform_blocked'):
            raise
        return _threads_embed_fallback(url, proxy_url, deadline, primary, budget)
    _threads_output_limit(budget)
    try:
        return _threads_post_payload(body, code)
    except ExtractionError as primary:
        if primary.code != 'extraction_failed':
            raise
        return _threads_embed_fallback(url, proxy_url, deadline, primary, budget)


def _threads_embed_fallback(url, proxy_url, deadline, primary, budget=None):
    if time.monotonic() >= deadline:
        raise primary
    try:
        body = _fetch_threads_post_page(_threads_post_embed_url(url), proxy_url, deadline)
    except ExtractionError:
        _threads_output_limit(budget)
        raise primary
    _threads_output_limit(budget)
    payload = _threads_embed_payload(body)
    if not payload['video_versions']:
        raise primary
    return payload


def _threads_metadata(url, deadline, resolve_public):
    code = threads_post_code(url)
    if not code:
        raise ExtractionError('unsupported_source', 'No permitted extractor supports this URL.')
    proxy = LocalEgressProxy(resolve_public, deadline, PROXY_METADATA_BYTES)
    try:
        proxy_url = proxy.start()
        payload = _threads_payload(url, proxy_url, deadline, code, proxy.budget)
        if proxy.budget.exceeded:
            raise ExtractionError('extractor_output_limit', 'The source returned too much metadata traffic.')
        if not payload['video_versions']:
            raise ExtractionError('no_downloadable_formats',
                                  'This Threads post has no public downloadable video.')
        data = {
            'title': payload['title'],
            'uploader': payload['uploader'],
            'duration': payload['duration'],
            'formats': [version['raw'] for version in payload['video_versions']],
        }
        ffmpeg = find_ffmpeg()
        return normalize_metadata(data, ffmpeg_available=bool(ffmpeg), platform='threads',
                                  source='threads-public-page')
    finally:
        proxy.stop()


def _canonical_url(url):
    if platform_for(url) == 'youtube':
        return youtube_video_url(url)
    return url


def metadata(url, deadline, resolve_public, ytdlp_bin=None, platform=None):
    ytdlp_bin = ytdlp_bin or find_ytdlp()
    if not ytdlp_bin:
        raise ExtractionError('extractor_unavailable', 'Media extraction from web pages is not available because the yt-dlp extractor is not installed.')
    if threads_post_code(url):
        return _threads_metadata(url, deadline, resolve_public)
    url = _canonical_url(url)
    tempbase = tempfile.mkdtemp(prefix='sharesave-ytdlp-')
    tempdir = os.path.join(tempbase, 'work')
    homedir = os.path.join(tempbase, 'home')
    os.mkdir(tempdir)
    os.mkdir(homedir)
    proxy = LocalEgressProxy(resolve_public, deadline, PROXY_METADATA_BYTES)
    try:
        proxy_url = proxy.start()
        args = _base_command(ytdlp_bin, proxy_url, deadline, tempdir)
        args += ['--skip-download', '--dump-single-json', '--', url]
        env = _proxy_env(proxy_url)
        env.update({'HOME': homedir, 'TMPDIR': homedir})
        code, stdout, stderr = run_bounded(args, deadline, cwd=tempdir, env_extra=env)
        if proxy.budget.exceeded:
            raise ExtractionError('extractor_output_limit', 'The source returned too much metadata traffic.')
        if code != 0:
            original_stderr = stderr.decode('utf-8', 'replace')
            if _is_facebook_share_url(url) and time.monotonic() < deadline:
                canonical = _canonical_facebook_share_url(url, proxy_url, deadline)
                if canonical and time.monotonic() < deadline:
                    args = _base_command(ytdlp_bin, proxy_url, deadline, tempdir)
                    args += ['--skip-download', '--dump-single-json', '--', canonical]
                    code2, stdout2, stderr2 = run_bounded(args, deadline, cwd=tempdir, env_extra=env)
                    if proxy.budget.exceeded:
                        raise ExtractionError('extractor_output_limit', 'The source returned too much metadata traffic.')
                    if code2 == 0:
                        try:
                            data = json.loads(stdout2.decode('utf-8'))
                        except (ValueError, UnicodeDecodeError):
                            raise ExtractionError('extractor_invalid_response', 'The extractor returned an invalid metadata response.')
                        ffmpeg = find_ffmpeg()
                        return normalize_metadata(data, ffmpeg_available=bool(ffmpeg),
                                                 platform=platform or platform_for(url))
                    candidate_error = classify_extractor_error(stderr2.decode('utf-8', 'replace'))
                    if candidate_error.code not in ('unsupported_source', 'extraction_failed'):
                        raise candidate_error
            raise classify_extractor_error(original_stderr)
        try:
            data = json.loads(stdout.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            raise ExtractionError('extractor_invalid_response', 'The extractor returned an invalid metadata response.')
        ffmpeg = find_ffmpeg()
        return normalize_metadata(data, ffmpeg_available=bool(ffmpeg), platform=platform or platform_for(url))
    finally:
        proxy.stop()
        shutil.rmtree(tempbase, ignore_errors=True)


def _collect_download(tempdir):
    root = Path(tempdir)
    files = []
    for path in root.rglob('*'):
        if path.is_symlink():
            raise ExtractionError('unsupported_download', 'The extractor produced an unexpected symlink.')
        if path.is_file():
            try:
                path.resolve().relative_to(root.resolve())
            except ValueError:
                raise ExtractionError('unsupported_download', 'The extractor wrote outside its temporary directory.')
            files.append(path)
    if len(files) != 1:
        raise ExtractionError('unsupported_download', 'The extractor did not produce a single downloadable file.')
    path = files[0]
    ext = path.suffix.lower().lstrip('.')
    if ext not in EXTENSION_MIMES:
        raise ExtractionError('unsupported_container', 'The extracted media container is not supported.')
    size = path.stat().st_size
    if size <= 0:
        raise ExtractionError('extractor_invalid_response', 'The extractor produced an empty file.')
    if size > LIMIT_BYTES:
        raise ExtractionError('file_too_large', 'The media exceeds the 32 MiB limit.')
    return path, ext, size


def download(url, selector, deadline, resolve_public, platform=None, ytdlp_bin=None, ffmpeg_bin=None):
    if not is_safe_format_id(selector):
        raise ExtractionError('invalid_format', 'Choose one of the listed media formats.')
    ytdlp_bin = ytdlp_bin or find_ytdlp()
    if not ytdlp_bin:
        raise ExtractionError('extractor_unavailable', 'Media extraction from web pages is not available because the yt-dlp extractor is not installed.')
    ffmpeg_bin = ffmpeg_bin or find_ffmpeg()
    if '+' in selector and not ffmpeg_bin:
        raise ExtractionError('ffmpeg_required', 'Merged video and audio formats require FFmpeg on the server.')
    url = _canonical_url(url)
    tempbase = tempfile.mkdtemp(prefix='sharesave-media-')
    tempdir = os.path.join(tempbase, 'work')
    homedir = os.path.join(tempbase, 'home')
    os.mkdir(tempdir)
    os.mkdir(homedir)
    proxy = LocalEgressProxy(resolve_public, deadline, PROXY_DOWNLOAD_BYTES)
    try:
        proxy_url = proxy.start()
        download_url = url
        format_selector = selector
        threads_code = threads_post_code(url)
        if threads_code:
            payload = _threads_payload(url, proxy_url, deadline, threads_code, proxy.budget)
            if proxy.budget.exceeded:
                raise ExtractionError('extractor_output_limit', 'The source returned too much metadata traffic.')
            version = next((item for item in payload['video_versions']
                            if item['format_id'] == selector), None)
            if version is None:
                if not payload['video_versions']:
                    raise ExtractionError('no_downloadable_formats',
                                          'This Threads post has no public downloadable video.')
                raise ExtractionError('format_unavailable',
                                      'That format is no longer available. Inspect the link again.')
            download_url = version['url']
            format_selector = 'best'
        args = _base_command(ytdlp_bin, proxy_url, deadline, tempdir)
        args += ['--no-simulate', '--no-part', '--restrict-filenames',
                 '--max-filesize', str(LIMIT_BYTES), '--output', 'download.%(ext)s',
                 '--format', format_selector]
        if ffmpeg_bin:
            args += ['--ffmpeg-location', ffmpeg_bin]
        args += ['--', download_url]
        env = _proxy_env(proxy_url)
        env.update({'HOME': homedir, 'TMPDIR': homedir})
        code, stdout, stderr = run_bounded(args, deadline, cwd=tempdir, env_extra=env)
        if proxy.budget.exceeded:
            raise ExtractionError('file_too_large', 'The media exceeds the 32 MiB transfer limit.')
        if code != 0:
            text = stderr.decode('utf-8', 'replace')
            if 'max-filesize' in text.lower() or 'file is larger than' in text.lower():
                raise ExtractionError('file_too_large', 'The media exceeds the 32 MiB limit.')
            canonical = _canonical_facebook_share_url(url, proxy_url, deadline)
            if canonical and time.monotonic() < deadline:
                # Remove leftovers from the failed attempt before retrying once.
                for entry in os.listdir(tempdir):
                    target = os.path.join(tempdir, entry)
                    if os.path.isdir(target):
                        shutil.rmtree(target, ignore_errors=True)
                    else:
                        try:
                            os.remove(target)
                        except OSError:
                            pass
                code2, _stdout2, stderr2 = run_bounded(
                    args[:-1] + [canonical], deadline, cwd=tempdir, env_extra=env)
                if proxy.budget.exceeded:
                    raise ExtractionError('file_too_large', 'The media exceeds the 32 MiB transfer limit.')
                if code2 == 0:
                    code = 0
                else:
                    text2 = stderr2.decode('utf-8', 'replace')
                    if 'max-filesize' in text2.lower() or 'file is larger than' in text2.lower():
                        raise ExtractionError('file_too_large', 'The media exceeds the 32 MiB limit.')
                    candidate_error = classify_extractor_error(text2)
                    if candidate_error.code not in ('unsupported_source', 'extraction_failed'):
                        raise candidate_error
            if code != 0:
                raise classify_extractor_error(text)
        path, ext, size = _collect_download(tempdir)
        return {
            'path': str(path),
            'tempdir': tempbase,
            'ext': ext,
            'size': size,
            'mime': mime_for_ext(ext) or 'application/octet-stream',
            'name': safe_name(platform or platform_for(url), ext),
        }
    except Exception:
        shutil.rmtree(tempbase, ignore_errors=True)
        raise
    finally:
        proxy.stop()
