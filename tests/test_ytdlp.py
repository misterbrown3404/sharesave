import json
import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import resolver
import ytdlp


def make_script(directory, name, body):
    path = os.path.join(directory, name)
    with open(path, 'w') as handle:
        handle.write('#!' + sys.executable + '\n' + body)
    os.chmod(path, 0o755)
    return path


def json_script(directory, payload, name='yt-dlp'):
    body = 'import sys\nsys.stdout.write(' + repr(json.dumps(payload)) + ')\n'
    return make_script(directory, name, body)


def write_file_script(directory, files, name='yt-dlp', stderr='', code=0):
    lines = ['import os, sys']
    for filename, content in files.items():
        lines.append('open(os.path.join(os.getcwd(), %r), "wb").write(%r)' % (filename, content))
    if stderr:
        lines.append('sys.stderr.write(%r)' % stderr)
    lines.append('sys.exit(%d)' % code)
    return make_script(directory, name, '\n'.join(lines) + '\n')


class TemporaryDirectory(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)


class BudgetAndProxyTests(TemporaryDirectory):
    def request(self, proxy, raw):
        with socket.create_connection(('127.0.0.1', proxy.port), timeout=2) as client:
            client.sendall(raw)
            chunks = []
            while True:
                data = client.recv(4096)
                if not data:
                    break
                chunks.append(data)
            return b''.join(chunks)

    def test_traffic_budget(self):
        budget = ytdlp.TrafficBudget(5)
        budget.take(3)
        self.assertEqual(budget.used, 3)
        with self.assertRaises(ytdlp.BudgetExceeded):
            budget.take(3)
        self.assertTrue(budget.exceeded)
        self.assertEqual(budget.used, 3)

    def test_proxy_rejects_bad_requests(self):
        proxy = ytdlp.LocalEgressProxy(lambda host, deadline: '93.184.216.34', time.monotonic() + 5, 1024)
        proxy.start()
        self.addCleanup(proxy.stop)
        cases = [
            (b'GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n', b'405'),
            (b'CONNECT example.com:80 HTTP/1.1\r\nHost: example.com\r\n\r\n', b'403'),
            (b'CONNECT example.com:443 HTTP/1.1\r\nHost: example.com\r\n\r\n', b'403'),
            (b'CONNECT bad host:443 HTTP/1.1\r\nHost: bad host\r\n\r\n', b'405'),
            (b'CONNECT example.com HTTP/1.1\r\nHost: example.com\r\n\r\n', b'400'),
            (b'not a request\r\n\r\n', b'405'),
        ]
        private_resolver = lambda host, deadline: '127.0.0.1'
        proxy.resolve_public = private_resolver
        response = self.request(proxy, cases[2][0])
        self.assertIn(b'403', response.split(b'\r\n', 1)[0])
        proxy.resolve_public = lambda host, deadline: '93.184.216.34'
        for raw, expected in cases:
            if raw == cases[2][0]:
                continue
            with self.subTest(raw=raw[:20]):
                response = self.request(proxy, raw)
                self.assertIn(expected, response.split(b'\r\n', 1)[0])

    def test_proxy_relays_valid_connect_within_budget(self):
        server_side, proxy_side = socket.socketpair()
        self.addCleanup(server_side.close)
        proxy = ytdlp.LocalEgressProxy(lambda host, deadline: '93.184.216.34', time.monotonic() + 5, 1024)
        proxy.start()
        self.addCleanup(proxy.stop)
        proxy_side.settimeout(2)
        server_side.settimeout(2)
        with patch('ytdlp.socket.create_connection', return_value=proxy_side) as connect:
            client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            client.settimeout(2)
            self.addCleanup(client.close)
            client.connect(('127.0.0.1', proxy.port))
            client.sendall(b'CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n')
            header = b''
            while b'\r\n\r\n' not in header:
                header += client.recv(1024)
            self.assertIn(b'200 Connection Established', header)
            connect.assert_called_once()
            self.assertEqual(connect.call_args.args[0], ('93.184.216.34', 443))
            self.assertGreater(connect.call_args.kwargs['timeout'], 0)
            client.sendall(b'ping')
            self.assertEqual(server_side.recv(4), b'ping')
            server_side.sendall(b'pong')
            self.assertEqual(client.recv(4), b'pong')
            self.assertEqual(proxy.budget.used, 8)

    def test_proxy_blocks_budget_excess(self):
        server_side, proxy_side = socket.socketpair()
        self.addCleanup(server_side.close)
        proxy = ytdlp.LocalEgressProxy(lambda host, deadline: '93.184.216.34', time.monotonic() + 5, 5)
        proxy.start()
        self.addCleanup(proxy.stop)
        server_side.settimeout(0.3)
        with patch('ytdlp.socket.create_connection', return_value=proxy_side):
            client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            client.settimeout(2)
            self.addCleanup(client.close)
            client.connect(('127.0.0.1', proxy.port))
            client.sendall(b'CONNECT example.com:443 HTTP/1.1\r\nHost: example.com\r\n\r\n')
            header = b''
            while b'\r\n\r\n' not in header:
                header += client.recv(1024)
            self.assertIn(b'200 Connection Established', header)
            client.sendall(b'0123456789')
            for _ in range(50):
                if proxy.budget.exceeded:
                    break
                time.sleep(0.02)
            self.assertTrue(proxy.budget.exceeded)
            self.assertEqual(proxy.budget.used, 0)
            self.assertEqual(server_side.recv(16), b'')


