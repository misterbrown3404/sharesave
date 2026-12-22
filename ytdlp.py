"""Bounded yt-dlp and FFmpeg process integration with SSRF-guarded egress.

yt-dlp is used for metadata extraction and, after an explicit format choice,
download into a private temporary directory. Every extractor/downloader
connection must pass through LocalEgressProxy, which accepts only HTTPS
CONNECT to port 443 after resolving and validating public destination IPs.
No cookies, credentials, browser profiles, external configs or plugins are
loaded. FFmpeg is optional and only used for local merging/remuxing.
"""
import html
import ipaddress
import json
import os
import re
import ssl
import urllib.error
import urllib.request
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from resolver import (EXTENSION_MIMES, LIMIT_BYTES, ExtractionError, FORMAT_ID_RE,
                      classify_extractor_error, is_safe_format_id, mime_for_ext,
                      normalize_metadata, platform_for, safe_name)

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



def _diag_facebook_mobile_canonical(url, proxy_url, deadline):
    # Temporary diagnostic only: fetch public share page with a mobile Safari UA.
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or '').lower().rstrip('.')
        if not (host == 'facebook.com' or host.endswith('.facebook.com')) or not parsed.path.startswith('/share/'):
            return None
        ua = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) '
              'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1')
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({'https': proxy_url}),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        req = urllib.request.Request(url, headers={
            'User-Agent': ua,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-us,en;q=0.5',
        })
        left = max(1.0, min(10.0, deadline - time.monotonic()))
        with opener.open(req, timeout=left) as response:
            status = response.status
            final_host = (urlsplit(response.geturl()).hostname or '').lower().rstrip('.')
            content_type = (response.headers.get('Content-Type') or '').split(';')[0].strip().lower()
            body = response.read(131073)
        print('facebook_share_probe status=' + str(status) + ' host=' + final_host +
              ' type=' + content_type + ' bytes=' + str(len(body)), file=sys.stderr, flush=True)
        if status != 200 or content_type != 'text/html' or len(body) > 131072:
            return None
        text = body.decode('utf-8', 'replace')
        candidates = []
        for tag in re.findall(r'<meta\b[^>]*>', text, re.I):
            if re.search(r'(?:property|name)=["\']og:url["\']', tag, re.I):
                m = re.search(r'content=["\']([^"\']+)', tag, re.I)
                if m:
                    candidates.append(m.group(1))
        for tag in re.findall(r'<link\b[^>]*>', text, re.I):
            if re.search(r'rel=["\']canonical["\']', tag, re.I):
                m = re.search(r'href=["\']([^"\']+)', tag, re.I)
                if m:
                    candidates.append(m.group(1))
        for raw_candidate in candidates:
            try:
                cand = html.unescape(raw_candidate).strip()
                cu = urlsplit(cand)
                chost = (cu.hostname or '').lower().rstrip('.')
                if (cu.scheme != 'https' or not (chost == 'facebook.com' or chost.endswith('.facebook.com'))
                        or cu.username or cu.password or cu.port not in (None, 443) or cu.fragment
                        or len(cand) > 2048):
                    continue
                parts = [x for x in cu.path.split('/') if x]
                category = 'other'
                if len(parts) >= 2 and parts[1] in ('posts', 'videos'):
                    category = parts[1]
                elif parts and parts[0] in ('reel', 'watch', 'share'):
                    category = parts[0]
                elif parts and parts[0] in ('video.php', 'permalink.php', 'story.php'):
                    category = 'php'
                if category in ('other', 'share'):
                    continue
                print('facebook_share_candidate category=' + category + ' host=' + chost,
                      file=sys.stderr, flush=True)
                return cand
            except Exception:
                continue
    except Exception as error:
        print('facebook_share_probe_error=' + type(error).__name__, file=sys.stderr, flush=True)
    return None

