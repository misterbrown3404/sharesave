import io, struct, unittest, zipfile

from content import SUPPORTED_MIMES, signature, verify_prefix, text_stream_verifier, stream_verifier


def make_zip(entries, compression=zipfile.ZIP_DEFLATED, comment=b''):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=compression) as archive:
        for name, data in entries:
            archive.writestr(name, data)
        if comment:
            archive.comment = comment
    return buffer.getvalue()


def verify_zip_stream(doc, mime='application/zip', chunk=7):
    verify_prefix(mime, doc[:512])
    check = stream_verifier(doc[:min(chunk, len(doc))], mime, len(doc))
    for offset in range(min(chunk, len(doc)), len(doc), chunk):
        check(doc[offset:offset + chunk])
    check(b'', final=True)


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

    def test_zip_stream_verifier_accepts_valid_archives(self):
        doc = make_zip(
            [('hello.txt', b'hello world\n'), ('dir/', b''),
             ('dir/data.bin', bytes(range(256)) * 40), ('café.txt', 'café'.encode())],
            comment=b'note',
        )
        for split in range(len(doc) + 1):
            with self.subTest(split=split):
                check = stream_verifier(doc[:split], 'application/zip', len(doc))
                check(doc[split:], final=True)
        check = stream_verifier(b'', 'application/zip', len(doc))
        for byte in doc:
            check(bytes([byte]))
        check(b'', final=True)
        verify_zip_stream(make_zip([]), chunk=1)
        big = make_zip(
            [('large.bin', bytes((i * 7) % 251 for i in range(200000)))],
            compression=zipfile.ZIP_DEFLATED,
        )
        check = stream_verifier(b'', 'application/zip', len(big))
        for offset in range(0, len(big), 1024):
            check(big[offset:offset + 1024])
        check(b'', final=True)
        ooxml = [
            ('application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'word/document.xml'),
            ('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'xl/workbook.xml'),
            ('application/vnd.openxmlformats-officedocument.presentationml.presentation', 'ppt/presentation.xml'),
        ]
        for mime, required in ooxml:
            with self.subTest(mime=mime):
                package = make_zip([
                    ('[Content_Types].xml', b'<Types/>'), ('_rels/.rels', b'<Relationships/>'),
                    (required, b'<root/>'), ('docProps/app.xml', b'<Properties/>'),
                    ('word/media/image1.png', b'png'),
                ])
                verify_zip_stream(package, mime, chunk=5)

    def test_zip_stream_verifier_rejects_malformed_and_unsafe_archives(self):
        base = make_zip([('a.txt', b'hello')], compression=zipfile.ZIP_STORED)
        for doc, message in [(base[:-1], 'incomplete'), (base + b'x', 'trailing data')]:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    verify_zip_stream(doc, chunk=3)
        with self.assertRaisesRegex(ValueError, 'invalid record signature'):
            stream_verifier(b'NOPE', 'application/zip', len(base))
        encrypted = bytearray(base)
        struct.pack_into('<H', encrypted, 6, struct.unpack_from('<H', encrypted, 6)[0] | 1)
        descriptor = bytearray(base)
        struct.pack_into('<H', descriptor, 6, struct.unpack_from('<H', descriptor, 6)[0] | 8)
        unsupported_method = bytearray(base)
        struct.pack_into('<H', unsupported_method, 8, 99)
        zip64 = bytearray(base)
        struct.pack_into('<I', zip64, 18, 0xffffffff)
        too_large = bytearray(base)
        struct.pack_into('<I', too_large, 22, 64 * 1024 * 1024 + 1)
        central_mismatch = bytearray(base)
        central_at = base.rfind(b'PK\x01\x02')
        struct.pack_into('<I', central_mismatch, central_at + 16, 12345)
        bad_crc = bytearray(base)
        bad_crc[base.index(b'hello')] ^= 1
        corrupt_deflate = bytearray(make_zip([('a.txt', b'hello world ' * 20)]))
        corrupt_deflate[40] ^= 0xff
        cases = [
            (bytes(encrypted), 'encrypted entries'),
            (bytes(descriptor), 'data descriptors'),
            (bytes(unsupported_method), 'unsupported compression method'),
            (bytes(zip64), 'ZIP64 archives are not supported'),
            (bytes(too_large), 'entry is too large'),
            (bytes(central_mismatch), 'central directory does not match local headers'),
            (bytes(bad_crc), 'size or checksum does not match'),
            (bytes(corrupt_deflate), 'corrupt|does not match|exceeds its declared size'),
        ]
        for doc, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    verify_zip_stream(doc, chunk=5)
        for name in ['../evil.txt', '/abs.txt', 'dir\\..\\evil.txt', 'C:/evil.txt', 'a//b.txt']:
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, 'unsafe entry name'):
                    verify_zip_stream(make_zip([(name, b'x')]), chunk=5)
        with self.assertRaisesRegex(ValueError, 'duplicate entry names'):
            verify_zip_stream(make_zip([('a.txt', b'x'), ('A.TXT', b'y')]), chunk=5)
        for name in ['page.html', 'run.exe', 'script.js']:
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, 'executable or active entry'):
                    verify_zip_stream(make_zip([(name, b'x')]), chunk=5)
        with self.assertRaisesRegex(ValueError, 'compression ratio is too high'):
            verify_zip_stream(make_zip([('zeros.bin', b'\x00' * (2 * 1024 * 1024))]), chunk=4096)
        with self.assertRaisesRegex(ValueError, 'too many entries'):
            verify_zip_stream(make_zip([(f'f{i}.txt', b'') for i in range(2049)],
                                       compression=zipfile.ZIP_STORED), chunk=4096)
        docx_mime = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
        ooxml_cases = [
            ([('word/vbaProject.bin', b'x')], 'macros'),
            ([('word/vbaData.xml', b'x')], 'macros'),
            ([('word/activeX/activeX1.xml', b'x')], 'ActiveX or embedded'),
            ([('word/embeddings/oleObject1.bin', b'x')], 'ActiveX or embedded'),
            ([('word/media/payload.html', b'x')], 'executable or active part'),
        ]
        for extra, message in ooxml_cases:
            with self.subTest(message=message):
                package = make_zip([
                    ('[Content_Types].xml', b'<Types/>'),
                    ('word/document.xml', b'<root/>'),
                ] + extra)
                with self.assertRaisesRegex(ValueError, message):
                    verify_zip_stream(package, docx_mime, chunk=5)
        with self.assertRaisesRegex(ValueError, 'missing required document parts'):
            verify_zip_stream(make_zip([('[Content_Types].xml', b'<Types/>')]), docx_mime, chunk=5)
        with self.assertRaisesRegex(ValueError, 'missing required document parts'):
            verify_zip_stream(make_zip([
                ('[Content_Types].xml', b'<Types/>'), ('word/document.xml', b'<root/>'),
            ]), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', chunk=5)


if __name__ == '__main__':
    unittest.main()