class ProcessTests(TemporaryDirectory):
    def test_run_bounded_success_and_environment(self):
        script = make_script(self.temp.name, 'envdump', (
            'import json, os\n'
            'keys = ["HOME", "TMPDIR", "PYTHONDONTWRITEBYTECODE", "HTTPS_PROXY", "SHARESAVE_TEST_LEAK"]\n'
            'print(json.dumps({key: os.environ.get(key) for key in keys}))\n'
        ))
        with patch.dict(os.environ, {'SHARESAVE_TEST_LEAK': 'secret'}):
            code, stdout, stderr = ytdlp.run_bounded(
                [script], time.monotonic() + 5, cwd=self.temp.name,
                env_extra={'HTTPS_PROXY': 'http://127.0.0.1:1'})
        self.assertEqual(code, 0)
        self.assertEqual(stderr, b'')
        env = json.loads(stdout.decode())
        self.assertEqual(env['HOME'], self.temp.name)
        self.assertEqual(env['TMPDIR'], self.temp.name)
        self.assertEqual(env['PYTHONDONTWRITEBYTECODE'], '1')
        self.assertEqual(env['HTTPS_PROXY'], 'http://127.0.0.1:1')
        self.assertIsNone(env['SHARESAVE_TEST_LEAK'])

    def test_run_bounded_output_limits(self):
        stdout_script = make_script(self.temp.name, 'loud', 'import sys\nsys.stdout.write("x" * 4096)\n')
        stderr_script = make_script(self.temp.name, 'louderr', 'import sys\nsys.stderr.write("x" * 4096)\n')
        for script, kwargs in (
            (stdout_script, {'stdout_limit': 100, 'stderr_limit': 100}),
            (stderr_script, {'stdout_limit': 100, 'stderr_limit': 100}),
        ):
            with self.subTest(script=script):
                with self.assertRaises(resolver.ExtractionError) as ctx:
                    ytdlp.run_bounded([script], time.monotonic() + 5, cwd=self.temp.name, **kwargs)
                self.assertEqual(ctx.exception.code, 'extractor_output_limit')

    def test_run_bounded_timeout_kills_process_group(self):
        script = make_script(self.temp.name, 'sleepy', 'import time\ntime.sleep(10)\n')
        start = time.monotonic()
        with self.assertRaises(resolver.ExtractionError) as ctx:
            ytdlp.run_bounded([script], time.monotonic() + 0.3, cwd=self.temp.name)
        self.assertEqual(ctx.exception.code, 'timeout')
        self.assertEqual(ctx.exception.status, 504)
        self.assertLess(time.monotonic() - start, 4.0)

    def test_run_bounded_deadline_already_passed(self):
        with self.assertRaises(resolver.ExtractionError) as ctx:
            ytdlp.run_bounded(['/bin/true'], time.monotonic() - 1)
        self.assertEqual(ctx.exception.code, 'timeout')

    def test_base_command_hardening_and_proxy_env(self):
        args = ytdlp._base_command('/venv/bin/yt-dlp', 'http://127.0.0.1:9999', time.monotonic() + 20, '/work')
        for flag in ('--ignore-config', '--no-cookies', '--no-cookies-from-browser',
                     '--no-cache-dir', '--no-exec', '--no-playlist', '--no-continue',
                     '--no-plugin-dirs', '--no-config-locations'):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index('--proxy') + 1], 'http://127.0.0.1:9999')
        self.assertEqual(args[args.index('--paths') + 1], '/work')
        self.assertEqual(ytdlp._proxy_env('http://127.0.0.1:9999')['HTTPS_PROXY'], 'http://127.0.0.1:9999')
        self.assertEqual(ytdlp._proxy_env('http://127.0.0.1:9999')['NO_PROXY'], '')

    def test_find_binaries(self):
        script = make_script(self.temp.name, 'yt-dlp', 'pass\n')
        with patch.dict(os.environ, {'SHARESAVE_YTDLP_BIN': script}):
            self.assertEqual(ytdlp.find_ytdlp(), script)
        with patch.dict(os.environ, {'SHARESAVE_YTDLP_BIN': os.path.join(self.temp.name, 'missing')}):
            self.assertIsNone(ytdlp.find_ytdlp())
        with patch.dict(os.environ, {'SHARESAVE_FFMPEG': script}):
            self.assertEqual(ytdlp.find_ffmpeg(), script)
        with patch.dict(os.environ, {'SHARESAVE_FFMPEG': os.path.join(self.temp.name, 'missing')}):
            self.assertIsNone(ytdlp.find_ffmpeg())
        with patch.dict(os.environ, {'SHARESAVE_FFMPEG': ''}), patch.object(ytdlp.shutil, 'which', return_value=None):
            self.assertIsNone(ytdlp.find_ffmpeg())


