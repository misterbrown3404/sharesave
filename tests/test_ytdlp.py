import html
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
        for forbidden in ('--cookies', '--cookies-from-browser', '--extractor-args',
                          '--impersonate', '--user-agent', '--referer', '--add-header'):
            self.assertNotIn(forbidden, args)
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

    def test_youtube_metadata_uses_canonical_url_and_sanitized_thumbnail(self):
        record = os.path.join(self.temp.name, 'youtube-args.json')
        payload = {
            'title': 'A public Short',
            'uploader': 'Example Channel',
            'duration': 42,
            'thumbnail': 'https://i.ytimg.com/vi/mFNnA20hBc4/hqdefault.jpg',
            'thumbnails': [
                {'url': 'https://evil.example/thumb.jpg', 'width': 1280},
                {'url': 'https://i.ytimg.com/vi/mFNnA20hBc4/hqtrue.jpg', 'width': 1280},
                {'url': 'https://i.ytimg.com/vi/mFNnA20hBc4/hqdefault.jpg', 'width': 480},
            ],
            'formats': [
                {'format_id': '18', 'ext': 'mp4', 'url': 'https://rr1.googlevideo.com/v18',
                 'protocol': 'https', 'vcodec': 'avc1', 'acodec': 'mp4a',
                 'width': 640, 'height': 360, 'filesize': 1_000_000},
            ],
        }
        script = make_script(self.temp.name, 'yt-dlp-youtube', (
            'import json, sys\n'
            'open(' + repr(record) + ', "w").write(json.dumps(sys.argv))\n'
            'sys.stdout.write(' + repr(json.dumps(payload)) + ')\n'
        ))
        with patch.object(ytdlp, 'find_ffmpeg', return_value=None):
            result = ytdlp.metadata(
                'https://youtube.com/shorts/mFNnA20hBc4?si=tracking', time.monotonic() + 5,
                lambda host, deadline: '93.184.216.34', ytdlp_bin=script)
        self.assertEqual(result['platform'], 'youtube')
        self.assertEqual(result['platform_label'], 'YouTube')
        self.assertEqual(result['title'], 'A public Short')
        self.assertEqual(result['uploader'], 'Example Channel')
        self.assertEqual(result['duration'], 42)
        self.assertEqual(result['thumbnail'], 'https://i.ytimg.com/vi/mFNnA20hBc4/hqtrue.jpg')
        self.assertEqual([item['id'] for item in result['formats']], ['18'])
        args = json.loads(Path(record).read_text())
        self.assertEqual(args[-1], 'https://www.youtube.com/watch?v=mFNnA20hBc4')
        for forbidden in ('--cookies', '--cookies-from-browser', '--extractor-args',
                          '--impersonate', '--user-agent', '--referer'):
            self.assertNotIn(forbidden, args)

    def test_youtube_bot_check_is_reported_without_bypass(self):
        script = make_script(self.temp.name, 'yt-dlp-youtube-blocked', (
            'import sys\n'
            'sys.stderr.write("ERROR: Sign in to confirm you\\u2019re not a bot. '
            'Use --cookies-from-browser or --cookies for the authentication.")\n'
            'sys.exit(1)\n'
        ))
        with patch.object(ytdlp, 'find_ffmpeg', return_value=None):
            with self.assertRaises(resolver.ExtractionError) as ctx:
                ytdlp.metadata(
                    'https://www.youtube.com/watch?v=mFNnA20hBc4', time.monotonic() + 5,
                    lambda host, deadline: '93.184.216.34', ytdlp_bin=script)
        self.assertEqual(ctx.exception.code, 'platform_blocked')
        self.assertEqual(ctx.exception.status, 422)
        self.assertIn('blocking', ctx.exception.message)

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


def threads_page(code, versions=None, caption='A Threads clip', username='alice',
                 full_name='Alice', media_type=2, extra_posts=(), malformed=False):
    post = {
        'code': code,
        'media_type': media_type,
        'user': {'username': username, 'full_name': full_name},
        'caption': {'text': caption},
    }
    if versions is not None:
        post['video_versions'] = versions
    if media_type == 1:
        post['image_versions2'] = {'candidates': [{'url': 'https://cdn.example.com/photo.jpg'}]}
    posts = list(extra_posts) + [post]
    payload = {'require': [['ScheduledServerJS', 'handle', None, [{
        '__bbox': {'require': [['x', None, None, [{
            '__bbox': {'result': {'data': {'media': posts}}},
        }]]]},
    }]]]}
    scripts = ''
    if malformed:
        scripts += '<script type="application/json">{"broken": </script>'
    scripts += '<script type="application/json" data-sjs>' + json.dumps(payload) + '</script>'
    return (
        '<html><head><meta property="og:description" content="OG description text"></head>'
        '<body>' + scripts + '</body></html>'
    )


