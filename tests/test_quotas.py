import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from quotas import SharedQuota, QuotaExceeded, CLIENT_REQUESTS, CLIENT_ACTIVE


class QuotaTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = Path(self.tempdir.name) / 'shared.sqlite3'
        self.first = SharedQuota(self.path)
        self.second = SharedQuota(self.path)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_request_and_active_limits_shared_across_instances(self):
        tokens = [self.first.acquire('same-peer') for _ in range(CLIENT_ACTIVE)]
        with self.assertRaises(QuotaExceeded) as caught:
            self.second.acquire('same-peer')
        self.assertEqual(caught.exception.status, 503)
        for token in tokens:
            self.second.release(token)
        for _ in range(CLIENT_REQUESTS - CLIENT_ACTIVE):
            self.second.release(self.first.acquire('same-peer'))
        with self.assertRaises(QuotaExceeded) as caught:
            self.second.acquire('same-peer')
        self.assertEqual(caught.exception.status, 429)

    def test_byte_reservation_is_atomic_and_conservative(self):
        with patch('quotas.CLIENT_BYTES', 5), patch('quotas.GLOBAL_BYTES', 9):
            first_token = self.first.acquire('one')
            self.first.reserve_bytes(first_token, 'one', 4)
            self.first.release(first_token)
            second_token = self.second.acquire('one')
            with self.assertRaises(QuotaExceeded):
                self.second.reserve_bytes(second_token, 'one', 2)
            self.second.release(second_token)
            other_token = self.second.acquire('two')
            self.second.reserve_bytes(other_token, 'two', 5)
            self.second.release(other_token)
            last_token = self.first.acquire('three')
            with self.assertRaises(QuotaExceeded):
                self.first.reserve_bytes(last_token, 'three', 1)
            self.first.release(last_token)

    def test_separate_process_sees_active_lease(self):
        token = self.first.acquire('process-peer')
        program = 'import sys; from quotas import SharedQuota; from quotas import QuotaExceeded; q=SharedQuota(sys.argv[1]); q.acquire("process-peer")'
        second = self.first.acquire('process-peer')
        try:
            result = subprocess.run([sys.executable, '-c', program, str(self.path)], capture_output=True, text=True, cwd=Path(__file__).parent.parent)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('QuotaExceeded', result.stderr)
        finally:
            self.first.release(token)
            self.first.release(second)

    def test_unavailable_store_raises_database_error(self):
        self.path.unlink()
        with patch.object(self.first, 'path', '/missing-directory/quotas.sqlite3'):
            with self.assertRaises(sqlite3.Error):
                self.first.acquire('peer')


if __name__ == '__main__':
    unittest.main()