class DownloadCollectionTests(TemporaryDirectory):
    def collect(self, files):
        for name, content in files.items():
            path = Path(self.temp.name) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        return ytdlp._collect_download(self.temp.name)

    def test_single_file(self):
        path, ext, size = self.collect({'work/download.MP4': b'abc'})
        self.assertEqual(Path(path).name, 'download.MP4')
        self.assertEqual(ext, 'mp4')
        self.assertEqual(size, 3)

    def test_rejects_unsafe_layouts(self):
        cases = [
            ({}, 'unsupported_download'),
            ({'work/a.mp4': b'a', 'work/b.mp4': b'b'}, 'unsupported_download'),
            ({'work/a.exe': b'abc'}, 'unsupported_container'),
            ({'work/a.mp4': b''}, 'extractor_invalid_response'),
        ]
        for files, code in cases:
            with self.subTest(files=list(files)):
                directory = tempfile.TemporaryDirectory()
                self.addCleanup(directory.cleanup)
                for name, content in files.items():
                    path = Path(directory.name) / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
                with self.assertRaises(resolver.ExtractionError) as ctx:
                    ytdlp._collect_download(directory.name)
                self.assertEqual(ctx.exception.code, code)

    def test_rejects_symlink(self):
        target = Path(self.temp.name) / 'target.mp4'
        target.write_bytes(b'abc')
        work = Path(self.temp.name) / 'work'
        work.mkdir()
        (work / 'link.mp4').symlink_to(target)
        with self.assertRaises(resolver.ExtractionError) as ctx:
            ytdlp._collect_download(work)
        self.assertEqual(ctx.exception.code, 'unsupported_download')

    def test_rejects_oversized_file(self):
        work = Path(self.temp.name) / 'work'
        work.mkdir()
        (work / 'big.mp4').write_bytes(b'abcd')
        with patch.object(ytdlp, 'LIMIT_BYTES', 3):
            with self.assertRaises(resolver.ExtractionError) as ctx:
                ytdlp._collect_download(work)
        self.assertEqual(ctx.exception.code, 'file_too_large')


