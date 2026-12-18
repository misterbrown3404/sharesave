import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import ANY, MagicMock, patch
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException
from fastapi.testclient import TestClient

import resolver
import server
import shortcuts
from quotas import SharedQuota
from tests.test_server import make_jpeg, make_png


class ShortcutConfigTests(unittest.TestCase):
    def test_link_ttl_defaults_and_bounds(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(shortcuts.link_ttl(), 600)
        for raw, expected in [('30', 60), ('600', 600), ('9999', 3600), ('nan', 600)]:
            with self.subTest(raw=raw):
                with patch.dict(os.environ, {'SHARESAVE_SHORTCUT_TTL': raw}, clear=True):
                    self.assertEqual(shortcuts.link_ttl(), expected)

    def test_ios_link_configuration(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(shortcuts.ios_shortcut_link(), (None, None))
        valid = 'https://www.icloud.com/shortcuts/abcDEF123456'
        for raw in [valid, 'https://icloud.com/shortcuts/abcDEF123456/']:
            with self.subTest(raw=raw):
                with patch.dict(os.environ, {'SHARESAVE_IOS_SHORTCUT_URL': raw}, clear=True):
                    self.assertEqual(shortcuts.ios_shortcut_link(), (raw, None))
        for raw in [
            'http://www.icloud.com/shortcuts/abcDEF123456',
            'https://evil.example/shortcuts/abcDEF123456',
            'https://www.icloud.com/shortcuts/short',
            'https://www.icloud.com/shortcuts/abcDEF123456?x=1',
            'https://user:pass@www.icloud.com/shortcuts/abcDEF123456',
            'https://www.icloud.com/other/abcDEF123456',
        ]:
            with self.subTest(raw=raw):
                with patch.dict(os.environ, {'SHARESAVE_IOS_SHORTCUT_URL': raw}, clear=True):
                    url, error = shortcuts.ios_shortcut_link()
                self.assertIsNone(url)
                self.assertIn('SHARESAVE_IOS_SHORTCUT_URL', error)

    def test_save_target(self):
        for mime in ('video/mp4', 'image/jpeg', 'image/png'):
            self.assertEqual(shortcuts.safe_download_target(mime), 'photos')
        for mime in ('audio/mp4', 'audio/mpeg', 'application/pdf', 'application/zip', 'text/plain'):
            self.assertEqual(shortcuts.safe_download_target(mime), 'files')


class ShortcutStoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = shortcuts.ShortcutStore(
            os.path.join(self.tempdir.name, 'jobs.sqlite3'),
            os.path.join(self.tempdir.name, 'staging'),
        )

    def tearDown(self):
        self.tempdir.cleanup()

    def ready_job(self, peer='203.0.113.5', size=20, name='clip.mp4', mime='video/mp4', ttl=600):
        job = self.store.create_job(peer, 'https://example.com/clip', 'hd', state='processing')
        path = self.store.new_job_dir(job['id'])
        Path(path, 'payload').write_bytes(b'x' * size)
        return job, self.store.set_ready(
            job['id'], tempdir=path, name=name, mime=mime, size=size,
            kind='media', source='example', platform_label='Example',
            title='Clip', format_id='hd', ttl=ttl,
        )

    def test_single_use_and_peer_binding(self):
        _, ready = self.ready_job()
        status, claimed = self.store.claim(ready['token'], '203.0.113.9')
        self.assertEqual(status, 'not_found')
        self.assertIsNone(claimed)
        status, claimed = self.store.claim(ready['token'], '203.0.113.5')
        self.assertEqual(status, 'ok')
        self.assertEqual(claimed['state'], 'delivering')
        self.assertEqual(self.store.claim(ready['token'], '203.0.113.5')[0], 'expired')
        self.store.mark_delivered(claimed['id'])
        self.assertEqual(self.store.claim(ready['token'], '203.0.113.5')[0], 'expired')
        self.assertFalse(Path(claimed['tempdir']).exists())

    def test_expiry_purges_staged_file_and_keeps_tombstone(self):
        _, ready = self.ready_job(ttl=-1)
        path = Path(ready['tempdir'])
        self.assertTrue(path.exists())
        status, _ = self.store.claim(ready['token'], '203.0.113.5')
        self.assertEqual(status, 'expired')
        self.assertFalse(path.exists())
        status, row = self.store.get_job(ready['id'], '203.0.113.5')
        self.assertEqual(status, 'expired')

    def test_failed_job_removes_tempdir(self):
        job = self.store.create_job('203.0.113.5', 'https://example.com/x', state='processing')
        path = self.store.new_job_dir(job['id'])
        Path(path, 'payload').write_bytes(b'partial')
        ready = self.store.set_ready(
            job['id'], tempdir=path, name='clip.mp4', mime='video/mp4', size=7,
            kind='media', source='example', platform_label='Example',
            title='Clip', format_id='hd', ttl=600,
        )
        self.assertTrue(ready['token'])
        failed = self.store.set_failed(job['id'], 422, 'extraction_failed', 'No media.')
        self.assertEqual(failed['state'], 'failed')
        self.assertEqual(failed['error_code'], 'extraction_failed')
        self.assertIsNone(failed['token'])
        self.assertFalse(Path(path).exists())
        status, row = self.store.get_job(job['id'], '203.0.113.5')
        self.assertEqual(status, 'ok')
        self.assertEqual(row['error_status'], 422)
        self.assertEqual(self.store.get_job(job['id'], '203.0.113.99')[0], 'not_found')

    def test_recover_clears_interrupted_jobs_and_orphans(self):
        interrupted = self.store.create_job('203.0.113.5', 'https://example.com/x', state='processing')
        path = self.store.new_job_dir(interrupted['id'])
        Path(path, 'payload').write_bytes(b'partial')
        orphan = Path(self.store.root, 'orphan-dir')
        orphan.mkdir()
        Path(orphan, 'payload').write_bytes(b'orphan')
        kept_job, kept = self.ready_job(peer='203.0.113.6')
        self.store.recover()
        status, row = self.store.get_job(interrupted['id'], '203.0.113.5')
        self.assertEqual(status, 'ok')
        self.assertEqual(row['state'], 'failed')
        self.assertEqual(row['error_code'], 'server_restarted')
        self.assertFalse(Path(path).exists())
        self.assertFalse(orphan.exists())
        self.assertTrue(Path(kept['tempdir']).exists())
        self.assertEqual(self.store.get_job(kept_job['id'], '203.0.113.6')[1]['state'], 'ready')

    def test_recover_expires_ready_job_with_missing_staging_dir(self):
        _, ready = self.ready_job()
        import shutil
        shutil.rmtree(ready['tempdir'])
        self.store.recover()
        status, _ = self.store.get_job(ready['id'], '203.0.113.5')
        self.assertEqual(status, 'expired')


class ShortcutApiTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.previous_quotas = server.quotas
        self.previous_store = server.shortcut_store
        self.previous_slots = server.shortcut_slots
        server.quotas = SharedQuota(os.path.join(self.tempdir.name, 'quotas.sqlite3'))
        self.store = shortcuts.ShortcutStore(
            os.path.join(self.tempdir.name, 'jobs.sqlite3'),
            os.path.join(self.tempdir.name, 'staging'),
        )
        server.shortcut_store = self.store
        server.shortcut_slots = threading.BoundedSemaphore(2)
        self.env = patch.dict(os.environ, {
            'SHARESAVE_PUBLIC_BASE_URL': '',
            'SHARESAVE_IOS_SHORTCUT_URL': '',
            'SHARESAVE_SHORTCUT_TTL': '',
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        server.quotas = self.previous_quotas
        server.shortcut_store = self.previous_store
        server.shortcut_slots = self.previous_slots
        self.tempdir.cleanup()

    def client(self, address='203.0.113.5'):
        return TestClient(server.app, client=(address, 50000))

    def source_pair(self, body):
        con = MagicMock()
        response = MagicMock()
        chunks = [body[i:i + 256] for i in range(0, len(body), 256)]
        response.read1.side_effect = chunks + [b'']
        return con, response

    def staged_dirs(self):
        root = Path(self.store.root)
        return [path for path in root.iterdir() if path.is_dir()] if root.exists() else []

    def lease_count(self):
        with server.quotas.transaction() as db:
            return db.execute('SELECT COUNT(*) FROM leases').fetchone()[0]

    def wait_for_no_leases(self, timeout=3):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.lease_count() == 0:
                return True
            time.sleep(0.01)
        return self.lease_count() == 0

    def test_direct_file_single_use_peer_binding_and_headers(self):
        body = b'abc'
        meta = {'name': 'a.txt', 'size': len(body), 'host': 'example.com', 'mime': 'text/plain'}
        con, response = self.source_pair(body)
        client = self.client('203.0.113.5')
        with patch('server.resolve_url', return_value={'kind': 'file', **meta}), \
                patch('server.source', return_value=(con, response, meta)):
            result = client.post('/api/shortcut/download', json={'url': 'https://example.com/a.txt'})
        self.assertEqual(result.status_code, 200, result.text)
        data = result.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['status'], 'ready')
        self.assertEqual(data['filename'], 'a.txt')
        self.assertEqual(data['mime_type'], 'text/plain')
        self.assertEqual(data['size'], 3)
        self.assertEqual(data['save_to'], 'files')
        self.assertEqual(data['kind'], 'file')
        self.assertEqual(data['source'], 'example.com')
        self.assertEqual(data['platform_label'], 'example.com')
        self.assertEqual(data['title'], 'a.txt')
        self.assertIsNone(data['format_id'])
        self.assertEqual(data['verification'], 'file_staged_unverified_save')
        self.assertIn('cannot verify', data['note'])
        self.assertEqual(data['limit_bytes'], 32 * 1024 * 1024)
        self.assertTrue(data['download_url'].startswith('http://testserver/api/shortcut/file/'))
        self.assertEqual(data['status_url'], 'http://testserver/api/shortcut/job/' + data['job_id'])
        self.assertLessEqual(data['expires_in'], 600)
        self.assertGreater(data['expires_in'], 0)
        time.strptime(data['expires_at'], '%Y-%m-%dT%H:%M:%SZ')
        self.assertNotIn('https://example.com/a.txt', json.dumps(data))
        self.assertNotIn('example.com/a.txt', data['download_url'])
        self.assertIn('no-store', result.headers['cache-control'])
        self.assertIn("default-src 'self'", result.headers['content-security-policy'])
        con.close.assert_called()

        with self.store.transaction() as db:
            row = db.execute('SELECT * FROM shortcut_jobs WHERE id=?', (data['job_id'],)).fetchone()
        self.assertEqual(row['state'], 'ready')
        self.assertEqual(row['source'], 'example.com')
        staged = Path(row['tempdir'])
        self.assertTrue((staged / 'payload').is_file())

        path = urlsplit(data['download_url']).path
        status_path = urlsplit(data['status_url']).path
        ready_status = client.get(status_path)
        self.assertEqual(ready_status.status_code, 200)
        self.assertEqual(ready_status.json()['status'], 'ready')
        self.assertEqual(ready_status.json()['download_url'], data['download_url'])

        other = self.client('203.0.113.6')
        denied = other.get(path)
        self.assertEqual(denied.status_code, 404)
        self.assertEqual(denied.json()['error']['code'], 'link_not_found')
        self.assertFalse(denied.json()['ok'])
        self.assertTrue((staged / 'payload').is_file())
        wrong_token = client.get('/api/shortcut/file/not-a-real-token/a.txt')
        self.assertEqual(wrong_token.status_code, 404)
        self.assertEqual(wrong_token.json()['error']['code'], 'link_not_found')

        download = client.get(path)
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content, body)
        self.assertEqual(download.headers['content-length'], '3')
        self.assertTrue(download.headers['content-type'].startswith('text/plain'))
        self.assertEqual(download.headers['content-disposition'], "attachment; filename*=UTF-8''a.txt")
        self.assertEqual(download.headers['x-sharesave-name'], 'a.txt')
        self.assertEqual(download.headers['x-sharesave-mime'], 'text/plain')
        self.assertEqual(download.headers['x-content-type-options'], 'nosniff')
        self.assertIn('no-store', download.headers['cache-control'])

        reused = client.get(path)
        self.assertEqual(reused.status_code, 410)
        self.assertEqual(reused.json()['status'], 'expired')
        self.assertEqual(reused.json()['error']['code'], 'link_expired')
        expired_status = client.get(status_path)
        self.assertEqual(expired_status.status_code, 410)
        self.assertEqual(expired_status.json()['error']['code'], 'job_expired')
        self.assertFalse(staged.exists())
        self.assertEqual(self.staged_dirs(), [])
        self.assertEqual(self.lease_count(), 0)
        with self.store.transaction() as db:
            row = db.execute('SELECT state, tempdir FROM shortcut_jobs WHERE id=?', (data['job_id'],)).fetchone()
        self.assertEqual(row['state'], 'delivered')
        self.assertIsNone(row['tempdir'])

    def test_image_goes_to_photos_with_encoded_filename(self):
        body = make_png()
        meta = {'name': 'my photo.png', 'size': len(body), 'host': 'images.example.org', 'mime': 'image/png'}
        con, response = self.source_pair(body)
        client = self.client()
        with patch('server.resolve_url', return_value={'kind': 'file', **meta}), \
                patch('server.source', return_value=(con, response, meta)):
            result = client.post('/api/shortcut/download', json={'url': 'https://images.example.org/a'})
        self.assertEqual(result.status_code, 200, result.text)
        data = result.json()
        self.assertEqual(data['save_to'], 'photos')
        self.assertEqual(data['filename'], 'my photo.png')
        self.assertTrue(data['download_url'].endswith('/my%20photo.png'))
        download = client.get(urlsplit(data['download_url']).path)
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content, body)
        self.assertTrue(download.headers['content-type'].startswith('image/png'))
        self.assertEqual(download.headers['content-disposition'], "attachment; filename*=UTF-8''my%20photo.png")
        self.assertEqual(download.headers['x-sharesave-name'], 'my%20photo.png')
        self.assertEqual(self.lease_count(), 0)

    def test_mastodon_choices_stage_first_attachment(self):
        body = make_jpeg()
        meta = {'name': 'photo.jpg', 'size': len(body), 'host': 'files.example.org', 'mime': 'image/jpeg'}
        con, response = self.source_pair(body)
        options = [{'url': 'https://files.example.org/photo.jpg', 'type': 'image', 'description': 'Photo'}]
        client = self.client()
        with patch('server.resolve_url', return_value={'kind': 'choices', 'source': 'mastodon.social', 'options': options}), \
                patch('server.source', return_value=(con, response, meta)) as source:
            result = client.post('/api/shortcut/download', json={'url': 'https://mastodon.social/@someone/123'})
        self.assertEqual(result.status_code, 200, result.text)
        data = result.json()
        self.assertEqual(data['kind'], 'file')
        self.assertEqual(data['source'], 'mastodon.social')
        self.assertEqual(data['platform_label'], 'Mastodon')
        self.assertEqual(data['save_to'], 'photos')
        self.assertEqual(data['filename'], 'photo.jpg')
        source.assert_called_once()
        self.assertEqual(source.call_args.args[0], 'https://files.example.org/photo.jpg')
        download = client.get(urlsplit(data['download_url']).path)
        self.assertEqual(download.content, body)
        self.assertEqual(self.lease_count(), 0)

    def test_media_extraction_stages_validated_file_and_removes_tempdir(self):
        body = b'\x00\x00\x00\x18ftypmp42' + b'\x00' * 8
        tempbase = Path(self.tempdir.name, 'ytdlp-temp')
        tempbase.mkdir()
        downloaded = tempbase / 'download.mp4'
        downloaded.write_bytes(body)
        item = {
            'path': str(downloaded), 'tempdir': str(tempbase), 'ext': 'mp4',
            'size': len(body), 'mime': 'video/mp4', 'name': 'sharesave-soundcloud.mp4',
        }
        formats = [{'id': 'hls_aac_160k', 'name': 'sharesave-soundcloud.mp4', 'mime': 'video/mp4'}]
        info = {
            'kind': 'media', 'platform': 'soundcloud', 'platform_label': 'SoundCloud',
            'title': 'A Track', 'selected': 'hls_aac_160k', 'formats': formats,
        }
        client = self.client()
        with patch('server.resolve_url', return_value=info), \
                patch('server.ytdlp.download', return_value=item) as download:
            result = client.post('/api/shortcut/download', json={
                'url': 'https://soundcloud.com/artist/track',
                'format_id': 'hls_aac_160k',
            })
        self.assertEqual(result.status_code, 200, result.text)
        data = result.json()
        self.assertEqual(data['kind'], 'media')
        self.assertEqual(data['source'], 'soundcloud')
        self.assertEqual(data['platform_label'], 'SoundCloud')
        self.assertEqual(data['title'], 'A Track')
        self.assertEqual(data['format_id'], 'hls_aac_160k')
        self.assertEqual(data['filename'], 'sharesave-soundcloud.mp4')
        self.assertEqual(data['mime_type'], 'video/mp4')
        self.assertEqual(data['size'], len(body))
        self.assertEqual(data['save_to'], 'photos')
        download.assert_called_once_with(
            'https://soundcloud.com/artist/track', 'hls_aac_160k', ANY,
            server.resolve_public_proxy, platform='soundcloud',
        )
        self.assertFalse(tempbase.exists())
        response = client.get(urlsplit(data['download_url']).path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, body)
        self.assertEqual(response.headers['content-type'], 'video/mp4')
        self.assertEqual(self.lease_count(), 0)

    def test_media_invalid_format_fails_cleanly(self):
        info = {
            'kind': 'media', 'platform': 'soundcloud', 'platform_label': 'SoundCloud',
            'title': 'A Track', 'selected': 'hd',
            'formats': [{'id': 'hd', 'name': 'sharesave-soundcloud.mp4', 'mime': 'video/mp4'}],
        }
        client = self.client()
        with patch('server.resolve_url', return_value=info), \
                patch('server.ytdlp.download') as download:
            result = client.post('/api/shortcut/download', json={
                'url': 'https://soundcloud.com/artist/track', 'format_id': 'missing',
            })
        self.assertEqual(result.status_code, 422, result.text)
        data = result.json()
        self.assertFalse(data['ok'])
        self.assertEqual(data['status'], 'failed')
        self.assertEqual(data['error']['code'], 'invalid_format')
        self.assertIn('job_id', data)
        download.assert_not_called()
        self.assertEqual(self.staged_dirs(), [])
        self.assertEqual(self.lease_count(), 0)

    def test_request_validation_errors_are_structured(self):
        client = self.client()
        missing = client.post('/api/shortcut/download', json={})
        self.assertEqual(missing.status_code, 422)
        self.assertEqual(missing.json(), {
            'ok': False, 'status': 'failed',
            'error': {'code': 'invalid_request', 'message': "Invalid request field 'url'."},
        })
        malformed = client.post(
            '/api/shortcut/download', content=b'{',
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(malformed.status_code, 422)
        self.assertEqual(malformed.json()['error']['code'], 'invalid_request')
        self.assertEqual(malformed.json()['error']['message'], 'Invalid JSON request body.')
        self.assertEqual(self.lease_count(), 0)

    def test_resolver_and_http_error_mappings(self):
        client = self.client()
        with patch('server.resolve_url', side_effect=resolver.ExtractionError('login_required', 'Sign in to view this source.')):
            result = client.post('/api/shortcut/download', json={'url': 'https://example.com/watch?v=1'})
        self.assertEqual(result.status_code, 422)
        data = result.json()
        self.assertEqual(data['status'], 'failed')
        self.assertEqual(data['error']['code'], 'login_required')
        self.assertEqual(data['error']['message'], 'Sign in to view this source.')
        self.assertIn('job_id', data)
        self.assertEqual(self.staged_dirs(), [])
        self.assertEqual(self.lease_count(), 0)

        cases = [
            (HTTPException(400, 'Use a public HTTPS direct-file link without credentials or custom ports.'), 400, 'invalid_url', None),
            (HTTPException(409, 'The file changed since inspection. Inspect the link again.'), 409, 'metadata_changed', None),
            (HTTPException(413, 'File exceeds the 32 MiB limit.'), 413, 'file_too_large', None),
            (HTTPException(429, 'Too many requests. Try again shortly.', headers={'Retry-After': '30'}), 429, 'rate_limited', '30'),
            (HTTPException(503, 'The server is busy. Try again shortly.', headers={'Retry-After': '5'}), 503, 'server_busy', '5'),
            (HTTPException(504, 'Source request timed out.'), 504, 'timeout', None),
        ]
        for index, (error, status, code, retry) in enumerate(cases):
            with self.subTest(code=code):
                with patch('server.resolve_url', side_effect=error):
                    result = self.client(f'203.0.113.{20 + index}').post(
                        '/api/shortcut/download', json={'url': 'https://example.com/file'},
                    )
                self.assertEqual(result.status_code, status)
                data = result.json()
                self.assertFalse(data['ok'])
                self.assertEqual(data['status'], 'failed')
                self.assertEqual(data['error']['code'], code)
                self.assertIn('job_id', data)
                self.assertEqual(result.headers.get('retry-after'), retry)
                self.assertIn('no-store', result.headers['cache-control'])
        self.assertEqual(self.staged_dirs(), [])
        self.assertEqual(self.lease_count(), 0)

    def test_store_failure_maps_to_503_and_releases_lease(self):
        client = self.client()
        with patch.object(self.store, 'create_job', side_effect=sqlite3.OperationalError('locked')):
            result = client.post('/api/shortcut/download', json={'url': 'https://example.com/a.txt'})
        self.assertEqual(result.status_code, 503)
        data = result.json()
        self.assertFalse(data['ok'])
        self.assertEqual(data['error']['code'], 'server_busy')
        self.assertEqual(result.headers['retry-after'], '5')
        self.assertNotIn('job_id', data)
        self.assertEqual(self.lease_count(), 0)

    def test_public_base_url_configuration_and_misconfiguration(self):
        body = b'abc'
        meta = {'name': 'a.txt', 'size': 3, 'host': 'example.com', 'mime': 'text/plain'}
        con, response = self.source_pair(body)
        client = self.client()
        with patch.dict(os.environ, {'SHARESAVE_PUBLIC_BASE_URL': 'https://sharesave.example'}):
            with patch('server.resolve_url', return_value={'kind': 'file', **meta}), \
                    patch('server.source', return_value=(con, response, meta)):
                result = client.post('/api/shortcut/download', json={'url': 'https://example.com/a.txt'})
        self.assertEqual(result.status_code, 200, result.text)
        data = result.json()
        self.assertTrue(data['download_url'].startswith('https://sharesave.example/api/shortcut/file/'))
        self.assertTrue(data['status_url'].startswith('https://sharesave.example/api/shortcut/job/'))
        self.assertEqual(client.get(urlsplit(data['download_url']).path).content, body)
        self.assertEqual(self.staged_dirs(), [])

        failure_client = self.client('203.0.113.7')
        with patch.dict(os.environ, {'SHARESAVE_PUBLIC_BASE_URL': 'http://remote.example'}):
            with patch('server.resolve_url') as resolve:
                result = failure_client.post('/api/shortcut/download', json={'url': 'https://example.com/a.txt'})
        self.assertEqual(result.status_code, 503, result.text)
        self.assertEqual(result.json()['error']['code'], 'misconfigured')
        self.assertNotIn('job_id', result.json())
        resolve.assert_not_called()
        self.assertEqual(self.staged_dirs(), [])
        self.assertEqual(self.lease_count(), 0)

    def test_async_job_reaches_ready_then_single_use_download(self):
        body = b'abc'
        meta = {'name': 'a.txt', 'size': 3, 'host': 'example.com', 'mime': 'text/plain'}
        con, response = self.source_pair(body)
        client = self.client()
        with patch('server.resolve_url', return_value={'kind': 'file', **meta}), \
                patch('server.source', return_value=(con, response, meta)):
            result = client.post('/api/shortcut/download', json={
                'url': 'https://example.com/a.txt', 'async': True,
            })
            self.assertEqual(result.status_code, 202, result.text)
            job = result.json()
            self.assertTrue(job['ok'])
            self.assertEqual(job['status'], 'pending')
            self.assertEqual(job['poll_after_ms'], 2000)
            self.assertIn('job_id', job)
            self.assertIn('/api/shortcut/job/', job['status_url'])
            self.assertNotIn('download_url', job)
            status_path = urlsplit(job['status_url']).path
            deadline = time.time() + 3
            last = None
            while time.time() < deadline:
                last = client.get(status_path)
                if last.status_code != 200 or last.json().get('status') == 'ready':
                    break
                time.sleep(0.01)
            self.assertEqual(last.status_code, 200, last.text)
            ready = last.json()
            self.assertEqual(ready['status'], 'ready')
            self.assertEqual(ready['filename'], 'a.txt')
            self.assertEqual(ready['save_to'], 'files')
            self.assertTrue(ready['download_url'].startswith('http://testserver/api/shortcut/file/'))
            download = client.get(urlsplit(ready['download_url']).path)
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.content, body)
            self.assertEqual(client.get(urlsplit(ready['download_url']).path).status_code, 410)
            self.assertTrue(self.wait_for_no_leases())
        self.assertEqual(self.staged_dirs(), [])

    def test_async_job_failure_is_pollable(self):
        client = self.client()
        with patch('server.resolve_url', side_effect=resolver.ExtractionError('unsupported_source', 'No extractor for this source.')):
            result = client.post('/api/shortcut/download', json={
                'url': 'https://example.com/page', 'async': True,
            })
            self.assertEqual(result.status_code, 202, result.text)
            job = result.json()
            status_path = urlsplit(job['status_url']).path
            deadline = time.time() + 3
            last = None
            while time.time() < deadline:
                last = client.get(status_path)
                body = last.json()
                if last.status_code != 200 or body.get('status') in ('ready', 'failed'):
                    break
                time.sleep(0.01)
            self.assertEqual(last.status_code, 422, last.text)
            failure = last.json()
            self.assertFalse(failure['ok'])
            self.assertEqual(failure['status'], 'failed')
            self.assertEqual(failure['job_id'], job['job_id'])
            self.assertEqual(failure['error']['code'], 'unsupported_source')
            self.assertEqual(failure['error']['message'], 'No extractor for this source.')
            self.assertTrue(self.wait_for_no_leases())
        self.assertEqual(self.staged_dirs(), [])

    def test_async_busy_rejects_with_retry_after_and_releases_lease(self):
        client = self.client()
        with patch.object(server, 'shortcut_slots', threading.BoundedSemaphore(0)):
            result = client.post('/api/shortcut/download', json={
                'url': 'https://example.com/a.txt', 'async': True,
            })
        self.assertEqual(result.status_code, 503, result.text)
        data = result.json()
        self.assertEqual(data['status'], 'failed')
        self.assertEqual(data['error']['code'], 'shortcut_busy')
        self.assertEqual(result.headers['retry-after'], '5')
        self.assertNotIn('job_id', data)
        self.assertEqual(self.lease_count(), 0)
        self.assertEqual(self.staged_dirs(), [])


class IosPageTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {
            'SHARESAVE_IOS_SHORTCUT_URL': '',
            'SHARESAVE_SHORTCUT_TTL': '',
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tempdir.cleanup()

    def test_ios_config_defaults_configured_and_invalid(self):
        client = TestClient(server.app)
        result = client.get('/api/ios/config')
        self.assertEqual(result.status_code, 200)
        data = result.json()
        self.assertFalse(data['configured'])
        self.assertIsNone(data['shortcut_url'])
        self.assertIsNone(data['configuration_error'])
        self.assertEqual(data['api_endpoint'], '/api/shortcut/download')
        self.assertEqual(data['method'], 'POST')
        self.assertTrue(data['async_supported'])
        self.assertEqual(data['max_bytes'], 32 * 1024 * 1024)
        self.assertEqual(data['link_ttl_seconds'], 600)
        self.assertEqual(data['save_targets'], ['photos', 'files'])
        self.assertIn('cannot be verified', data['note'])
        self.assertEqual(result.headers['cache-control'], 'no-store')
        self.assertEqual(result.headers['x-content-type-options'], 'nosniff')

        valid = 'https://www.icloud.com/shortcuts/abcDEF123456'
        with patch.dict(os.environ, {'SHARESAVE_IOS_SHORTCUT_URL': valid, 'SHARESAVE_SHORTCUT_TTL': '900'}):
            configured = client.get('/api/ios/config').json()
        self.assertTrue(configured['configured'])
        self.assertEqual(configured['shortcut_url'], valid)
        self.assertEqual(configured['link_ttl_seconds'], 900)
        self.assertIsNone(configured['configuration_error'])

        with patch.dict(os.environ, {'SHARESAVE_IOS_SHORTCUT_URL': 'https://evil.example/shortcuts/abcDEF123456'}):
            invalid = client.get('/api/ios/config').json()
        self.assertFalse(invalid['configured'])
        self.assertIsNone(invalid['shortcut_url'])
        self.assertIn('SHARESAVE_IOS_SHORTCUT_URL', invalid['configuration_error'])

    def test_ios_page_assets_and_reduced_motion(self):
        client = TestClient(server.app)
        page = client.get('/ios')
        self.assertEqual(page.status_code, 200)
        html = page.text
        self.assertIn('ShareSave for iPhone', html)
        self.assertIn('Install iPhone Shortcut', html)
        self.assertIn('aria-disabled="true"', html)
        self.assertNotIn('href="https://www.icloud.com', html)
        self.assertIn('SHARESAVE_IOS_SHORTCUT_URL', html)
        self.assertIn('/api/shortcut/download', html)
        self.assertIn('Save to Photo Album', html)
        self.assertIn('Save File', html)
        self.assertIn('Show in Share Sheet', html)
        self.assertIn('Troubleshooting', html)
        self.assertIn('cannot verify', html.lower())
        self.assertIn("default-src 'self'", page.headers['content-security-policy'])
        self.assertEqual(page.headers['x-frame-options'], 'DENY')
        self.assertEqual(page.headers['referrer-policy'], 'no-referrer')
        self.assertEqual(page.headers['cache-control'], 'no-store')

        css = client.get('/ios.css')
        self.assertEqual(css.status_code, 200)
        self.assertIn('prefers-reduced-motion:reduce', css.text)
        js = client.get('/ios.js')
        self.assertEqual(js.status_code, 200)
        self.assertIn('/api/ios/config', js.text)
        self.assertIn('/api/shortcut/download', js.text)
        self.assertIn('navigator.userAgent', js.text)
        self.assertIn('iphone', js.text)

        index = client.get('/')
        self.assertEqual(index.status_code, 200)
        self.assertIn('href="/ios"', index.text)
        shell = client.get('/sw.js')
        self.assertEqual(shell.status_code, 200)
        for asset in ("'/ios'", "'/ios.css'", "'/ios.js'"):
            self.assertIn(asset, shell.text)

    def test_deploy_manifests_include_shortcuts_module(self):
        root = Path(__file__).resolve().parents[1]
        for name in ('deploy/Dockerfile', 'deploy/Dockerfile.railway'):
            text = (root / name).read_text()
            self.assertIn('shortcuts.py', text, name)
        dockerignore = (root / '.dockerignore').read_text()
        self.assertIn('!shortcuts.py', dockerignore)
        for asset in ('web/ios.html', 'web/ios.css', 'web/ios.js'):
            self.assertTrue((root / asset).is_file(), asset)


if __name__ == '__main__':
    unittest.main()
