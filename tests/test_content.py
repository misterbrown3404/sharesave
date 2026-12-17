import unittest

from content import SUPPORTED_MIMES, signature, verify_prefix, text_stream_verifier


class ContentTests(unittest.TestCase):
    def test_matching_common_formats(self):
        cases = [
            ('image/png', b'\x89PNG\r\n\x1a\nrest'),
            ('image/jpeg', b'\xff\xd8\xffrest'),
            ('application/pdf', b'%PDF-1.7 rest'),
            ('application/zip', b'PK\x03\x04rest'),
            ('video/mp4', b'\x00\x00\x00\x18ftypisomrest'),
            ('audio/mpeg', b'ID3rest'),
            ('image/webp', b'RIFFxxxxWEBPrest'),
            ('text/plain', b'Python Software Foundation License\n'),
        ]
        for mime, body in cases:
            with self.subTest(mime=mime):
                self.assertIn(mime, SUPPORTED_MIMES)
                verify_prefix(mime, body)

    def test_spoofed_and_active_content_rejected(self):
        cases = [
            ('image/png', b'<html>not a PNG</html>'),
            ('application/pdf', b'PK\x03\x04not a PDF'),
            ('application/octet-stream', b'<script>alert(1)</script>'),
            ('text/plain', b'<!doctype html><html>'),
            ('text/plain', b'hello <html>world'),
            ('text/plain', b'abc\x00def'),
            ('text/plain', b'\xff invalid UTF-8'),
        ]
        for mime, body in cases:
            with self.subTest(mime=mime):
                with self.assertRaises(ValueError):
                    verify_prefix(mime, body)
        verify_prefix('text/plain', b'5 < 6 and x > 2; see <book>')
        self.assertIsNone(signature(b'<svg></svg>'))

    def test_text_stream_verifier_handles_split_utf8_and_bad_tails(self):
        check = text_stream_verifier(b'a' * 511 + b'\xc3')
        check(b'\xa9')
        check(b'', final=True)
        with self.assertRaises(ValueError):
            verify_prefix('text/plain', b'\xc3', final=True)
        check = text_stream_verifier(b'ok')
        with self.assertRaises(ValueError):
            check(b'\x00')
        check = text_stream_verifier(b'ok')
        with self.assertRaises(ValueError):
            check(b'\xff')
        check = text_stream_verifier(b'ok')
        check(b'\xc3')
        with self.assertRaises(ValueError):
            check(b'', final=True)

    def test_active_markup_is_detected_across_stream_chunks(self):
        prefix = b'a' * 511 + b'<'
        verify_prefix('text/plain', prefix)
        check = text_stream_verifier(prefix)
        with self.assertRaises(ValueError):
            check(b'html><script>alert(1)</script>')
        check = text_stream_verifier(b'plain text ')
        check(b'comparison 5 < 6; less than <book>')
        check(b' more text <sc')
        with self.assertRaises(ValueError):
            check(b'ript>alert(1)</script>')
        check = text_stream_verifier(b'ok')
        with self.assertRaises(ValueError):
            check(b'<HTML>')


if __name__ == '__main__':
    unittest.main()