class MetadataTests(TemporaryDirectory):
    def metadata_payload(self):
        return {
            'title': 'A clip',
            'uploader': 'Someone',
            'duration': 30,
            'formats': [
                {'format_id': 'hd', 'ext': 'mp4', 'url': 'https://cdn.example.com/hd',
                 'protocol': 'https', 'vcodec': None, 'acodec': None, 'quality': -2},
                {'format_id': 'sd', 'ext': 'mp4', 'url': 'https://cdn.example.com/sd',
                 'protocol': 'https', 'vcodec': None, 'acodec': None, 'quality': -3},
                {'format_id': 'audio', 'ext': 'm4a', 'url': 'https://cdn.example.com/a',
                 'protocol': 'https', 'vcodec': 'none', 'acodec': 'mp4a', 'abr': 64},
            ],
        }

    def test_metadata_success(self):
        script = json_script(self.temp.name, self.metadata_payload())
        with patch.object(ytdlp, 'find_ffmpeg', return_value=None), \
                patch.object(ytdlp, 'find_ytdlp', return_value=script):
            result = ytdlp.metadata('https://www.facebook.com/share/v/abc/', time.monotonic() + 5,
                                    lambda host, deadline: '93.184.216.34')
        self.assertEqual(result['platform'], 'facebook')
        self.assertEqual(result['selected'], 'hd')
        self.assertFalse(result['ffmpeg'])
        self.assertEqual([item['id'] for item in result['formats']], ['hd', 'sd', 'audio'])
        self.assertFalse(os.path.exists(os.path.join(self.temp.name, '__pycache__')))

    def test_metadata_errors_are_mapped(self):
        cases = [
            ('import sys\nsys.stderr.write("ERROR: DRM protected stream")\nsys.exit(1)\n', 'drm_protected', 422),
            ('import sys\nsys.stderr.write("ERROR: login required")\nsys.exit(1)\n', 'auth_required', 422),
            ('import sys\nsys.stderr.write("ERROR: HTTP Error 429")\nsys.exit(1)\n', 'rate_limited', 503),
            ('import sys\nsys.stdout.write("not json")\n', 'extractor_invalid_response', 422),
            ('import sys\nsys.stdout.write("[]")\n', 'extraction_failed', 502),
            ('import sys\nsys.exit(1)\n', 'extraction_failed', 422),
        ]
        for body, code, status in cases:
            with self.subTest(code=code):
                script = make_script(self.temp.name, 'yt-dlp-' + code, body)
                with patch.object(ytdlp, 'find_ffmpeg', return_value=None):
                    with self.assertRaises(resolver.ExtractionError) as ctx:
                        ytdlp.metadata('https://example.com/video', time.monotonic() + 5,
                                       lambda host, deadline: '93.184.216.34', ytdlp_bin=script)
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual(ctx.exception.status, status)

    def test_metadata_timeout(self):
        script = make_script(self.temp.name, 'slow', 'import time\ntime.sleep(10)\n')
        start = time.monotonic()
        with self.assertRaises(resolver.ExtractionError) as ctx:
            ytdlp.metadata('https://example.com/video', time.monotonic() + 0.3,
                           lambda host, deadline: '93.184.216.34', ytdlp_bin=script)
        self.assertEqual(ctx.exception.code, 'timeout')
        self.assertLess(time.monotonic() - start, 4.0)

    def test_metadata_cleans_tempdir(self):
        script = json_script(self.temp.name, self.metadata_payload())
        created = []
        original = ytdlp.tempfile.mkdtemp
        def capture(*args, **kwargs):
            path = original(*args, **kwargs)
            created.append(path)
            return path
        with patch.object(ytdlp.tempfile, 'mkdtemp', side_effect=capture), \
                patch.object(ytdlp, 'find_ffmpeg', return_value=None):
            ytdlp.metadata('https://example.com/video', time.monotonic() + 5,
                           lambda host, deadline: '93.184.216.34', ytdlp_bin=script)
        self.assertEqual(len(created), 1)
        self.assertFalse(os.path.exists(created[0]))


