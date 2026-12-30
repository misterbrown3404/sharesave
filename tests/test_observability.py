import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import observability
import resolver
import server
import shortcuts
from urllib.parse import urlsplit
from quotas import SharedQuota


class ObservabilityUnitTests(unittest.TestCase):
    def test_route_labels_are_fixed_and_do_not_expose_values(self):
        cases = {
            '/': '/',
            '/index.html': '/',
            '/ios': '/ios',
            '/share': '/share',
            '/healthz': '/healthz',
            '/api/resolve': '/api/resolve',
            '/api/thumbnail': '/api/thumbnail',
            '/api/shortcut/download': '/api/shortcut/download',
            '/api/shortcut/job/job-secret-id': '/api/shortcut/job/{job_id}',
            '/api/shortcut/file/token-secret/file-name.txt': '/api/shortcut/file/{token}/{filename}',
            '/api/ios/config': '/api/ios/config',
            '/api/ops/metrics': '/api/ops/metrics',
            '/app.js': '/static',
            '/theme.js': '/static',
            '/ios.js': '/static',
            '/not-a-known/path/secret': '/other',
        }
        for path, expected in cases.items():
            self.assertEqual(observability.route_label(path), expected)
            self.assertNotIn('secret', observability.route_label(path))
            self.assertNotIn('file-name', observability.route_label(path))
        self.assertEqual(observability.method_label('get'), 'GET')
        self.assertEqual(observability.method_label('PATCH'), 'OTHER')
        self.assertEqual(observability.status_family(204), '2xx')
        self.assertEqual(observability.status_family(302), '3xx')
        self.assertEqual(observability.status_family(422), '4xx')
        self.assertEqual(observability.status_family(503), '5xx')
        self.assertEqual(observability.status_family(99), 'other')

    def test_metrics_counts_are_bounded(self):
        metrics = observability.Metrics()
        metrics.record_request('GET', '/healthz', 200, 12)
        metrics.record_request('get', '/api/shortcut/job/abc', 410, 49.9)
        metrics.record_request('POST', '/api/resolve', 422, 250)
        metrics.record_request('PATCH', '/secret/path', 999, 5001)
        metrics.record_error('rate_limited')
        metrics.record_error('not-a-real-code')

        snapshot = metrics.snapshot()
        self.assertEqual(snapshot['request_total'], 4)
        self.assertEqual(snapshot['requests']['/healthz']['GET']['2xx'], 1)
        self.assertEqual(snapshot['requests']['/api/shortcut/job/{job_id}']['GET']['4xx'], 1)
        self.assertEqual(snapshot['requests']['/api/resolve']['POST']['4xx'], 1)
        self.assertEqual(snapshot['requests']['/other']['OTHER']['other'], 1)
        self.assertEqual(snapshot['latency_ms'], {
            'le_50': 2, 'le_250': 1, 'le_1000': 0, 'le_5000': 0, 'gt_5000': 1,
        })
        self.assertEqual(snapshot['errors'], {'http_error': 1, 'rate_limited': 1})
        encoded = json.dumps(snapshot)
        self.assertNotIn('/secret/path', encoded)
        self.assertNotIn('abc', encoded)

    def test_duration_bucket_boundaries(self):
        self.assertEqual(observability.duration_bucket(0), 'le_50')
        self.assertEqual(observability.duration_bucket(50), 'le_50')
        self.assertEqual(observability.duration_bucket(50.1), 'le_250')
        self.assertEqual(observability.duration_bucket(250), 'le_250')
        self.assertEqual(observability.duration_bucket(251), 'le_1000')
        self.assertEqual(observability.duration_bucket(1000), 'le_1000')
        self.assertEqual(observability.duration_bucket(1001), 'le_5000')
        self.assertEqual(observability.duration_bucket(5000), 'le_5000')
        self.assertEqual(observability.duration_bucket(5001), 'gt_5000')

    def test_ops_token_validation_and_authorization(self):
        self.assertEqual(observability.validate_ops_token(None), (None, None))
        self.assertEqual(observability.validate_ops_token(''), (None, None))
        self.assertEqual(observability.validate_ops_token('   '), (None, None))
        valid = 'a1b2c3d4e5f6g7h8'
        self.assertEqual(observability.validate_ops_token('  ' + valid + '  '), (valid, None))
        for bad in ('short', 'a' * 15, 'a' * 257, 'valid token with space', 'tökén_value_1234'):
            with self.subTest(bad=bad):
                token, error = observability.validate_ops_token(bad)
                self.assertIsNone(token)
                self.assertIn('SHARESAVE_OPS_TOKEN', error)
        self.assertEqual(observability.authorization_token('Bearer ' + valid), valid)
        self.assertEqual(observability.authorization_token('bearer ' + valid), valid)
        for bad in (None, '', 'Bearer', 'Bearer ', 'Basic ' + valid, 'Bearer  ' + valid):
            with self.subTest(bad=bad):
                self.assertNotEqual(observability.authorization_token(bad), valid)
        self.assertTrue(observability.token_matches(valid, valid))
        self.assertFalse(observability.token_matches(valid + 'x', valid))
        self.assertFalse(observability.token_matches('tökén', valid))
        self.assertFalse(observability.token_matches(None, valid))
        self.assertFalse(observability.token_matches(valid, None))

    def test_http_error_code_mapping(self):
        self.assertEqual(observability.http_error_code(422, {'code': 'extraction_failed', 'message': 'x'}), 'extraction_failed')
        self.assertEqual(observability.http_error_code(422, {'code': 'raw-secret-code'}), 'request_rejected')
        self.assertEqual(observability.http_error_code(400, 'bad url'), 'invalid_url')
        self.assertEqual(observability.http_error_code(429, 'busy'), 'rate_limited')
        self.assertEqual(observability.http_error_code(503, 'busy'), 'server_busy')
        self.assertEqual(observability.http_error_code(504, 'slow'), 'timeout')
        self.assertEqual(observability.http_error_code(418, 'teapot'), 'http_error')


class StoreHealthTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.quota = SharedQuota(os.path.join(self.tempdir.name, 'quota.sqlite3'))
        self.store = shortcuts.ShortcutStore(
            os.path.join(self.tempdir.name, 'jobs.sqlite3'),
            os.path.join(self.tempdir.name, 'staging'),
        )

    def tearDown(self):
        self.tempdir.cleanup()

    def test_quota_health(self):
        self.assertTrue(self.quota.health())
        os.remove(self.quota.path)
        with self.assertRaises(sqlite3.Error):
            self.quota.health()

    def test_shortcut_health_and_counts(self):
        self.assertEqual(self.store.health(), (True, True))
        job = self.store.create_job('203.0.113.5', 'https://example.com/x', state='queued')
        self.assertEqual(self.store.counts()['queued'], 1)
        self.store.set_failed(job['id'], 422, 'extraction_failed', 'No media.')
        counts = self.store.counts()
        self.assertEqual(counts['failed'], 1)
        self.assertEqual(counts['queued'], 0)
        self.assertEqual(set(counts), {
            'queued', 'processing', 'ready', 'delivering', 'delivered', 'failed', 'expired',
        })
        os.remove(self.store.db_path)
        self.assertFalse(self.store.health()[0])
        os.remove(self.store.db_path + '-unused') if os.path.exists(self.store.db_path + '-unused') else None
        # Recreate the store so the temp-dir check can be isolated.
        self.store = shortcuts.ShortcutStore(
            os.path.join(self.tempdir.name, 'jobs2.sqlite3'),
            os.path.join(self.tempdir.name, 'staging2'),
        )
        self.assertEqual(self.store.health(), (True, True))
        os.rmdir(self.store.root)
        self.assertEqual(self.store.health(), (True, False))


class ObservabilityApiTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.previous_metrics = server.metrics
        self.previous_quotas = server.quotas
        self.previous_store = server.shortcut_store
        server.metrics = observability.Metrics()
        server.quotas = SharedQuota(os.path.join(self.tempdir.name, 'quota.sqlite3'))
        self.store = shortcuts.ShortcutStore(
            os.path.join(self.tempdir.name, 'jobs.sqlite3'),
            os.path.join(self.tempdir.name, 'staging'),
        )
        server.shortcut_store = self.store
        self.env = patch.dict(os.environ, {
            'SHARESAVE_OPS_TOKEN': '',
            'SHARESAVE_PUBLIC_BASE_URL': '',
            'SHARESAVE_IOS_SHORTCUT_URL': '',
            'SHARESAVE_SHORTCUT_TTL': '',
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        server.metrics = self.previous_metrics
        server.quotas = self.previous_quotas
        server.shortcut_store = self.previous_store
        self.tempdir.cleanup()

    def client(self):
        return TestClient(server.app, client=('203.0.113.5', 50000))

    def quota_events(self):
        with server.quotas.transaction() as db:
            return db.execute('SELECT COUNT(*) FROM events').fetchone()[0]

    def test_healthz_ok_and_does_not_consume_quota(self):
        client = self.client()
        for _ in range(13):
            result = client.get('/healthz')
            self.assertEqual(result.status_code, 200, result.text)
        data = result.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['service'], 'sharesave')
        self.assertEqual(data['checks'], {
            'quota_store': 'ok', 'shortcut_store': 'ok', 'shortcut_staging': 'ok',
        })
        self.assertEqual(result.headers['cache-control'], 'no-store')
        self.assertEqual(result.headers['x-content-type-options'], 'nosniff')
        self.assertEqual(result.headers['x-frame-options'], 'DENY')
        self.assertIn("default-src 'self'", result.headers['content-security-policy'])
        self.assertEqual(result.headers['strict-transport-security'], 'max-age=31536000')
        self.assertEqual(result.headers['cross-origin-opener-policy'], 'same-origin')
        self.assertEqual(result.headers['cross-origin-resource-policy'], 'same-origin')
        self.assertEqual(result.headers['x-permitted-cross-domain-policies'], 'none')
        self.assertIn('payment=()', result.headers['permissions-policy'])
        self.assertIn('usb=()', result.headers['permissions-policy'])
        self.assertEqual(self.quota_events(), 0)
        self.assertNotIn(self.tempdir.name, result.text)

    def test_request_body_limit_is_enforced_with_security_headers(self):
        client = self.client()
        payload=json.dumps({'url':'http://127.0.0.1/private'}).encode()
        exact=b' '*(server.MAX_REQUEST_BODY-len(payload))+payload
        accepted=client.post('/api/resolve',content=exact,headers={'Content-Type':'application/json'})
        self.assertEqual(accepted.status_code,400,accepted.text)
        self.assertEqual(accepted.headers['strict-transport-security'],'max-age=31536000')

        oversized=b' '+exact
        rejected=client.post('/api/resolve',content=oversized,headers={'Content-Type':'application/json'})
        self.assertEqual(rejected.status_code,413,rejected.text)
        self.assertEqual(rejected.json()['error']['code'],'request_too_large')
        self.assertEqual(rejected.headers['cache-control'],'no-store')
        self.assertEqual(rejected.headers['x-content-type-options'],'nosniff')
        self.assertEqual(rejected.headers['strict-transport-security'],'max-age=31536000')
        self.assertEqual(rejected.headers['cross-origin-opener-policy'],'same-origin')
        self.assertEqual(rejected.headers['cache-control'],'no-store')

        events=self.quota_events()
        def chunks():
            yield b'x'*40000
            yield b'y'*40000
        streamed=client.post('/api/resolve',content=chunks(),headers={'Content-Type':'application/json'})
        self.assertEqual(streamed.status_code,413,streamed.text)
        self.assertEqual(streamed.json()['error']['code'],'request_too_large')
        self.assertEqual(self.quota_events(),events)

    def test_healthz_degrades_on_store_or_staging_failure(self):
        client = self.client()
        with patch.object(server.quotas, 'health', side_effect=sqlite3.OperationalError('private path /tmp/x')):
            result = client.get('/healthz')
        self.assertEqual(result.status_code, 503)
        self.assertFalse(result.json()['ok'])
        self.assertEqual(result.json()['status'], 'degraded')
        self.assertEqual(result.json()['checks']['quota_store'], 'unavailable')
        self.assertNotIn('private path', result.text)
        self.assertNotIn(self.tempdir.name, result.text)

        with patch.object(server.shortcut_store, 'health', return_value=(False, True)):
            result = client.get('/healthz')
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.json()['checks']['shortcut_store'], 'unavailable')
        self.assertEqual(result.json()['checks']['shortcut_staging'], 'ok')

        with patch.object(server.shortcut_store, 'health', return_value=(True, False)):
            result = client.get('/healthz')
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.json()['checks']['shortcut_store'], 'ok')
        self.assertEqual(result.json()['checks']['shortcut_staging'], 'unavailable')

    def test_ops_metrics_disabled_misconfigured_and_unauthorized(self):
        client = self.client()
        disabled = client.get('/api/ops/metrics')
        self.assertEqual(disabled.status_code, 404)
        self.assertEqual(disabled.json()['error']['code'], 'not_found')
        self.assertEqual(disabled.headers['cache-control'], 'no-store')
        self.assertEqual(disabled.headers['x-content-type-options'], 'nosniff')

        with patch.dict(os.environ, {'SHARESAVE_OPS_TOKEN': 'too-short'}):
            bad_config = client.get('/api/ops/metrics')
        self.assertEqual(bad_config.status_code, 503)
        self.assertEqual(bad_config.json()['error']['code'], 'misconfigured')
        self.assertNotIn('too-short', bad_config.text)

        token = 'a1b2c3d4e5f6g7h8'
        with patch.dict(os.environ, {'SHARESAVE_OPS_TOKEN': token}):
            missing = client.get('/api/ops/metrics')
            self.assertEqual(missing.status_code, 401)
            self.assertEqual(missing.json()['error']['code'], 'unauthorized')
            self.assertEqual(missing.headers['www-authenticate'], 'Bearer')
            self.assertNotIn(token, missing.text)
            wrong = client.get('/api/ops/metrics', headers={'Authorization': 'Bearer wrong-token-123456'})
            self.assertEqual(wrong.status_code, 401)
            basic = client.get('/api/ops/metrics', headers={'Authorization': 'Basic ' + token})
            self.assertEqual(basic.status_code, 401)
            ok = client.get('/api/ops/metrics', headers={'Authorization': 'Bearer ' + token})
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(ok.headers['cache-control'], 'no-store')
            data = ok.json()
            self.assertTrue(data['ok'])
            self.assertEqual(data['requests']['/api/ops/metrics']['GET']['4xx'], 4)
            self.assertTrue(data['errors']['not_found'] >= 1)
            self.assertTrue(data['errors']['misconfigured'] >= 1)
            self.assertTrue(data['errors']['unauthorized'] >= 3)
            self.assertNotIn(token, ok.text)

    def test_metrics_are_privacy_aware_and_include_config_flags_only(self):
        token = 'a1b2c3d4e5f6g7h8'
        shortcut_url = 'https://www.icloud.com/shortcuts/abcDEF1234567890'
        with patch.dict(os.environ, {
            'SHARESAVE_OPS_TOKEN': token,
            'SHARESAVE_PUBLIC_BASE_URL': 'https://sharesave.example.test',
            'SHARESAVE_IOS_SHORTCUT_URL': shortcut_url,
        }):
            client = self.client()
            invalid_json = client.post('/api/resolve', content='{bad', headers={'Content-Type': 'application/json'})
            self.assertEqual(invalid_json.status_code, 422)
            invalid_url = client.post('/api/resolve', json={'url': 'http://127.0.0.1/private?secret=MARKER_URL'})
            self.assertEqual(invalid_url.status_code, 400, invalid_url.text)
            missing_link = client.get('/api/shortcut/file/secRETtoken/marker-file.txt')
            self.assertEqual(missing_link.status_code, 404, missing_link.text)
            unknown = client.get('/marker-unknown-path?secret=MARKER_QUERY')
            self.assertEqual(unknown.status_code, 404)
            job = self.store.create_job('203.0.113.5', 'https://example.com/MARKER_SOURCE', state='queued')

            result = client.get('/api/ops/metrics', headers={'Authorization': 'Bearer ' + token})
            self.assertEqual(result.status_code, 200, result.text)
            data = result.json()
            self.assertEqual(data['requests']['/api/resolve']['POST']['4xx'], 2)
            self.assertEqual(data['requests']['/api/shortcut/file/{token}/{filename}']['GET']['4xx'], 1)
            self.assertEqual(data['requests']['/other']['GET']['4xx'], 1)
            self.assertTrue(data['errors']['invalid_request'] >= 1)
            self.assertTrue(data['errors']['invalid_url'] >= 1)
            self.assertTrue(data['errors']['link_not_found'] >= 1)
            self.assertEqual(data['shortcut_jobs']['queued'], 1)
            self.assertEqual(data['checks'], {
                'quota_store': 'ok', 'shortcut_store': 'ok', 'shortcut_staging': 'ok',
            })
            self.assertTrue(data['config']['public_base_configured'])
            self.assertTrue(data['config']['ios_shortcut_configured'])
            self.assertFalse(data['config']['ios_shortcut_error'])
            self.assertTrue(data['config']['ops_metrics_enabled'])
            self.assertEqual(data['limits'], {'max_file_bytes': 32 * 1024 * 1024, 'shortcut_slots': 2})
            self.assertIn('No URLs', data['retention'])
            self.assertIn('latency_ms', data)
            self.assertIn('uptime_seconds', data)
            text = result.text
            for secret in (
                token, shortcut_url, 'abcDEF1234567890', 'sharesave.example.test',
                'MARKER_URL', 'MARKER_QUERY', 'MARKER_SOURCE', 'secRETtoken',
                'marker-file.txt', 'marker-unknown-path', job['id'], '127.0.0.1',
            ):
                self.assertNotIn(secret, text)

    def test_unexpected_exception_counts_server_error(self):
        token = 'a1b2c3d4e5f6g7h8'
        client = TestClient(server.app, client=('203.0.113.5', 50000), raise_server_exceptions=False)
        with patch.dict(os.environ, {'SHARESAVE_OPS_TOKEN': token}), \
                patch('server.resolve_url', side_effect=RuntimeError('MARKER_EXCEPTION')):
            failed = client.post('/api/resolve', json={'url': 'https://example.com/MARKER_PATH'})
            self.assertEqual(failed.status_code, 500)
            result = client.get('/api/ops/metrics', headers={'Authorization': 'Bearer ' + token})
        self.assertEqual(result.status_code, 200, result.text)
        data = result.json()
        self.assertTrue(data['errors']['server_error'] >= 1)
        self.assertEqual(data['requests']['/api/resolve']['POST']['5xx'], 1)
        self.assertNotIn('MARKER_EXCEPTION', result.text)
        self.assertNotIn('MARKER_PATH', result.text)

    def test_async_job_failure_records_bounded_error_code(self):
        token = 'a1b2c3d4e5f6g7h8'
        client = self.client()
        with patch.dict(os.environ, {'SHARESAVE_OPS_TOKEN': token}), \
                patch('server.resolve_url', side_effect=resolver.ExtractionError('platform_blocked', 'Blocked.')):
            submitted = client.post('/api/shortcut/download', json={
                'url': 'https://example.com/MARKER_ASYNC_SOURCE', 'async': True,
            })
            self.assertEqual(submitted.status_code, 202, submitted.text)
            status_path = urlsplit(submitted.json()['status_url']).path
            deadline = time.time() + 3
            last = None
            while time.time() < deadline:
                last = client.get(status_path)
                if last.json().get('status') == 'failed':
                    break
                time.sleep(0.05)
            self.assertEqual(last.status_code, 422, last.text)
            result = client.get('/api/ops/metrics', headers={'Authorization': 'Bearer ' + token})
        self.assertEqual(result.status_code, 200, result.text)
        data = result.json()
        self.assertTrue(data['errors']['platform_blocked'] >= 1)
        self.assertEqual(data['shortcut_jobs']['failed'], 1)
        self.assertNotIn('MARKER_ASYNC_SOURCE', result.text)
        self.assertNotIn('MARKER_ASYNC_SOURCE', (last.text if last else ''))

    def test_deploy_manifest_and_release_checks(self):
        root = Path(__file__).resolve().parents[1]
        for name in ('deploy/Dockerfile', 'deploy/Dockerfile.railway'):
            self.assertIn('observability.py', (root / name).read_text(), name)
        self.assertIn('!observability.py', (root / '.dockerignore').read_text())
        compose = (root / 'deploy/compose.private.yml').read_text()
        self.assertIn('/proc/net/tcp', compose)
        self.assertIn(':1F40', compose)
        self.assertNotIn('/healthz', compose)
        script = root / 'deploy/release-check.sh'
        self.assertTrue(script.is_file())
        self.assertTrue(os.access(script, os.X_OK))
        text = script.read_text()
        self.assertIn('observability.py', text)
        self.assertIn('unittest discover', text)


if __name__ == '__main__':
    unittest.main()