def threads_versions(specs):
    return [
        {'type': kind, 'url': url, 'width': width, 'height': height}
        for kind, url, width, height in specs
    ]


def threads_embed_page(url='https://cdn.example.com/embed.mp4?token=z',
                       caption='Embed caption', username='alice'):
    return (
        '<html><body>'
        '<div class="NameContainer"><div class="AuthorIdentity">'
        '<a class="HeaderLink"><span>' + html.escape(username) + '</span></a>'
        '</div></div>'
        '<span class="BodyTextContainer"><span>' + html.escape(caption) + '</span></span>'
        '<video controls="1"><source src="' + html.escape(url) + '"></video>'
        '</body></html>'
    )


class ThreadsPostTests(TemporaryDirectory):
    def page(self):
        return threads_page('DQNCKbZjq-v', threads_versions([
            (101, 'https://cdn.example.com/v101.mp4?token=a', 720, 1280),
            (102, 'https://cdn.example.com/v102.mp4?token=b', 720, 1280),
            (103, 'https://cdn.example.com/v103.mp4?token=c', 720, 1280),
        ]))

    def test_fetch_url_strips_query_and_trailing_slash(self):
        self.assertEqual(
            ytdlp._threads_post_fetch_url(
                'https://www.threads.net/@user/post/abc/?xmt=1&foo=2'),
            'https://www.threads.net/@user/post/abc')
        self.assertEqual(
            ytdlp._threads_post_fetch_url(
                'https://www.threads.com/@user/post/abc/media'),
            'https://www.threads.com/@user/post/abc')
        self.assertEqual(
            ytdlp._threads_post_embed_url(
                'https://www.threads.com/@user/post/abc/media?xmt=1'),
            'https://www.threads.com/@user/post/abc/embed')

    def test_parser_finds_matching_post_and_ignores_other_posts(self):
        other = {
            'code': 'other-code',
            'media_type': 2,
            'video_versions': [{'type': 101, 'url': 'https://cdn.example.com/other.mp4',
                                'width': 640, 'height': 360}],
        }
        body = threads_page('DQNCKbZjq-v', threads_versions([
            (101, 'https://cdn.example.com/v101.mp4', 720, 1280),
        ]), extra_posts=[other], malformed=True)
        payload = ytdlp._threads_post_payload(body, 'DQNCKbZjq-v')
        self.assertEqual([item['format_id'] for item in payload['video_versions']], ['v101'])
        self.assertEqual(payload['video_versions'][0]['url'], 'https://cdn.example.com/v101.mp4')
        self.assertEqual(payload['title'], 'A Threads clip')
        self.assertEqual(payload['uploader'], 'Alice')

    def test_parser_filters_unsafe_urls_and_duplicate_types(self):
        body = threads_page('DQNCKbZjq-v', [
            {'type': 101, 'url': 'http://cdn.example.com/a.mp4', 'width': 720, 'height': 1280},
            {'type': 102, 'url': 'https://127.0.0.1/a.mp4', 'width': 720, 'height': 1280},
            {'type': 103, 'url': 'https://cdn.example.com/a.mp4', 'width': 720, 'height': 1280},
            {'type': 103, 'url': 'https://cdn.example.com/b.mp4', 'width': 720, 'height': 1280},
            {'type': 104, 'url': 'https://user:pass@cdn.example.com/c.mp4'},
            {'type': 105, 'url': 'https://cdn.example.com/d.mp4', 'width': 0, 'height': 99999},
        ])
        payload = ytdlp._threads_post_payload(body, 'DQNCKbZjq-v')
        self.assertEqual([item['format_id'] for item in payload['video_versions']],
                         ['v103', 'v105'])
        self.assertIsNone(payload['video_versions'][1]['raw']['width'])
        self.assertIsNone(payload['video_versions'][1]['raw']['height'])

    def test_parser_falls_back_to_og_description(self):
        body = threads_page('DQNCKbZjq-v', threads_versions([
            (101, 'https://cdn.example.com/v101.mp4', 720, 1280),
        ]), caption='')
        payload = ytdlp._threads_post_payload(body, 'DQNCKbZjq-v')
        self.assertEqual(payload['title'], 'OG description text')

    def test_metadata_falls_back_to_public_embed_page_on_rate_limit(self):
        embed = threads_embed_page()
        calls = []

        def fake_fetch(url, proxy_url, deadline):
            calls.append(url)
            if url.endswith('/embed'):
                return embed
            raise resolver.ExtractionError('rate_limited', 'The source is rate-limiting extraction.', 503)

        with patch.object(ytdlp, '_fetch_threads_post_page', side_effect=fake_fetch), \
                patch.object(ytdlp, 'find_ffmpeg', return_value=None):
            result = ytdlp.metadata(
                'https://www.threads.com/@instagram/post/DQNCKbZjq-v',
                time.monotonic() + 5, lambda host, deadline: '93.184.216.34',
                ytdlp_bin='/bin/true')
        self.assertEqual(calls, [
            'https://www.threads.com/@instagram/post/DQNCKbZjq-v',
            'https://www.threads.com/@instagram/post/DQNCKbZjq-v/embed',
        ])
        self.assertEqual(result['source'], 'threads-public-page')
        self.assertEqual(result['title'], 'Embed caption')
        self.assertEqual(result['uploader'], 'alice')
        self.assertEqual([item['id'] for item in result['formats']], ['embed'])
        self.assertEqual(result['formats'][0]['mime'], 'video/mp4')

    def test_metadata_embed_fallback_without_safe_video_preserves_primary_error(self):
        embed = threads_embed_page(url='https://127.0.0.1/private.mp4')

        def fake_fetch(url, proxy_url, deadline):
            if url.endswith('/embed'):
                return embed
            raise resolver.ExtractionError('platform_blocked', 'Threads is blocking requests.', 422)

        with patch.object(ytdlp, '_fetch_threads_post_page', side_effect=fake_fetch), \
                patch.object(ytdlp, 'find_ffmpeg', return_value=None):
            with self.assertRaises(resolver.ExtractionError) as ctx:
                ytdlp.metadata(
                    'https://www.threads.com/@instagram/post/DQNCKbZjq-v',
                    time.monotonic() + 5, lambda host, deadline: '93.184.216.34',
                    ytdlp_bin='/bin/true')
        self.assertEqual(ctx.exception.code, 'platform_blocked')

    def test_metadata_no_video_post_does_not_try_embed(self):
        body = threads_page('DQNCKbZjq-v', None, media_type=1)
        with patch.object(ytdlp, '_fetch_threads_post_page', return_value=body) as fetch, \
                patch.object(ytdlp, 'find_ffmpeg', return_value=None):
            with self.assertRaises(resolver.ExtractionError) as ctx:
                ytdlp.metadata('https://www.threads.com/@instagram/post/DQNCKbZjq-v',
                               time.monotonic() + 5,
                               lambda host, deadline: '93.184.216.34',
                               ytdlp_bin='/bin/true')
        self.assertEqual(ctx.exception.code, 'no_downloadable_formats')
        self.assertEqual(fetch.call_count, 1)

    def test_download_embed_selector_uses_fresh_embed_video_url(self):
        record = os.path.join(self.temp.name, 'args.json')
        script = make_script(self.temp.name, 'yt-dlp-threads-embed', (
            'import json, sys\n'
            'open(' + repr(record) + ', "w").write(json.dumps(sys.argv))\n'
            'open("download.mp4", "wb").write(b"embed-bytes")\n'
        ))

        def fake_fetch(url, proxy_url, deadline):
            return threads_embed_page(
                url='https://cdn.example.com/embed.mp4?fresh=1')

        with patch.object(ytdlp, '_fetch_threads_post_page', side_effect=fake_fetch) as fetch, \
                patch.object(ytdlp, 'find_ffmpeg', return_value=None):
            item = ytdlp.download(
                'https://www.threads.com/@instagram/post/DQNCKbZjq-v', 'embed',
                time.monotonic() + 15, lambda host, deadline: '93.184.216.34',
                ytdlp_bin=script)
        self.addCleanup(lambda: os.path.exists(item['tempdir']) and
                        __import__('shutil').rmtree(item['tempdir'], ignore_errors=True))
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(fetch.call_args_list[1].args[0],
                         'https://www.threads.com/@instagram/post/DQNCKbZjq-v/embed')
        self.assertEqual(item['name'], 'sharesave-threads.mp4')
        self.assertEqual(Path(item['path']).read_bytes(), b'embed-bytes')
        args = json.loads(Path(record).read_text())
        self.assertEqual(args[-1], 'https://cdn.example.com/embed.mp4?fresh=1')
        self.assertEqual(args[args.index('--format') + 1], 'best')

    def test_metadata_returns_honest_threads_formats_without_running_extractor(self):
        marker = os.path.join(self.temp.name, 'extractor-ran')
        script = make_script(self.temp.name, 'yt-dlp-marker',
                             'open(' + repr(marker) + ', "w").write("ran")\n')
        with patch.object(ytdlp, '_fetch_threads_post_page', return_value=self.page()) as fetch, \
                patch.object(ytdlp, 'find_ffmpeg', return_value=None):
            result = ytdlp.metadata(
                'https://www.threads.com/@instagram/post/DQNCKbZjq-v?xmt=abc',
                time.monotonic() + 5, lambda host, deadline: '93.184.216.34',
                ytdlp_bin=script)
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(result['platform'], 'threads')
        self.assertEqual(result['platform_label'], 'Threads')
        self.assertEqual(result['source'], 'threads-public-page')
        self.assertEqual(result['title'], 'A Threads clip')
        self.assertEqual(result['uploader'], 'Alice')
        self.assertEqual([item['id'] for item in result['formats']],
                         ['v101', 'v102', 'v103'])
        self.assertEqual(result['formats'][0]['mime'], 'video/mp4')
        self.assertEqual(result['formats'][0]['width'], 720)
        self.assertEqual(result['formats'][0]['height'], 1280)
        self.assertEqual(result['selected'], 'v103')
        self.assertEqual(fetch.call_args[0][0],
                         'https://www.threads.com/@instagram/post/DQNCKbZjq-v')

    def test_metadata_no_video_post_is_honest(self):
        body = threads_page('DQNCKbZjq-v', None, media_type=1)
        with patch.object(ytdlp, '_fetch_threads_post_page', return_value=body):
            with self.assertRaises(resolver.ExtractionError) as ctx:
                ytdlp.metadata('https://www.threads.com/@instagram/post/DQNCKbZjq-v',
                               time.monotonic() + 5,
                               lambda host, deadline: '93.184.216.34',
                               ytdlp_bin='/bin/true')
        self.assertEqual(ctx.exception.code, 'no_downloadable_formats')

    def test_metadata_page_without_matching_post_is_honest(self):
        body = threads_page('other-code', threads_versions([
            (101, 'https://cdn.example.com/v101.mp4', 720, 1280),
        ]))
        with patch.object(ytdlp, '_fetch_threads_post_page', return_value=body):
            with self.assertRaises(resolver.ExtractionError) as ctx:
                ytdlp.metadata('https://www.threads.com/@instagram/post/DQNCKbZjq-v',
                               time.monotonic() + 5,
                               lambda host, deadline: '93.184.216.34',
                               ytdlp_bin='/bin/true')
        self.assertEqual(ctx.exception.code, 'extraction_failed')

    def test_fetch_error_mapping(self):
        import io
        import urllib.error
        opener = patch.object(ytdlp.urllib.request, 'build_opener')
        cases = [
            (404, 'unavailable', 422),
            (401, 'auth_required', 422),
            (403, 'platform_blocked', 422),
            (429, 'rate_limited', 503),
            (302, 'auth_required', 422),
            (500, 'extraction_failed', 422),
        ]
        for status, code, http_status in cases:
            with self.subTest(status=status):
                error = urllib.error.HTTPError(
                    'https://www.threads.com/@a/post/b', status, 'error', {},
                    io.BytesIO(b''))
                fake_opener = opener.start()
                fake_opener.return_value.open.side_effect = error
                try:
                    with self.assertRaises(resolver.ExtractionError) as ctx:
                        ytdlp._fetch_threads_post_page(
                            'https://www.threads.com/@a/post/b',
                            'http://127.0.0.1:1', time.monotonic() + 5)
                finally:
                    opener.stop()
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual(ctx.exception.status, http_status)

    def test_download_re_resolves_selected_version_and_uses_fresh_cdn_url(self):
        record = os.path.join(self.temp.name, 'args.json')
        script = make_script(self.temp.name, 'yt-dlp-threads', (
            'import json, sys\n'
            'open(' + repr(record) + ', "w").write(json.dumps(sys.argv))\n'
            'open("download.mp4", "wb").write(b"threads-bytes")\n'
        ))
        with patch.object(ytdlp, '_fetch_threads_post_page', return_value=self.page()) as fetch, \
                patch.object(ytdlp, 'find_ffmpeg', return_value=None):
            item = ytdlp.download(
                'https://www.threads.com/@instagram/post/DQNCKbZjq-v', 'v102',
                time.monotonic() + 15, lambda host, deadline: '93.184.216.34',
                ytdlp_bin=script)
        self.addCleanup(lambda: os.path.exists(item['tempdir']) and
                        __import__('shutil').rmtree(item['tempdir'], ignore_errors=True))
        self.assertEqual(item['size'], len(b'threads-bytes'))
        self.assertEqual(item['ext'], 'mp4')
        self.assertEqual(item['name'], 'sharesave-threads.mp4')
        self.assertEqual(Path(item['path']).read_bytes(), b'threads-bytes')
        self.assertEqual(fetch.call_count, 1)
        args = json.loads(Path(record).read_text())
        self.assertEqual(args[-1], 'https://cdn.example.com/v102.mp4?token=b')
        self.assertEqual(args[args.index('--format') + 1], 'best')
        self.assertNotIn('https://www.threads.com/@instagram/post/DQNCKbZjq-v', args)

    def test_download_no_video_or_stale_selector_is_honest(self):
        marker = os.path.join(self.temp.name, 'extractor-ran')
        script = make_script(self.temp.name, 'yt-dlp-threads-marker',
                             'open(' + repr(marker) + ', "w").write("ran")\n')
        cases = [
            (threads_page('DQNCKbZjq-v', None, media_type=1), 'v101', 'no_downloadable_formats'),
            (self.page(), 'v999', 'format_unavailable'),
        ]
        for body, selector, code in cases:
            with self.subTest(code=code):
                with patch.object(ytdlp, '_fetch_threads_post_page', return_value=body), \
                        patch.object(ytdlp, 'find_ffmpeg', return_value=None):
                    with self.assertRaises(resolver.ExtractionError) as ctx:
                        ytdlp.download(
                            'https://www.threads.com/@instagram/post/DQNCKbZjq-v', selector,
                            time.monotonic() + 15, lambda host, deadline: '93.184.216.34',
                            ytdlp_bin=script)
                self.assertEqual(ctx.exception.code, code)
                self.assertFalse(os.path.exists(marker))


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

    def test_download_youtube_url_uses_canonical_watch_link(self):
        record = os.path.join(self.temp.name, 'youtube-download-args.json')
        script = make_script(self.temp.name, 'yt-dlp-youtube-download', (
            'import json, sys\n'
            'open(' + repr(record) + ', "w").write(json.dumps(sys.argv))\n'
            'open("download.mp4", "wb").write(b"youtube-bytes")\n'
        ))
        with patch.object(ytdlp, 'find_ffmpeg', return_value=None):
            item = ytdlp.download(
                'https://youtu.be/mFNnA20hBc4?si=tracking', '18',
                time.monotonic() + 15, lambda host, deadline: '93.184.216.34',
                ytdlp_bin=script)
        self.addCleanup(lambda: os.path.exists(item['tempdir']) and
                        __import__('shutil').rmtree(item['tempdir'], ignore_errors=True))
        self.assertEqual(item['name'], 'sharesave-youtube.mp4')
        self.assertEqual(Path(item['path']).read_bytes(), b'youtube-bytes')
        args = json.loads(Path(record).read_text())
        self.assertEqual(args[-1], 'https://www.youtube.com/watch?v=mFNnA20hBc4')
        for forbidden in ('--cookies', '--cookies-from-browser', '--extractor-args',
                          '--impersonate', '--user-agent', '--referer'):
            self.assertNotIn(forbidden, args)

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