class FacebookShareTests(TemporaryDirectory):
    def payload(self):
        return {
            'title': 'A Facebook clip',
            'uploader': 'Someone',
            'duration': 12,
            'formats': [{
                'format_id': 'hd', 'ext': 'mp4', 'url': 'https://cdn.example.com/hd',
                'protocol': 'https', 'vcodec': None, 'acodec': None, 'quality': -2,
            }],
        }

    def test_identifies_only_facebook_share_video_urls(self):
        for url in (
            'https://www.facebook.com/share/v/abc/',
            'https://web.facebook.com/share/r/abc/?mibextid=wwXIfr',
            'https://m.facebook.com/share/v/abc',
        ):
            with self.subTest(url=url):
                self.assertTrue(ytdlp._is_facebook_share_url(url))
        for url in (
            'http://www.facebook.com/share/v/abc/',
            'https://www.facebook.com/reel/123/',
            'https://www.facebook.com/share/p/abc/',
            'https://www.facebook.com/share/v/abc/extra',
            'https://notfacebook.com/share/v/abc/',
            'https://user:pass@www.facebook.com/share/v/abc/',
            'https://www.facebook.com:8443/share/v/abc/',
            'https://www.facebook.com/share/v/abc/#fragment',
        ):
            with self.subTest(url=url):
                self.assertFalse(ytdlp._is_facebook_share_url(url))

    def test_extracts_canonical_metadata_with_entities_and_attribute_order(self):
        body = (
            '<META CONTENT="https://www.facebook.com/Mattybnks/posts/x/1/?a=1&amp;b=2" '
            'PROPERTY="og:url">'
        )
        self.assertEqual(
            ytdlp._facebook_share_canonical(body),
            'https://www.facebook.com/Mattybnks/posts/x/1/?a=1&b=2',
        )
        body = '<link href="https://web.facebook.com/reel/123/" rel="canonical">'
        self.assertEqual(ytdlp._facebook_share_canonical(body), 'https://web.facebook.com/reel/123/')

    def test_rejects_unsafe_or_unsupported_canonical_targets(self):
        bodies = (
            '<meta property="og:url" content="https://evil.example/posts/x/1/">',
            '<meta property="og:url" content="http://www.facebook.com/posts/x/1/">',
            '<meta property="og:url" content="https://user:pass@www.facebook.com/posts/x/1/">',
            '<meta property="og:url" content="https://www.facebook.com:8443/posts/x/1/">',
            '<meta property="og:url" content="https://www.facebook.com/login/?next=x">',
            '<meta property="og:url" content="https://www.facebook.com/share/v/abc/">',
            '<meta property="og:url" content="https://www.facebook.com/Mattybnks/posts/">',
            '<meta property="og:url" content="https://www.facebook.com/Mattybnks/posts/x/1/#frag">',
            '<meta property="og:url" content="https://www.facebook.com/Mattybnks/posts/x/'
            + ('a' * 2100) + '/">',
            '<meta property="og:url" content="">',
        )
        for body in bodies:
            with self.subTest(body=body[:100]):
                self.assertIsNone(ytdlp._facebook_share_canonical(body))

    def test_fallback_uses_canonical_post_page(self):
        payload = json.dumps(self.payload())
        script = make_script(self.temp.name, 'yt-dlp-share', (
            'import sys\n'
            'url = sys.argv[-1]\n'
            'if "/posts/" not in url:\n'
            '    sys.stderr.write("ERROR: Unsupported URL")\n'
            '    sys.exit(1)\n'
            'sys.stdout.write(' + repr(payload) + ')\n'
        ))
        page = '<meta property="og:url" content="https://www.facebook.com/Mattybnks/posts/x/1/">'
        with patch.object(ytdlp, 'find_ffmpeg', return_value=None), \
                patch.object(ytdlp, '_fetch_facebook_share_page', return_value=page) as fetch:
            result = ytdlp.metadata(
                'https://www.facebook.com/share/v/abc/', time.monotonic() + 5,
                lambda host, deadline: '93.184.216.34', ytdlp_bin=script)
        self.assertEqual(result['platform'], 'facebook')
        self.assertEqual([item['id'] for item in result['formats']], ['hd'])
        self.assertEqual(fetch.call_count, 1)

    def test_fallback_keeps_original_error_without_canonical_metadata(self):
        script = make_script(self.temp.name, 'yt-dlp-share-fail', (
            'import sys\nsys.stderr.write("ERROR: Unsupported URL")\nsys.exit(1)\n'
        ))
        with patch.object(ytdlp, '_fetch_facebook_share_page', return_value='<html>login</html>'):
            with self.assertRaises(resolver.ExtractionError) as ctx:
                ytdlp.metadata(
                    'https://www.facebook.com/share/v/abc/', time.monotonic() + 5,
                    lambda host, deadline: '93.184.216.34', ytdlp_bin=script)
        self.assertEqual(ctx.exception.code, 'unsupported_source')

    def test_fallback_does_not_run_for_non_share_urls(self):
        script = make_script(self.temp.name, 'yt-dlp-plain-fail', (
            'import sys\nsys.stderr.write("ERROR: Unsupported URL")\nsys.exit(1)\n'
        ))
        with patch.object(ytdlp, '_fetch_facebook_share_page', side_effect=AssertionError('unexpected fetch')):
            with self.assertRaises(resolver.ExtractionError) as ctx:
                ytdlp.metadata(
                    'https://example.com/video', time.monotonic() + 5,
                    lambda host, deadline: '93.184.216.34', ytdlp_bin=script)
        self.assertEqual(ctx.exception.code, 'unsupported_source')