def metadata(url, deadline, resolve_public, ytdlp_bin=None, platform=None):
    ytdlp_bin = ytdlp_bin or find_ytdlp()
    if not ytdlp_bin:
        raise ExtractionError('extractor_unavailable', 'Media extraction from web pages is not available because the yt-dlp extractor is not installed.')
    tempbase = tempfile.mkdtemp(prefix='sharesave-ytdlp-')
    tempdir = os.path.join(tempbase, 'work')
    homedir = os.path.join(tempbase, 'home')
    os.mkdir(tempdir)
    os.mkdir(homedir)
    proxy = LocalEgressProxy(resolve_public, deadline, PROXY_METADATA_BYTES)
    try:
        proxy_url = proxy.start()
        args = _base_command(ytdlp_bin, proxy_url, deadline, tempdir)
        args += ['--verbose', '--skip-download', '--dump-single-json', '--', url]
        env = _proxy_env(proxy_url)
        env.update({'HOME': homedir, 'TMPDIR': homedir})
        code, stdout, stderr = run_bounded(args, deadline, cwd=tempdir, env_extra=env)
        if proxy.budget.exceeded:
            raise ExtractionError('extractor_output_limit', 'The source returned too much metadata traffic.')
        if code != 0:
            try:
                candidate = _diag_facebook_mobile_canonical(url, proxy_url, deadline)
            except Exception as error:
                candidate = None
                print('facebook_share_fallback_error=' + type(error).__name__, file=sys.stderr, flush=True)
            if candidate:
                try:
                    args2 = _base_command(ytdlp_bin, proxy_url, deadline, tempdir)
                    args2 += ['--skip-download', '--dump-single-json', '--', candidate]
                    code2, stdout2, stderr2 = run_bounded(args2, deadline, cwd=tempdir, env_extra=env)
                    print('facebook_share_candidate_extract code=' + str(code2), file=sys.stderr, flush=True)
                    if code2 == 0 and not proxy.budget.exceeded:
                        data2 = json.loads(stdout2.decode('utf-8'))
                        ffmpeg = find_ffmpeg()
                        return normalize_metadata(data2, ffmpeg_available=bool(ffmpeg),
                                                 platform=platform or platform_for(url))
                except Exception as error:
                    print('facebook_share_candidate_error=' + type(error).__name__, file=sys.stderr, flush=True)
            raw = stderr.decode('utf-8', 'replace')
            def safe_redirect(line):
                if 'Following redirect to ' not in line:
                    return line
                try:
                    target = line.split('Following redirect to ', 1)[1].strip()
                    parsed = urlsplit(target)
                    parts = [x for x in parsed.path.split('/') if x]
                    first = parts[0] if parts else ''
                    if first not in ('login', 'share', 'reel', 'watch', 'videos', 'video', 'plugins', 'privacy', 'cookie', 'flx'):
                        first = '<segment>'
                    keys = [x.split('=', 1)[0] for x in parsed.query.split('&') if x]
                    safe_keys = ','.join(dict.fromkeys(keys))[:120]
                    return (line.split('Following redirect to ', 1)[0] + 'Following redirect to ' +
                            (parsed.hostname or '') + '/' + first + ('/...' if len(parts) > 1 else '') +
                            ('?[' + safe_keys + ']' if safe_keys else ''))
                except Exception:
                    return 'Following redirect to <url>'
            lines = []
            for line in raw.splitlines():
                if 'Following redirect to ' in line:
                    lines.append(safe_redirect(line))
                else:
                    lines.append(re.sub(r'https?://\S+', '<url>', line))
            detail = re.sub(r'\s+', ' ', ' | '.join(lines)).strip()[:5000]
            try:
                version = subprocess.run([ytdlp_bin, '--version'], stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, timeout=5).stdout.decode().strip()
            except Exception:
                version = 'unknown'
            print('extractor_version=' + version + ' detail=' + detail, file=sys.stderr, flush=True)
            raise classify_extractor_error(raw)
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
    tempbase = tempfile.mkdtemp(prefix='sharesave-media-')
    tempdir = os.path.join(tempbase, 'work')
    homedir = os.path.join(tempbase, 'home')
    os.mkdir(tempdir)
    os.mkdir(homedir)
    proxy = LocalEgressProxy(resolve_public, deadline, PROXY_DOWNLOAD_BYTES)
    try:
        proxy_url = proxy.start()
        args = _base_command(ytdlp_bin, proxy_url, deadline, tempdir)
        args += ['--no-simulate', '--no-part', '--restrict-filenames',
                 '--max-filesize', str(LIMIT_BYTES), '--output', 'download.%(ext)s',
                 '--format', selector]
        if ffmpeg_bin:
            args += ['--ffmpeg-location', ffmpeg_bin]
        args += ['--', url]
        env = _proxy_env(proxy_url)
        env.update({'HOME': homedir, 'TMPDIR': homedir})
        code, stdout, stderr = run_bounded(args, deadline, cwd=tempdir, env_extra=env)
        if proxy.budget.exceeded:
            raise ExtractionError('file_too_large', 'The media exceeds the 32 MiB transfer limit.')
        if code != 0:
            text = stderr.decode('utf-8', 'replace')
            if 'max-filesize' in text.lower() or 'file is larger than' in text.lower():
                raise ExtractionError('file_too_large', 'The media exceeds the 32 MiB limit.')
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
