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

    def test_json_stream_verifier_accepts_valid_documents(self):
        doc = b'{"a":[1,2.5e-3,true,false,null,{"b":"c\\u00e9"}],"empty":{}}'
        for split in range(len(doc) + 1):
            with self.subTest(split=split):
                check = text_stream_verifier(b'', 'application/json')
                check(doc[:split])
                check(doc[split:], final=True)
        check = text_stream_verifier(b'', 'application/json')
        for byte in doc:
            check(bytes([byte]))
        check(b'', final=True)

    def test_json_stream_verifier_rejects_invalid_documents(self):
        cases = [
            b'', b'{"a":1,}', b'[1,]', b'{"a" 1}', b'{"a":1} x', b'{a:1}',
            b'{"a":"\x01"}', b'tru', b'01', b'{"a":1', b'"unterminated',
            b'{"a":"\\q"}', b'[1 2]', b'{"a":1}{"b":2}', b'[1,2',
        ]
        for body in cases:
            with self.subTest(body=body):
                check = text_stream_verifier(b'', 'application/json')
                with self.assertRaises(ValueError):
                    check(body, final=True)
        check = text_stream_verifier(b'', 'application/json')
        with self.assertRaises(ValueError):
            check(b'[' * 300 + b']' * 300, final=True)
        check = text_stream_verifier(b'', 'application/json')
        with self.assertRaises(ValueError):
            check(b'1' * 1025, final=True)
        check = text_stream_verifier(b'', 'application/json')
        check(b'1' * 1024, final=True)

    def test_csv_stream_verifier_accepts_valid_documents(self):
        cases = [
            b'', b'name,note\nAda,"hello, world"\nGrace,"line 1\nline 2"\n',
            b'a,b\r\n1,2\r\n', b'a,b\r\n"x\ry",z\r\n', b'"a""b",c\n"",d\n',
            b'a,b,\n1,2,\n', b'a\n\nb\n', b'\xef\xbb\xbfa,b\n1,2\n',
            b'a,b\n"x\ny",z\n', b'"a"',
        ]
        for body in cases:
            with self.subTest(body=body):
                for split in range(len(body) + 1):
                    check = text_stream_verifier(b'', 'text/csv')
                    check(body[:split])
                    check(body[split:], final=True)
        check = text_stream_verifier(b'', 'text/csv')
        for byte in b'a,b\r\n1,2\n':
            check(bytes([byte]))
        check(b'', final=True)

    def test_csv_stream_verifier_rejects_malformed_documents(self):
        cases = [
            (b'a,b\n1\n', 'different numbers of fields'),
            (b'a,b\n1,2,3\n', 'different numbers of fields'),
            (b'"a"b,c\n', 'after a closing quote'),
            (b'"a" ,b\n', 'after a closing quote'),
            (b'a"b,c\n', 'stray quote'),
            (b'"abc', 'unterminated'),
            (b'"a""', 'unterminated'),
            (b'a,b\r1,2\n', 'bare carriage return'),
            (b'a,b\r', 'without a line feed'),
        ]
        for body, message in cases:
            with self.subTest(body=body):
                with self.assertRaisesRegex(ValueError, message):
                    text_stream_verifier(b'', 'text/csv')(body, final=True)
        check = text_stream_verifier(b'a,b\n1', 'text/csv')
        with self.assertRaisesRegex(ValueError, 'different numbers of fields'):
            check(b',3,4\n', final=True)
        with self.assertRaisesRegex(ValueError, 'after a closing quote'):
            text_stream_verifier(b'a,b\n"x"y', 'text/csv')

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