class DownloadTests(TemporaryDirectory):
    def test_download_success(self):
        script = write_file_script(self.temp.name, {'download.mp4': b'media-bytes'})
        created = []
        original = ytdlp.tempfile.mkdtemp
        def capture(*args, **kwargs):
            path = original(*args, **kwargs)
            created.append(path)
            return path
        with patch.object(ytdlp.tempfile, 'mkdtemp', side_effect=capture), \
                patch.object(ytdlp, 'find_ffmpeg', return_value=None):
            item = ytdlp.download('https://example.com/video', 'hd', time.monotonic() + 5,
                                  lambda host, deadline: '93.184.216.34', ytdlp_bin=script)
        self.addCleanup(lambda: os.path.exists(item['tempdir']) and __import__('shutil').rmtree(item['tempdir'], ignore_errors=True))
        self.assertEqual(item['size'], len(b'media-bytes'))
        self.assertEqual(item['ext'], 'mp4')
        self.assertEqual(item['mime'], 'video/mp4')
        self.assertEqual(item['name'], 'sharesave-generic.mp4')
        self.assertEqual(item['tempdir'], created[0])
        self.assertEqual(Path(item['path']).read_bytes(), b'media-bytes')

    def test_download_facebook_share_link_uses_canonical_post(self):
        script = make_script(self.temp.name, 'yt-dlp-share-download', (
            'import sys\n'
            'url = sys.argv[-1]\n'
            'if "/posts/" not in url:\n'
            '    open("download.mp4", "wb").write(b"partial")\n'
            '    sys.stderr.write("ERROR: Unsupported URL")\n'
            '    sys.exit(1)\n'
            'open("download.mp4", "wb").write(b"media-bytes")\n'
        ))
        page = '<meta property="og:url" content="https://www.facebook.com/Mattybnks/posts/x/1/">'
        with patch.object(ytdlp, '_fetch_facebook_share_page', return_value=page) as fetch, \
                patch.object(ytdlp, 'find_ffmpeg', return_value=None):
            item = ytdlp.download(
                'https://www.facebook.com/share/v/abc/', 'hd', time.monotonic() + 15,
                lambda host, deadline: '93.184.216.34', ytdlp_bin=script)
        self.addCleanup(lambda: os.path.exists(item['tempdir']) and __import__('shutil').rmtree(item['tempdir'], ignore_errors=True))
        self.assertEqual(item['size'], len(b'media-bytes'))
        self.assertEqual(item['name'], 'sharesave-facebook.mp4')
        self.assertEqual(Path(item['path']).read_bytes(), b'media-bytes')
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(fetch.call_args[0][0], 'https://www.facebook.com/share/v/abc/')

    def test_download_facebook_share_without_canonical_stays_failed(self):
        script = make_script(self.temp.name, 'yt-dlp-share-download-fail', (
            'import sys\nsys.stderr.write("ERROR: Unsupported URL")\nsys.exit(1)\n'
        ))
        with patch.object(ytdlp, '_fetch_facebook_share_page', return_value='<html>login</html>'), \
                patch.object(ytdlp, 'find_ffmpeg', return_value=None):
            with self.assertRaises(resolver.ExtractionError) as ctx:
                ytdlp.download(
                    'https://www.facebook.com/share/r/abc/', 'hd', time.monotonic() + 5,
                    lambda host, deadline: '93.184.216.34', ytdlp_bin=script)
        self.assertEqual(ctx.exception.code, 'unsupported_source')

    def test_download_requires_ffmpeg_for_merge_selector(self):
        called = []
        script = make_script(self.temp.name, 'yt-dlp', 'open("called", "w").write("x")\n')
        with patch.object(ytdlp, 'find_ffmpeg', return_value=None):
            with self.assertRaises(resolver.ExtractionError) as ctx:
                ytdlp.download('https://example.com/video', '137+140', time.monotonic() + 5,
                               lambda host, deadline: '93.184.216.34', ytdlp_bin=script)
        self.assertEqual(ctx.exception.code, 'ffmpeg_required')
        self.assertFalse(os.path.exists(os.path.join(self.temp.name, 'called')))

    def test_download_accepts_merge_selector_with_ffmpeg(self):
        script = write_file_script(self.temp.name, {'download.mp4': b'merged'})
        item = ytdlp.download('https://example.com/video', '137+140', time.monotonic() + 5,
                              lambda host, deadline: '93.184.216.34', ytdlp_bin=script,
                              ffmpeg_bin='/usr/bin/ffmpeg')
        self.addCleanup(lambda: __import__('shutil').rmtree(item['tempdir'], ignore_errors=True))
        self.assertEqual(item['size'], 6)

    def test_download_rejects_unsafe_selector(self):
        for selector in ('best video', 'a+b+c', '', 'a/b'):
            with self.subTest(selector=selector):
                with self.assertRaises(resolver.ExtractionError) as ctx:
                    ytdlp.download('https://example.com/video', selector, time.monotonic() + 5,
                                   lambda host, deadline: '93.184.216.34', ytdlp_bin='/bin/true')
                self.assertEqual(ctx.exception.code, 'invalid_format')

    def test_download_failures_clean_tempdir(self):
        cases = [
            ({'download.mp4': b'a', 'download.m4a': b'b'}, '', 0, 'unsupported_download'),
            ({}, '', 0, 'unsupported_download'),
            ({}, 'ERROR: File is larger than max-filesize', 1, 'file_too_large'),
            ({}, 'ERROR: Requested format is not available', 1, 'format_unavailable'),
            ({}, 'ERROR: ffmpeg not found', 1, 'ffmpeg_required'),
        ]
        for index, (files, stderr, code, expected) in enumerate(cases):
            with self.subTest(expected=expected, index=index):
                script = write_file_script(self.temp.name, files, name='yt-dlp-%d' % index,
                                           stderr=stderr, code=code)
                created = []
                original = ytdlp.tempfile.mkdtemp
                def capture(*args, **kwargs):
                    path = original(*args, **kwargs)
                    created.append(path)
                    return path
                with patch.object(ytdlp.tempfile, 'mkdtemp', side_effect=capture), \
                        patch.object(ytdlp, 'find_ffmpeg', return_value=None):
                    with self.assertRaises(resolver.ExtractionError) as ctx:
                        ytdlp.download('https://example.com/video', 'hd', time.monotonic() + 5,
                                       lambda host, deadline: '93.184.216.34', ytdlp_bin=script)
                self.assertEqual(ctx.exception.code, expected)
                self.assertEqual(len(created), 1)
                self.assertFalse(os.path.exists(created[0]))


if __name__ == '__main__':
    unittest.main()
