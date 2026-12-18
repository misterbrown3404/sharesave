import gzip, io, struct, tarfile, unittest, zipfile, zlib
from unittest.mock import patch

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


def make_gzip(payload, flags=0, extra=b'', name=b'', comment=b'', bad_hcrc=False):
    deflater = zlib.compressobj(6, zlib.DEFLATED, -15)
    body = deflater.compress(payload) + deflater.flush()
    header = bytearray(b'\x1f\x8b\x08' + bytes([flags]) + b'\x00\x00\x00\x00\x00\xff')
    if flags & 0x04:
        header += struct.pack('<H', len(extra)) + extra
    if flags & 0x08:
        header += name + b'\x00'
    if flags & 0x10:
        header += comment + b'\x00'
    if flags & 0x02:
        checksum = zlib.crc32(bytes(header)) & 0xffff
        if bad_hcrc:
            checksum ^= 1
        header += struct.pack('<H', checksum)
    return bytes(header) + body + struct.pack(
        '<II', zlib.crc32(payload) & 0xffffffff, len(payload) & 0xffffffff)


def verify_gzip_stream(doc, chunk=7):
    verify_prefix('application/gzip', doc[:512])
    check = stream_verifier(doc[:min(chunk, len(doc))], 'application/gzip', len(doc))
    for offset in range(min(chunk, len(doc)), len(doc), chunk):
        check(doc[offset:offset + chunk])
    check(b'', final=True)


def make_tar(entries, format=tarfile.USTAR_FORMAT, full=False):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w', format=format) as archive:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.mtime = 0
            if name.endswith('/'):
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                info.size = 0
                archive.addfile(info)
            else:
                info.mode = 0o644
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
    doc = buffer.getvalue()
    if full:
        return doc
    last = 0
    for offset in range(0, len(doc), 512):
        if any(doc[offset:offset + 512]):
            last = offset + 512
    return doc[:last + 1024] if last else doc[:1024]


def resign_tar_header(block):
    raw = bytearray(block)
    raw[148:156] = b' ' * 8
    checksum = sum(raw)
    raw[148:156] = ('%06o\x00 ' % checksum).encode()
    return bytes(raw)


def verify_tar_stream(doc, chunk=7, mime='application/x-tar'):
    verify_prefix(mime, doc[:512])
    check = stream_verifier(doc[:min(chunk, len(doc))], mime, len(doc))
    for offset in range(min(chunk, len(doc)), len(doc), chunk):
        check(doc[offset:offset + chunk])
    check(b'', final=True)


def png_chunk(ctype, data, bad_crc=False):
    crc = zlib.crc32(ctype + data) & 0xffffffff
    if bad_crc:
        crc ^= 1
    return struct.pack('>I', len(data)) + ctype + data + struct.pack('>I', crc)


def make_png(width=2, height=2, depth=8, color=2, interlace=0, compression=0,
             filter_method=0, before=b'', after=b'', idat=b'fake', split_idat=0,
             ihdr=None, plte=None, plte_data=None, image_data=True):
    out = b'\x89PNG\r\n\x1a\n'
    header = ihdr if ihdr is not None else struct.pack(
        '>IIBBBBB', width, height, depth, color, compression, filter_method, interlace)
    out += png_chunk(b'IHDR', header) + before
    if plte or (plte is None and color == 3):
        out += png_chunk(b'PLTE', plte_data if plte_data is not None else b'\x00\x00\x00\xff\xff\xff')
    if image_data:
        if split_idat and len(idat) > split_idat:
            for offset in range(0, len(idat), split_idat):
                out += png_chunk(b'IDAT', idat[offset:offset + split_idat])
        else:
            out += png_chunk(b'IDAT', idat)
    return out + after + png_chunk(b'IEND', b'')


def verify_png_stream(doc, chunk=7, mime='image/png'):
    verify_prefix(mime, doc[:512])
    check = stream_verifier(doc[:min(chunk, len(doc))], mime, len(doc))
    for offset in range(min(chunk, len(doc)), len(doc), chunk):
        check(doc[offset:offset + chunk])
    check(b'', final=True)


def gif_subblocks(data, block=3):
    out = bytearray()
    for offset in range(0, len(data), block):
        part = data[offset:offset + block]
        out.append(len(part))
        out.extend(part)
    return bytes(out) + b'\x00'


def gif_image(left=0, top=0, width=2, height=2, lct=None, lct_bits=0, lzw=2,
              data=b'abc', block=3):
    packed = (0x80 if lct is not None else 0) | (lct_bits & 7)
    out = struct.pack('<HHHHB', left, top, width, height, packed)
    if lct is not None:
        out += lct
    return b'\x2c' + out + bytes([lzw]) + gif_subblocks(data, block)


def make_gif(width=4, height=3, version=b'89a', gct=b'\x00' * 6, gct_bits=0,
             frames=None, extensions=b'', trailer=b'\x3b'):
    packed = (0x80 if gct is not None else 0) | (gct_bits & 7)
    out = b'GIF' + version + struct.pack('<HHBBB', width, height, packed, 0, 0)
    if gct is not None:
        out += gct
    if frames is None:
        frames = [gif_image(width=width, height=height)]
    return out + extensions + b''.join(frames) + trailer


def verify_gif_stream(doc, chunk=7, mime='image/gif'):
    verify_prefix(mime, doc[:512])
    check = stream_verifier(doc[:min(chunk, len(doc))], mime, len(doc))
    for offset in range(min(chunk, len(doc)), len(doc), chunk):
        check(doc[offset:offset + chunk])
    check(b'', final=True)


def jpeg_segment(marker, payload):
    return b'\xff' + bytes([marker]) + struct.pack('>H', len(payload) + 2) + payload


def jpeg_dqt(table_id=0, precision=0):
    if precision:
        values = b''.join(struct.pack('>H', 1 + index) for index in range(64))
    else:
        values = bytes(range(1, 65))
    return jpeg_segment(0xDB, bytes([(precision << 4) | table_id]) + values)


def jpeg_dht(table_class=0, table_id=0):
    counts = bytes([1]) + bytes(15)
    return jpeg_segment(0xC4, bytes([(table_class << 4) | table_id]) + counts + b'\x00')


def jpeg_sof(width=8, height=6, precision=8, marker=0xC0,
             components=((1, 0x11, 0), (2, 0x11, 0), (3, 0x11, 0))):
    payload = bytes([precision]) + struct.pack('>HHB', height, width, len(components))
    for component_id, sampling, table_id in components:
        payload += bytes([component_id, sampling, table_id])
    return jpeg_segment(marker, payload)


def jpeg_sos(component_ids=(1, 2, 3), tables=(0x00, 0x11, 0x11),
             ss=0, se=63, approx=0):
    payload = bytes([len(component_ids)])
    for component_id, table in zip(component_ids, tables):
        payload += bytes([component_id, table])
    return jpeg_segment(0xDA, payload + bytes([ss, se, approx]))


def make_jpeg(width=8, height=6, precision=8, sof_marker=0xC0,
              components=((1, 0x11, 0), (2, 0x11, 0), (3, 0x11, 0)),
              scans=None, before=b'', scan_data=b'\x12\x34\xff\x00\x56'):
    if scans is None:
        scans = [(jpeg_sos(tuple(c[0] for c in components)), scan_data)]
    out = (b'\xff\xd8' + before + jpeg_dqt(0) + jpeg_dht(0) + jpeg_dht(1, 0) +
           jpeg_sof(width=width, height=height, precision=precision,
                    marker=sof_marker, components=components))
    for sos, data in scans:
        out += sos + data
    return out + b'\xff\xd9'


def verify_jpeg_stream(doc, chunk=7, mime='image/jpeg'):
    verify_prefix(mime, doc[:512])
    check = stream_verifier(doc[:min(chunk, len(doc))], mime, len(doc))
    for offset in range(min(chunk, len(doc)), len(doc), chunk):
        check(doc[offset:offset + chunk])
    check(b'', final=True)


def webp_chunk(fourcc, payload):
    return fourcc + struct.pack('<I', len(payload)) + payload + (b'\x00' if len(payload) & 1 else b'')


def webp_doc(*chunks):
    body = b'WEBP' + b''.join(chunks)
    return b'RIFF' + struct.pack('<I', len(body)) + body


def vp8_payload(width=2, height=2, tail=b'x', first_part=4, key_frame=True,
                start=b'\x9d\x01\x2a'):
    tag = (first_part << 5) | 0x10 | (0 if key_frame else 1)
    return (tag.to_bytes(3, 'little') + start + struct.pack('<HH', width, height) +
            b'\x00' * first_part + tail)


def vp8l_payload(width=2, height=2, alpha=False, version=0, tail=b'x'):
    bits = (width - 1) | ((height - 1) << 14) | ((1 if alpha else 0) << 28) | (version << 29)
    return b'\x2f' + struct.pack('<I', bits) + tail


def vp8x_payload(flags, width=2, height=2, reserved=b'\x00\x00\x00'):
    return (bytes([flags]) + reserved + (width - 1).to_bytes(3, 'little') +
            (height - 1).to_bytes(3, 'little'))


def alph_payload(method=0, raw_len=0, extra=b'', pre=0, filt=0):
    return bytes([(pre << 4) | ((filt & 3) << 2) | method]) + bytes(raw_len) + extra


def anmf_payload(x=0, y=0, width=2, height=2, duration=100, flags=0, data=b''):
    return ((x // 2).to_bytes(3, 'little') + (y // 2).to_bytes(3, 'little') +
            (width - 1).to_bytes(3, 'little') + (height - 1).to_bytes(3, 'little') +
            int(duration).to_bytes(3, 'little') + bytes([flags]) + data)


def make_webp_simple(kind='vp8', width=2, height=2, tail=b'abc'):
    if kind == 'vp8':
        return webp_doc(webp_chunk(b'VP8 ', vp8_payload(width, height, tail=tail)))
    return webp_doc(webp_chunk(b'VP8L', vp8l_payload(width, height, tail=tail)))


def make_webp_extended(flags=0, width=2, height=2, chunks=()):
    return webp_doc(webp_chunk(b'VP8X', vp8x_payload(flags, width, height)), *chunks)


def verify_webp_stream(doc, chunk=7, mime='image/webp'):
    verify_prefix(mime, doc[:512])
    check = stream_verifier(doc[:min(chunk, len(doc))], mime, len(doc))
    for offset in range(min(chunk, len(doc)), len(doc), chunk):
        check(doc[offset:offset + chunk])
    check(b'', final=True)


def bmp_file(dib, palette=b'', masks=b'', gap=b'', pixels=b'', off_bits=None,
             file_size=None, reserved1=0, reserved2=0, signature=b'BM'):
    header_end = 14 + len(dib) + len(masks) + len(palette) + len(gap)
    declared_off = header_end if off_bits is None else off_bits
    total = header_end + len(pixels)
    declared_size = total if file_size is None else file_size
    return (signature + struct.pack('<IHHI', declared_size, reserved1, reserved2, declared_off) +
            dib + masks + palette + gap + pixels)


def make_bmp(width=2, height=1, bpp=24, planes=1, compression=0, dib_size=40,
             size_image=None, clr_used=0, palette=None, masks=None, alpha=None,
             pixels=None, gap=b'', off_bits=None, file_size=None,
             reserved1=0, reserved2=0):
    stride = ((width * bpp + 31) // 32) * 4
    required = stride * abs(height)
    extra_masks = b''
    if dib_size == 12:
        dib = struct.pack('<IHHHH', 12, width, height, planes, bpp)
        entries = (1 << bpp) if 0 < bpp <= 8 else 0
        entry_size = 3
    else:
        if compression == 3 and masks is None:
            masks = ((0x7c00, 0x03e0, 0x001f) if bpp == 16 else
                     (0x00ff0000, 0x0000ff00, 0x000000ff))
        dib = struct.pack('<IiiHHIIiiII', dib_size, width, height, planes, bpp,
                          compression, required if size_image is None else size_image,
                          2835, 2835, clr_used, 0)
        extra = b''
        if compression == 3:
            if dib_size == 40:
                extra_masks = struct.pack('<III', *masks)
            elif dib_size >= 52:
                extra = struct.pack('<III', *masks)
                if dib_size >= 56:
                    extra += struct.pack('<I', 0 if alpha is None else alpha)
        if len(extra) > dib_size - 40:
            raise ValueError('mask fields do not fit the DIB header')
        dib += extra + b'\x00' * (dib_size - 40 - len(extra))
        entries = clr_used or ((1 << bpp) if bpp <= 8 else 0)
        entry_size = 4
    if palette is None:
        palette = b'\x00' * (entries * entry_size)
    if pixels is None:
        pixels = b'\x00' * required
    return bmp_file(dib, palette=palette, masks=extra_masks, gap=gap, pixels=pixels,
                    off_bits=off_bits, file_size=file_size, reserved1=reserved1,
                    reserved2=reserved2)


def verify_bmp_stream(doc, chunk=7, mime='image/bmp'):
    verify_prefix(mime, doc[:512])
    check = stream_verifier(doc[:min(chunk, len(doc))], mime, len(doc))
    for offset in range(min(chunk, len(doc)), len(doc), chunk):
        check(doc[offset:offset + chunk])
    check(b'', final=True)


TIFF_TEST_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1,
                        8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4}


class TiffBlock:
    def __init__(self, index):
        self.index = index


def tiff_value_bytes(order, typ, values, block_offsets):
    def resolve(value):
        return block_offsets[value.index] if isinstance(value, TiffBlock) else value
    if isinstance(values, (bytes, bytearray)):
        return bytes(values)
    if typ == 2:
        return bytes(values)
    if typ in (1, 6, 7):
        return bytes(resolve(value) for value in values)
    if typ == 3:
        return struct.pack(order + str(len(values)) + 'H',
                           *[resolve(value) for value in values])
    if typ in (4, 13):
        return struct.pack(order + str(len(values)) + 'I',
                           *[resolve(value) for value in values])
    if typ == 8:
        return struct.pack(order + str(len(values)) + 'h',
                           *[resolve(value) for value in values])
    if typ == 9:
        return struct.pack(order + str(len(values)) + 'i',
                           *[resolve(value) for value in values])
    if typ == 11:
        return struct.pack(order + str(len(values)) + 'f',
                           *[resolve(value) for value in values])
    if typ == 12:
        return struct.pack(order + str(len(values)) + 'd',
                           *[resolve(value) for value in values])
    if typ in (5, 10):
        fmt = 'II' if typ == 5 else 'ii'
        return b''.join(struct.pack(order + fmt, resolve(a), resolve(b))
                        for a, b in values)
    raise ValueError('unsupported test TIFF type')


def tiff_document(directories, blocks=(), order='<', first_ifd=None,
                  trailing=b'', sort=True):
    normalized = []
    for directory in directories:
        if isinstance(directory, dict):
            item = dict(directory)
            item.setdefault('entries', [])
            item.setdefault('sort', sort)
        else:
            item = {'entries': list(directory), 'sort': sort}
        entries = list(item['entries'])
        if item['sort']:
            entries = sorted(entries, key=lambda entry: entry[0])
        item['entries'] = entries
        normalized.append(item)
    placeholder = [0] * len(blocks)
    current = 8
    ifd_offsets = []
    value_offsets = []
    for item in normalized:
        ifd_offsets.append(current)
        current += 2 + len(item['entries']) * 12 + 4
        offsets = []
        for _, typ, values in item['entries']:
            raw = tiff_value_bytes(order, typ, values, placeholder)
            if len(raw) > 4:
                current = (current + 1) // 2 * 2
                offsets.append(current)
                current += len(raw)
                current = (current + 1) // 2 * 2
            else:
                offsets.append(None)
        value_offsets.append(offsets)
    block_offsets = []
    for block in blocks:
        current = (current + 3) // 4 * 4
        block_offsets.append(current)
        current += len(block)
    out = bytearray(current + len(trailing))
    out[0:2] = b'II' if order == '<' else b'MM'
    first = (ifd_offsets[0] if ifd_offsets else 0) if first_ifd is None else first_ifd
    struct.pack_into(order + 'HI', out, 2, 42, first)
    for index, item in enumerate(normalized):
        entries = item['entries']
        offset = ifd_offsets[index]
        struct.pack_into(order + 'H', out, offset, len(entries))
        for entry_index, (tag, typ, values) in enumerate(entries):
            raw = tiff_value_bytes(order, typ, values, block_offsets)
            count = len(raw) // TIFF_TEST_TYPE_SIZES[typ]
            pos = offset + 2 + entry_index * 12
            struct.pack_into(order + 'HHI', out, pos, tag, typ, count)
            if len(raw) <= 4:
                out[pos + 8:pos + 12] = raw + b'\x00' * (4 - len(raw))
            else:
                value_offset = value_offsets[index][entry_index]
                struct.pack_into(order + 'I', out, pos + 8, value_offset)
                out[value_offset:value_offset + len(raw)] = raw
        following = item.get(
            'next', ifd_offsets[index + 1] if index + 1 < len(normalized) else 0)
        struct.pack_into(order + 'I', out, offset + 2 + len(entries) * 12, following)
    for block, offset in zip(blocks, block_offsets):
        out[offset:offset + len(block)] = block
    if trailing:
        out[current:] = trailing
    return bytes(out)


def make_tiff(width=2, height=1, samples=3, bits=8, compression=1,
              photometric=2, planar=1, rows_per_strip=None, tile=None,
              order='<', blocks=None, offsets=None, byte_counts=None,
              color_map=None, extra_samples=None, sample_format=None,
              predictor=None, extra_entries=(), drop_tags=(), trailing=b''):
    bits_list = list(bits) if isinstance(bits, (list, tuple)) else [bits] * samples
    tags = [
        (256, 3, [width]), (257, 3, [height]), (258, 3, bits_list),
        (259, 3, [compression]), (262, 3, [photometric]), (277, 3, [samples]),
    ]
    if color_map is not None:
        tags.append((320, 3, color_map))
    if extra_samples is not None:
        tags.append((338, 3, extra_samples))
    if sample_format is not None:
        tags.append((339, 3, sample_format))
    if predictor is not None:
        tags.append((317, 3, [predictor]))
    if planar != 1:
        tags.append((284, 3, [planar]))
    planes = 1 if planar == 1 else samples
    if tile is not None:
        tile_width, tile_length = tile
        tags.extend([(322, 3, [tile_width]), (323, 3, [tile_length])])
        across = (width + tile_width - 1) // tile_width
        down = (height + tile_length - 1) // tile_length
        expected = across * down * planes
        if blocks is None:
            blocks = [bytes([index + 1]) * 4 for index in range(expected)]
    else:
        if rows_per_strip is not None:
            tags.append((278, 3, [rows_per_strip]))
        rows_per_strip = rows_per_strip or height
        strips_per_plane = (height + rows_per_strip - 1) // rows_per_strip
        expected = strips_per_plane * planes
        if blocks is None:
            blocks = []
            for index in range(expected):
                if compression == 1:
                    if planar == 1:
                        strip_index = index
                        bits_per_pixel = sum(bits_list)
                    else:
                        strip_index = index % strips_per_plane
                        bits_per_pixel = bits_list[index // strips_per_plane]
                    rows = min(rows_per_strip, height - strip_index * rows_per_strip)
                    size = ((width * bits_per_pixel + 7) // 8) * rows
                else:
                    size = 4 + index
                blocks.append(bytes([(index * 37 + 11) & 255]) * size)
    if offsets is None:
        offsets = [TiffBlock(index) for index in range(len(blocks))]
    if byte_counts is None:
        byte_counts = [len(block) for block in blocks]
    if tile is not None:
        tags.extend([(324, 4, offsets), (325, 4, byte_counts)])
    else:
        tags.extend([(273, 4, offsets), (279, 4, byte_counts)])
    tags.extend(extra_entries)
    tags = [entry for entry in tags if entry[0] not in set(drop_tags)]
    return tiff_document([{'entries': tags}], blocks=blocks, order=order,
                         trailing=trailing)


def verify_tiff_stream(doc, chunk=7, mime='image/tiff'):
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

    def test_gzip_stream_verifier_accepts_valid_members_and_headers(self):
        small = gzip.compress(b'hello world\n')
        for split in range(len(small) + 1):
            with self.subTest(split=split):
                check = stream_verifier(small[:split], 'application/gzip', len(small))
                check(small[split:], final=True)
        check = stream_verifier(b'', 'application/gzip', len(small))
        for byte in small:
            check(bytes([byte]))
        check(b'', final=True)
        large = gzip.compress(b'a' * 100000)
        for chunk in (1, 2, 7, 64, 500, len(large)):
            with self.subTest(chunk=chunk):
                verify_gzip_stream(large, chunk=chunk)
        verify_gzip_stream(gzip.compress(b''), chunk=1)
        verify_gzip_stream(
            gzip.compress(b'one') + gzip.compress(b'') + gzip.compress(b'two' * 1000),
            chunk=11,
        )
        for flags, extra, name, comment in [
            (0x02, b'', b'', b''),
            (0x04, b'', b'', b''),
            (0x06, b'XYZ', b'', b''),
            (0x0E, b'extra', b'file.txt', b''),
            (0x1E, b'extra', b'file.txt', b'a comment'),
            (0x1F, b'extra', b'', b'a comment'),
        ]:
            with self.subTest(flags=flags):
                verify_gzip_stream(make_gzip(
                    b'payload', flags=flags, extra=extra, name=name, comment=comment,
                ), chunk=5)

    def test_gzip_stream_verifier_rejects_malformed_and_excessive_members(self):
        base = gzip.compress(b'hello world')
        truncated_head = base[:9]
        truncated_tail = base[:-1]
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            verify_gzip_stream(truncated_head, chunk=2)
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            verify_gzip_stream(truncated_tail, chunk=2)
        with self.assertRaises(ValueError):
            verify_gzip_stream(base + b'x', chunk=2)
        bad = bytearray(base)
        bad[-5] ^= 1
        with self.assertRaisesRegex(ValueError, 'size or checksum'):
            verify_gzip_stream(bytes(bad), chunk=3)
        bad = bytearray(base)
        bad[-1] ^= 1
        with self.assertRaisesRegex(ValueError, 'size or checksum'):
            verify_gzip_stream(bytes(bad), chunk=3)
        bad = bytearray(base)
        bad[2] = 9
        with self.assertRaisesRegex(ValueError, 'unsupported compression method'):
            verify_gzip_stream(bytes(bad), chunk=3)
        bad = bytearray(base)
        bad[3] |= 0x20
        with self.assertRaisesRegex(ValueError, 'reserved header flags'):
            verify_gzip_stream(bytes(bad), chunk=3)
        with self.assertRaisesRegex(ValueError, 'invalid member header'):
            verify_gzip_stream(gzip.compress(b'one') + b'not gzip data', chunk=4)
        with self.assertRaisesRegex(ValueError, 'header checksum'):
            verify_gzip_stream(make_gzip(b'x', flags=0x02, bad_hcrc=True), chunk=3)
        for flags in (0x08, 0x10):
            with self.subTest(flags=flags):
                with self.assertRaisesRegex(ValueError, 'header field is too long'):
                    verify_gzip_stream(make_gzip(b'x', flags=flags, name=b'a' * 4096,
                                                 comment=b'a' * 4096), chunk=7)
        too_many = b''.join(gzip.compress(b'x') for _ in range(1025))
        with self.assertRaisesRegex(ValueError, 'too many members'):
            verify_gzip_stream(too_many, chunk=1024)
        with self.assertRaisesRegex(ValueError, 'compression ratio is too high'):
            verify_gzip_stream(gzip.compress(b'\x00' * (2 * 1024 * 1024)), chunk=4096)
        with patch('content.GZIP_MAX_UNCOMPRESSED', 100000):
            with self.assertRaisesRegex(ValueError, 'expands beyond the allowed size'):
                verify_gzip_stream(gzip.compress(b'b' * 200000), chunk=4096)

    def test_tar_stream_verifier_accepts_valid_ustar_archives(self):
        compact = make_tar([
            ('a.txt', b'hello'), ('dir/', b''),
            ('dir/b.bin', bytes(range(256)) * 2), ('zero', b''),
        ])
        for split in range(len(compact) + 1):
            with self.subTest(split=split):
                check = stream_verifier(compact[:split], 'application/x-tar', len(compact))
                check(compact[split:], final=True)
        check = stream_verifier(b'', 'application/x-tar', len(compact))
        for byte in compact:
            check(bytes([byte]))
        check(b'', final=True)
        verify_tar_stream(make_tar([('a.txt', b'hello')]), chunk=1)
        verify_tar_stream(make_tar([('a.txt', b'hello')], full=True), chunk=777)
        verify_tar_stream(make_tar([('a.txt', b'hello')], format=tarfile.GNU_FORMAT), chunk=7)
        large = make_tar([('large.bin', bytes(range(256)) * 400)])
        for chunk in (512, 4096, 70000):
            with self.subTest(chunk=chunk):
                verify_tar_stream(large, chunk=chunk)
        empty = b'\x00' * 1024
        check = stream_verifier(empty[:100], 'application/x-tar', 1024)
        check(empty[100:], final=True)

    def test_tar_stream_verifier_rejects_malformed_and_unsafe_archives(self):
        base = make_tar([('a.txt', b'hello')])
        with self.assertRaisesRegex(ValueError, 'multiple of 512'):
            verify_tar_stream(base + b'x', chunk=512)
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            verify_tar_stream(base[:1024], chunk=512)
        with self.assertRaisesRegex(ValueError, 'end-of-archive marker'):
            verify_tar_stream(base[:-512], chunk=512)
        with self.assertRaisesRegex(ValueError, 'trailing data after its end-of-archive marker'):
            verify_tar_stream(base + b'X' * 512, chunk=512)
        bad = bytearray(base)
        bad[10] ^= 1
        with self.assertRaisesRegex(ValueError, 'header checksum'):
            verify_tar_stream(bytes(bad), chunk=512)
        bad = bytearray(base)
        header = bytearray(bad[:512])
        header[263:265] = b'99'
        bad[:512] = resign_tar_header(bytes(header))
        with self.assertRaisesRegex(ValueError, 'unsupported header format'):
            verify_tar_stream(bytes(bad), chunk=512)
        bad = bytearray(base)
        bad[124:136] = b'0000000x007\x00'
        bad[:512] = resign_tar_header(bad[:512])
        with self.assertRaisesRegex(ValueError, 'invalid size field'):
            verify_tar_stream(bytes(bad), chunk=512)
        bad = bytearray(base)
        bad[124:136] = b'00000004000\x00'
        bad[:512] = resign_tar_header(bad[:512])
        with self.assertRaisesRegex(ValueError, 'extends beyond the file'):
            verify_tar_stream(bytes(bad), chunk=512)
        bad = bytearray(base)
        bad[156:157] = b'2'
        bad[:512] = resign_tar_header(bad[:512])
        with self.assertRaisesRegex(ValueError, 'unsupported entry type'):
            verify_tar_stream(bytes(bad), chunk=512)
        bad = bytearray(make_tar([('dir/', b'')]))
        bad[124:136] = b'00000000005\x00'
        bad[:512] = resign_tar_header(bad[:512])
        with self.assertRaisesRegex(ValueError, 'directory entry has nonzero size'):
            verify_tar_stream(bytes(bad), chunk=512)
        bad = bytearray(make_tar([('a', b'hello')]))
        bad[512 + 5] = 1
        with self.assertRaisesRegex(ValueError, 'padding is not zero'):
            verify_tar_stream(bytes(bad), chunk=512)
        with self.assertRaisesRegex(ValueError, 'unsafe entry name'):
            bad = bytearray(make_tar([('a.txt', b'x')]))
            bad[0:5] = b'../ev'
            bad[:512] = resign_tar_header(bad[:512])
            verify_tar_stream(bytes(bad), chunk=512)
        for name in ['../evil.txt', '/abs.txt', 'dir/../x', 'a//b', 'C:/evil.txt', 'dir\\..\\x']:
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, 'unsafe entry name'):
                    verify_tar_stream(make_tar([(name, b'x')]), chunk=512)
        for name in ['page.html', 'run.exe', 'script.js']:
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, 'executable or active entry'):
                    verify_tar_stream(make_tar([(name, b'x')]), chunk=512)
        with self.assertRaisesRegex(ValueError, 'duplicate entry names'):
            verify_tar_stream(make_tar([('a.txt', b'x'), ('A.TXT', b'y')]), chunk=512)
        with patch('content.TAR_MAX_ENTRIES', 2):
            with self.assertRaisesRegex(ValueError, 'too many entries'):
                verify_tar_stream(make_tar([('a', b''), ('b', b''), ('c', b'')]), chunk=512)
        with patch('content.TAR_MAX_TOTAL_CONTENT', 3):
            with self.assertRaisesRegex(ValueError, 'content exceeds the allowed size'):
                verify_tar_stream(base, chunk=512)

    def test_png_stream_verifier_accepts_valid_chunks_and_dimensions(self):
        compact = make_png(
            idat=bytes(range(256)) * 2, split_idat=5,
            before=png_chunk(b'tEXt', b'k\x00v'),
            after=png_chunk(b'tIME', b'\x07\xe2\x01\x01\x00\x00\x00'))
        for split in range(len(compact) + 1):
            with self.subTest(split=split):
                check = stream_verifier(compact[:split], 'image/png', len(compact))
                check(compact[split:], final=True)
        check = stream_verifier(b'', 'image/png', len(compact))
        for byte in compact:
            check(bytes([byte]))
        check(b'', final=True)
        verify_png_stream(make_png(color=3, depth=1, plte_data=b'\x00\x00\x00\xff\xff\xff',
                                   idat=b'indexed'), chunk=1)
        verify_png_stream(make_png(color=0, depth=16, idat=b'gray'), chunk=777)
        verify_png_stream(make_png(width=16384, height=4096, idat=b'max'), chunk=7)
        verify_png_stream(make_png(idat=b'x' * 200000), chunk=100000)
        verify_png_stream(make_png(color=3, idat=b'palette'), chunk=11)

    def test_png_stream_verifier_rejects_malformed_and_oversized_images(self):
        base = make_png()
        with self.assertRaisesRegex(ValueError, 'trailing data'):
            verify_png_stream(base + b'x', chunk=7)
        for truncated in (base[:-1], base[:-12], base[:45]):
            with self.subTest(length=len(truncated)):
                with self.assertRaisesRegex(ValueError, 'incomplete|extends beyond'):
                    verify_png_stream(truncated, chunk=7)
        bad = bytearray(base)
        bad[-1] ^= 1
        with self.assertRaisesRegex(ValueError, 'chunk checksum'):
            verify_png_stream(bytes(bad), chunk=7)
        bad = bytearray(base)
        bad[8:12] = struct.pack('>I', 0x8000000d)
        with self.assertRaisesRegex(ValueError, 'invalid chunk length'):
            verify_png_stream(bytes(bad), chunk=7)
        bad = bytearray(base)
        bad[12:16] = b'IH1R'
        with self.assertRaisesRegex(ValueError, 'invalid chunk type'):
            verify_png_stream(bytes(bad), chunk=7)
        with self.assertRaisesRegex(ValueError, 'invalid reserved chunk-type bit'):
            verify_png_stream(make_png(before=png_chunk(b'text', b'x')), chunk=7)
        with self.assertRaisesRegex(ValueError, 'unsupported critical chunk'):
            verify_png_stream(make_png(before=png_chunk(b'ABCD', b'x')), chunk=7)
        sig = b'\x89PNG\r\n\x1a\n'
        header = png_chunk(b'IHDR', struct.pack('>IIBBBBB', 2, 2, 8, 2, 0, 0, 0))
        with self.assertRaisesRegex(ValueError, 'must start with IHDR'):
            verify_png_stream(sig + png_chunk(b'tEXt', b'a\x00b') + header +
                              png_chunk(b'IDAT', b'x') + png_chunk(b'IEND', b''), chunk=7)
        with self.assertRaisesRegex(ValueError, 'invalid IHDR length'):
            verify_png_stream(sig + png_chunk(b'IHDR', b'x' * 12) + png_chunk(b'IEND', b''))
        with self.assertRaisesRegex(ValueError, 'first and only header chunk'):
            verify_png_stream(base[:33] + header + base[33:], chunk=7)
        bad = bytearray(base)
        bad[33:37] = struct.pack('>I', 0x7ffffff0)
        with self.assertRaisesRegex(ValueError, 'extends beyond the file'):
            verify_png_stream(bytes(bad), chunk=7)
        for kwargs in [
            {'color': 2, 'depth': 4}, {'color': 1, 'depth': 8}, {'color': 5, 'depth': 8},
        ]:
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, 'color type or bit depth'):
                    verify_png_stream(make_png(**kwargs), chunk=7)
        for kwargs in [
            {'width': 0}, {'height': 0}, {'width': 16385}, {'height': 16385},
            {'width': 16384, 'height': 4097},
        ]:
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, 'dimensions are unsupported or too large'):
                    verify_png_stream(make_png(**kwargs), chunk=7)
        for kwargs in [
            {'compression': 1}, {'filter_method': 1}, {'interlace': 2},
        ]:
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, 'unsupported IHDR parameters'):
                    verify_png_stream(make_png(**kwargs), chunk=7)
        with self.assertRaisesRegex(ValueError, 'must be consecutive'):
            verify_png_stream(make_png(after=png_chunk(b'tEXt', b'a\x00b') +
                                       png_chunk(b'IDAT', b'y')), chunk=7)
        with self.assertRaisesRegex(ValueError, 'missing PLTE before IDAT'):
            verify_png_stream(make_png(color=3, plte=False), chunk=7)
        with self.assertRaisesRegex(ValueError, 'not allowed for grayscale'):
            verify_png_stream(make_png(color=0, plte=True), chunk=7)
        with self.assertRaisesRegex(ValueError, 'duplicated or appears after IDAT'):
            verify_png_stream(make_png(color=3, before=png_chunk(b'PLTE', b'\x00' * 6)), chunk=7)
        with self.assertRaisesRegex(ValueError, 'duplicated or appears after IDAT'):
            verify_png_stream(make_png(after=png_chunk(b'PLTE', b'\x00' * 6)), chunk=7)
        for data in (b'', b'\x00\x00', b'\x00' * 771):
            with self.subTest(plte_length=len(data)):
                with self.assertRaisesRegex(ValueError, 'invalid PLTE length'):
                    verify_png_stream(make_png(before=png_chunk(b'PLTE', data)), chunk=7)
        with self.assertRaisesRegex(ValueError, 'palette has too many entries'):
            verify_png_stream(make_png(color=3, depth=1, plte_data=b'\x00' * 9), chunk=7)
        with self.assertRaisesRegex(ValueError, 'missing image data'):
            verify_png_stream(make_png(image_data=False), chunk=7)
        with self.assertRaisesRegex(ValueError, 'invalid IEND length'):
            verify_png_stream(base[:-12] + png_chunk(b'IEND', b'x'), chunk=7)
        with patch('content.PNG_MAX_CHUNKS', 2):
            with self.assertRaisesRegex(ValueError, 'too many chunks'):
                verify_png_stream(base, chunk=7)

    def test_gif_stream_verifier_accepts_valid_frames_extensions_and_palettes(self):
        extensions = (
            b'\x21\xf9\x04\x00\x00\x00\x00\x00' +
            b'\x21\xff\x0bNETSCAPE2.0' + gif_subblocks(b'\x01\x00\x00', 3) +
            b'\x21\xfe' + gif_subblocks(b'hi', 1) +
            b'\x21\x01\x0c' + b'\x00' * 12 + gif_subblocks(b'plain', 2))
        compact = make_gif(extensions=extensions, frames=[
            gif_image(width=2, height=2, data=b'abcde', block=2),
            gif_image(left=1, top=1, width=2, height=2, lct=b'\x00' * 12, lct_bits=1,
                      lzw=8, data=bytes(range(64)), block=7),
        ])
        for split in range(len(compact) + 1):
            with self.subTest(split=split):
                check = stream_verifier(compact[:split], 'image/gif', len(compact))
                check(compact[split:], final=True)
        check = stream_verifier(b'', 'image/gif', len(compact))
        for byte in compact:
            check(bytes([byte]))
        check(b'', final=True)
        verify_gif_stream(make_gif(version=b'87a'), chunk=1)
        verify_gif_stream(make_gif(width=8192, height=8192, frames=[
            gif_image(width=8192, height=8192, data=b'x')]), chunk=64)
        verify_gif_stream(make_gif(gct=None, frames=[
            gif_image(width=4, height=3, lct=b'\x04\x05\x06\x07\x08\x09', data=b'x')]),
            chunk=3)
        verify_gif_stream(make_gif(frames=[
            gif_image(width=4, height=3, data=bytes(range(256)) * 2, block=255)]), chunk=700)

    def test_gif_stream_verifier_rejects_malformed_and_unsafe_gifs(self):
        base = make_gif()
        with self.assertRaisesRegex(ValueError, 'trailing data'):
            verify_gif_stream(base + b'x', chunk=7)
        for truncated in (base[:-1], base[:-4], base[:10], base[:15], base[:13]):
            with self.subTest(length=len(truncated)):
                with self.assertRaisesRegex(ValueError, 'incomplete'):
                    verify_gif_stream(truncated, chunk=7)
        with self.assertRaisesRegex(ValueError, 'invalid block introducer'):
            verify_gif_stream(make_gif(trailer=b'\x99\x3b'), chunk=7)
        for width, height in [(0, 3), (4, 0), (8192, 8193)]:
            with self.subTest(width=width, height=height):
                with self.assertRaisesRegex(ValueError, 'dimensions are unsupported or too large'):
                    verify_gif_stream(make_gif(width=width, height=height), chunk=7)
        with self.assertRaisesRegex(ValueError, 'contains no image frames'):
            verify_gif_stream(make_gif(frames=[]), chunk=7)
        for frame in [
            gif_image(width=0, height=1), gif_image(width=1, height=0),
            gif_image(left=3, top=0, width=2, height=2),
            gif_image(left=0, top=2, width=2, height=2),
        ]:
            with self.subTest(frame=frame[:9]):
                with self.assertRaisesRegex(ValueError, 'image frame is empty or outside'):
                    verify_gif_stream(make_gif(frames=[frame]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'missing a color table'):
            verify_gif_stream(make_gif(gct=None), chunk=7)
        for minimum in (0, 1, 9, 255):
            with self.subTest(minimum=minimum):
                with self.assertRaisesRegex(ValueError, 'LZW minimum code size'):
                    verify_gif_stream(make_gif(frames=[
                        gif_image(width=4, height=3, lzw=minimum)]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'has no data sub-blocks'):
            verify_gif_stream(make_gif(frames=[
                gif_image(width=4, height=3, data=b'')]), chunk=7)
        with patch('content.GIF_MAX_FRAMES', 2):
            with self.assertRaisesRegex(ValueError, 'too many image frames'):
                verify_gif_stream(make_gif(frames=[
                    gif_image(width=4, height=3) for _ in range(3)]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'unsupported extension block'):
            verify_gif_stream(make_gif(extensions=b'\x21\x99\x00'), chunk=7)
        for bad_gce in [
            b'\x21\xf9\x04\x00\x00\x00\x00\x01',
            b'\x21\xf9\x03\x00\x00\x00\x00\x00',
        ]:
            with self.subTest(gce=bad_gce):
                with self.assertRaisesRegex(ValueError, 'malformed graphic control extension'):
                    verify_gif_stream(make_gif(extensions=bad_gce), chunk=7)
        for bad_header in [b'\x21\xff\x0a' + b'x' * 10, b'\x21\x01\x0b' + b'x' * 11]:
            with self.subTest(header=bad_header[:3]):
                with self.assertRaisesRegex(ValueError, 'malformed extension header'):
                    verify_gif_stream(make_gif(extensions=bad_header), chunk=7)
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            verify_gif_stream(make_gif(frames=[], extensions=b'\x21\xf9\x04\x00\x00',
                                       trailer=b''), chunk=7)

    def test_jpeg_stream_verifier_accepts_valid_frames_tables_and_scans(self):
        app0 = jpeg_segment(0xE0, b'JFIF\x00' + b'\x00' * 9)
        comment = jpeg_segment(0xFE, b'comment')
        empty_comment = jpeg_segment(0xFE, b'')
        dri = jpeg_segment(0xDD, struct.pack('>H', 4))
        compact = make_jpeg(
            width=32, height=24, before=app0 + comment + empty_comment + dri,
            scan_data=b'\x12\x34\xff\x00\x56\xff\xd0\x78\xff\xd7')
        for split in range(len(compact) + 1):
            with self.subTest(split=split):
                check = stream_verifier(compact[:split], 'image/jpeg', len(compact))
                check(compact[split:], final=True)
        check = stream_verifier(b'', 'image/jpeg', len(compact))
        for byte in compact:
            check(bytes([byte]))
        check(b'', final=True)
        both_tables = (
            jpeg_segment(0xDB, b'\x00' + bytes(range(1, 65)) +
                         b'\x11' + b''.join(struct.pack('>H', index + 1) for index in range(64))) +
            jpeg_segment(0xC4, b'\x00' + bytes([1]) + bytes(15) + b'\x00' +
                         b'\x10' + bytes([1]) + bytes(15) + b'\x00'))
        verify_jpeg_stream(make_jpeg(before=both_tables), chunk=1)
        verify_jpeg_stream(make_jpeg(
            precision=12, sof_marker=0xC1, components=((1, 0x11, 0),),
            scans=[(jpeg_sos((1,), (0x00,)), b'\xff\x00\x01')]), chunk=3)
        progressive = (
            b'\xff\xd8' + jpeg_dqt(0) + jpeg_dht(0) + jpeg_dht(1, 0) +
            jpeg_sof(marker=0xC2) +
            jpeg_sos((1,), (0x00,), ss=0, se=0, approx=1) + b'abc\xff\x00' +
            jpeg_dht(1, 0) +
            jpeg_sos((1,), (0x10,), ss=1, se=63, approx=0) + b'\xff\xd0\xff\xd9')
        verify_jpeg_stream(progressive, chunk=5)
        verify_jpeg_stream(make_jpeg(width=16384, height=4096, components=((1, 0x11, 0),)), chunk=11)
        verify_jpeg_stream(make_jpeg(components=((1, 0x22, 0), (2, 0x11, 0), (3, 0x11, 0))), chunk=64)

    def test_jpeg_stream_verifier_rejects_malformed_and_unsupported_streams(self):
        base = make_jpeg()
        with self.assertRaisesRegex(ValueError, 'trailing data'):
            verify_jpeg_stream(base + b'x', chunk=7)
        for truncated in (base[:-1], base[:-2], base[:3]):
            with self.subTest(length=len(truncated)):
                with self.assertRaisesRegex(ValueError, 'incomplete'):
                    verify_jpeg_stream(truncated, chunk=7)
        with self.assertRaisesRegex(ValueError, 'segment extends beyond the file'):
            verify_jpeg_stream(base[:25], chunk=7)
        with self.assertRaisesRegex(ValueError, 'expected a marker prefix'):
            verify_jpeg_stream(b'\xff\xd8' + jpeg_dqt(0) + b'X' + base[2:], chunk=7)
        with self.assertRaisesRegex(ValueError, 'invalid stuffed marker byte'):
            verify_jpeg_stream(b'\xff\xd8\xff\x00' + base[2:], chunk=7)
        with self.assertRaisesRegex(ValueError, 'duplicate start marker'):
            verify_jpeg_stream(b'\xff\xd8\xff\xd8' + base[2:], chunk=7)
        with self.assertRaisesRegex(ValueError, 'unexpected restart marker'):
            verify_jpeg_stream(b'\xff\xd8\xff\xd0' + base[2:], chunk=7)
        for marker in (0xC3, 0xCC, 0xDC, 0xDE, 0xC8):
            with self.subTest(marker=marker):
                with self.assertRaisesRegex(ValueError, 'unsupported marker'):
                    verify_jpeg_stream(b'\xff\xd8\xff' + bytes([marker]) + b'\x00\x02', chunk=7)
        with self.assertRaisesRegex(ValueError, 'multiple frames'):
            verify_jpeg_stream(
                b'\xff\xd8' + jpeg_dqt(0) + jpeg_dht(0) + jpeg_sof() + jpeg_sof() +
                jpeg_sos() + b'x\xff\xd9', chunk=7)
        for sof in [
            jpeg_segment(0xC0, b'\x08\x00\x03\x00\x04\x03'),
            jpeg_segment(0xC0, b'\x08\x00\x03\x00\x04\x03' + b'\x01\x11\x00' * 4),
        ]:
            with self.subTest(sof=sof[:12]):
                with self.assertRaisesRegex(ValueError, 'frame header length'):
                    verify_jpeg_stream(b'\xff\xd8' + jpeg_dqt(0) + jpeg_dht(0) + sof +
                                       jpeg_sos() + b'x\xff\xd9', chunk=7)
        for width, height in [(0, 6), (8, 0), (16385, 1), (16384, 4097)]:
            with self.subTest(width=width, height=height):
                with self.assertRaisesRegex(ValueError, 'dimensions are unsupported or too large'):
                    verify_jpeg_stream(make_jpeg(width=width, height=height), chunk=7)
        with self.assertRaisesRegex(ValueError, 'unsupported sample precision'):
            verify_jpeg_stream(make_jpeg(precision=10), chunk=7)
        for components in [
            (), ((1, 0x11, 0), (2, 0x11, 0), (3, 0x11, 0), (4, 0x11, 0), (5, 0x11, 0)),
        ]:
            with self.subTest(count=len(components)):
                with self.assertRaisesRegex(ValueError, 'unsupported component count'):
                    verify_jpeg_stream(make_jpeg(components=components), chunk=7)
        for components, message in [
            (((1, 0x11, 0), (1, 0x11, 0)), 'duplicate frame components'),
            (((1, 0x10, 0),), 'invalid component sampling'),
            (((1, 0x51, 0),), 'invalid component sampling'),
            (((1, 0x11, 4),), 'invalid quantization table id'),
        ]:
            with self.subTest(components=components):
                with self.assertRaisesRegex(ValueError, message):
                    verify_jpeg_stream(make_jpeg(components=components), chunk=7)
        with self.assertRaisesRegex(ValueError, 'empty quantization table'):
            verify_jpeg_stream(make_jpeg(before=jpeg_segment(0xDB, b'')), chunk=7)
        for payload in [b'\x20' + bytes(64), b'\x04' + bytes(64)]:
            with self.subTest(dqt=payload[:1]):
                with self.assertRaisesRegex(ValueError, 'invalid quantization table header'):
                    verify_jpeg_stream(make_jpeg(before=jpeg_segment(0xDB, payload)), chunk=7)
        with self.assertRaisesRegex(ValueError, 'invalid quantization table length'):
            verify_jpeg_stream(make_jpeg(before=jpeg_segment(0xDB, b'\x00' + bytes(63))), chunk=7)
        with self.assertRaisesRegex(ValueError, 'empty Huffman table'):
            verify_jpeg_stream(make_jpeg(before=jpeg_segment(0xC4, b'')), chunk=7)
        for payload in [b'\x20\x01' + bytes(15) + b'\x00', b'\x04\x01' + bytes(15) + b'\x00',
                        b'\x00' + bytes(16), b'\x00\x64' + bytes(15) + b'\x00']:
            with self.subTest(dht=payload[:2]):
                with self.assertRaisesRegex(ValueError, 'invalid Huffman table'):
                    verify_jpeg_stream(make_jpeg(before=jpeg_segment(0xC4, payload)), chunk=7)
        with self.assertRaisesRegex(ValueError, 'invalid restart interval'):
            verify_jpeg_stream(make_jpeg(before=jpeg_segment(0xDD, b'\x00')), chunk=7)
        with self.assertRaisesRegex(ValueError, 'segment extends beyond the file'):
            verify_jpeg_stream(b'\xff\xd8\xff\xe0' + struct.pack('>H', 500) + b'x', chunk=7)
        with self.assertRaisesRegex(ValueError, 'invalid segment length'):
            verify_jpeg_stream(b'\xff\xd8\xff\xe0\x00\x01' + b'\xff\xd9', chunk=7)
        with self.assertRaisesRegex(ValueError, 'scan data before its frame header'):
            verify_jpeg_stream(b'\xff\xd8' + jpeg_dqt(0) + jpeg_sos() + b'x\xff\xd9', chunk=7)
        with self.assertRaisesRegex(ValueError, 'missing a frame or scan'):
            verify_jpeg_stream(make_jpeg(scans=[]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'missing a frame or scan'):
            verify_jpeg_stream(b'\xff\xd8\xff\xd9', chunk=7)
        for payload in [
            b'\x01\x01\x00\x00',
            b'\x00\x00\x3f\x00',
            b'\x01\x01\x00\x00\x3f\x00\x3f',
        ]:
            with self.subTest(sos=payload[:3]):
                with self.assertRaisesRegex(ValueError, 'invalid scan header length'):
                    verify_jpeg_stream(make_jpeg(scans=[
                        (jpeg_segment(0xDA, payload), b'x')]), chunk=7)
        for ids, tables in [((9,), (0x00,)), ((1, 1), (0x00, 0x00))]:
            with self.subTest(ids=ids):
                with self.assertRaisesRegex(ValueError, 'unknown or duplicate component'):
                    verify_jpeg_stream(make_jpeg(scans=[
                        (jpeg_sos(ids, tables), b'x')]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'invalid Huffman table selector'):
            verify_jpeg_stream(make_jpeg(scans=[
                (jpeg_sos((1,), (0x40,)), b'x')]), chunk=7)
        for kwargs in [{'ss': 10, 'se': 5}, {'ss': 0, 'se': 64}, {'approx': 0xE0},
                       {'approx': 0x0E}]:
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, 'invalid scan spectral parameters'):
                    verify_jpeg_stream(make_jpeg(scans=[
                        (jpeg_sos((1,), (0x00,), **kwargs), b'x')]), chunk=7)
        for data in [b'abc\xff\xc8', b'abc\xff\xd8', b'abc\xff\x00\xff\xd9']:
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    verify_jpeg_stream(make_jpeg(scans=[
                        (jpeg_sos(), data)]), chunk=7)

    def test_webp_stream_verifier_accepts_simple_extended_and_animated_files(self):
        simple_lossy = webp_doc(webp_chunk(b'VP8 ', vp8_payload(3, 2, tail=b'abcd', first_part=2)))
        simple_lossless = webp_doc(webp_chunk(b'VP8L', vp8l_payload(5, 4, alpha=True, tail=b'z')))
        for doc in (simple_lossy, simple_lossless):
            for split in range(len(doc) + 1):
                with self.subTest(split=split, length=len(doc)):
                    check = stream_verifier(doc[:split], 'image/webp', len(doc))
                    check(doc[split:], final=True)
            check = stream_verifier(b'', 'image/webp', len(doc))
            for byte in doc:
                check(bytes([byte]))
            check(b'', final=True)
            verify_webp_stream(doc, chunk=1)
        flags = 0x20 | 0x10 | 0x08 | 0x04
        extended = webp_doc(
            webp_chunk(b'VP8X', vp8x_payload(flags, 4, 2)),
            webp_chunk(b'ICCP', b'profile'),
            webp_chunk(b'ALPH', alph_payload(0, raw_len=8, pre=1, filt=3)),
            webp_chunk(b'VP8 ', vp8_payload(4, 2, tail=b'qq', first_part=1)),
            webp_chunk(b'EXIF', b'exif-data'),
            webp_chunk(b'XMP ', b'xmp'),
            webp_chunk(b'ZZZZ', b'unknown'),
        )
        for split in range(len(extended) + 1):
            with self.subTest(extended_split=split):
                check = stream_verifier(extended[:split], 'image/webp', len(extended))
                check(extended[split:], final=True)
        verify_webp_stream(extended, chunk=3)
        vp8l_ext = webp_doc(
            webp_chunk(b'VP8X', vp8x_payload(0x10, 2, 2)),
            webp_chunk(b'ALPH', alph_payload(1, extra=b'xy')),
            webp_chunk(b'VP8L', vp8l_payload(2, 2, alpha=True)),
        )
        verify_webp_stream(vp8l_ext, chunk=2)
        anim = webp_doc(
            webp_chunk(b'VP8X', vp8x_payload(0x20 | 0x10 | 0x08 | 0x02, 8, 6)),
            webp_chunk(b'ICCP', b'icc'),
            webp_chunk(b'ANIM', struct.pack('<IH', 0, 0)),
            webp_chunk(b'ANMF', anmf_payload(0, 0, 4, 3, flags=0x03, data=(
                webp_chunk(b'ALPH', alph_payload(0, raw_len=12)) +
                webp_chunk(b'VP8 ', vp8_payload(4, 3, tail=b'f', first_part=0)) +
                webp_chunk(b'JUNK', b'nested')))),
            webp_chunk(b'ANMF', anmf_payload(2, 2, 4, 4, flags=0x02, data=(
                webp_chunk(b'VP8L', vp8l_payload(4, 4, alpha=True, tail=b'g'))))),
            webp_chunk(b'EXIF', b'e'),
        )
        for split in range(len(anim) + 1):
            with self.subTest(anim_split=split):
                check = stream_verifier(anim[:split], 'image/webp', len(anim))
                check(anim[split:], final=True)
        verify_webp_stream(anim, chunk=5)
        verify_webp_stream(make_webp_simple('vp8', 16383, 4096), chunk=11)
        verify_webp_stream(make_webp_simple('vp8l', 16384, 4096), chunk=11)
        verify_webp_stream(webp_doc(
            webp_chunk(b'VP8X', vp8x_payload(0, 16384, 4096)),
            webp_chunk(b'VP8L', vp8l_payload(16384, 4096, tail=b''))), chunk=64)

    def test_webp_stream_verifier_rejects_malformed_and_unsupported_files(self):
        base = make_webp_simple()
        with self.assertRaisesRegex(ValueError, 'RIFF size does not match'):
            verify_webp_stream(base + b'\x00', chunk=7)
        with self.assertRaisesRegex(ValueError, 'RIFF size is invalid'):
            verify_webp_stream(b'RIFF' + struct.pack('<I', 13) + b'WEBP' + b'x' * 9, chunk=7)
        check = stream_verifier(base[:-1], 'image/webp', len(base))
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            check(b'', final=True)
        check = stream_verifier(b'RIFF\x10', 'image/webp', 20)
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            check(b'', final=True)
        with self.assertRaisesRegex(ValueError, 'unsupported first chunk'):
            verify_webp_stream(webp_doc(webp_chunk(b'JUNK', b'x')), chunk=7)
        with self.assertRaisesRegex(ValueError, 'simple format contains trailing data or extra chunks'):
            verify_webp_stream(webp_doc(webp_chunk(b'VP8 ', vp8_payload()),
                                        webp_chunk(b'EXIF', b'x')), chunk=7)
        with self.assertRaisesRegex(ValueError, 'image chunk is too short'):
            verify_webp_stream(webp_doc(webp_chunk(b'VP8 ', b'12345')), chunk=7)
        for payload in (vp8x_payload(0)[:9], vp8x_payload(0) + b'x'):
            with self.subTest(payload_len=len(payload)):
                with self.assertRaisesRegex(ValueError, 'VP8X chunk has an invalid length'):
                    verify_webp_stream(webp_doc(webp_chunk(b'VP8X', payload)), chunk=7)
        for flags in (0x40, 0x01, 0x80):
            with self.subTest(flags=flags):
                with self.assertRaisesRegex(ValueError, 'VP8X reserved bits are set'):
                    verify_webp_stream(webp_doc(
                        webp_chunk(b'VP8X', vp8x_payload(flags))), chunk=7)
        with self.assertRaisesRegex(ValueError, 'VP8X reserved bytes are nonzero'):
            verify_webp_stream(webp_doc(
                webp_chunk(b'VP8X', vp8x_payload(0, reserved=b'\x00\x01\x00'))), chunk=7)
        for width, height in [(16385, 1), (1, 16385), (16384, 4097)]:
            with self.subTest(width=width, height=height):
                with self.assertRaisesRegex(ValueError, 'dimensions are unsupported or too large'):
                    verify_webp_stream(webp_doc(
                        webp_chunk(b'VP8X', vp8x_payload(0, width, height))), chunk=7)
        vp8l_chunk = webp_chunk(b'VP8L', vp8l_payload(2, 2))
        for flags, chunks, message in [
            (0x20, [vp8l_chunk], 'missing its ICCP chunk'),
            (0x08, [vp8l_chunk], 'missing its EXIF chunk'),
            (0x04, [vp8l_chunk], 'missing its XMP chunk'),
            (0x02, [], 'animated image is missing ANIM'),
            (0, [webp_chunk(b'ICCP', b'i'), vp8l_chunk], 'ICCP without the ICC flag'),
            (0, [webp_chunk(b'EXIF', b'e'), vp8l_chunk], 'EXIF without the EXIF flag'),
            (0, [webp_chunk(b'XMP ', b'x'), vp8l_chunk], 'XMP without the XMP flag'),
            (0, [webp_chunk(b'ANIM', struct.pack('<IH', 0, 0)), vp8l_chunk],
             'ANIM without the animation flag'),
        ]:
            with self.subTest(flags=flags, chunks=len(chunks)):
                with self.assertRaisesRegex(ValueError, message):
                    verify_webp_stream(make_webp_extended(flags, 2, 2, chunks), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ANIM chunk has an invalid length'):
            verify_webp_stream(make_webp_extended(
                0x02, 2, 2, [webp_chunk(b'ANIM', b'12345')]), chunk=7)
        anim = webp_chunk(b'ANIM', struct.pack('<IH', 0, 0))
        with self.assertRaisesRegex(ValueError, 'animated image contains no frames'):
            verify_webp_stream(make_webp_extended(0x02, 2, 2, [anim]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ANMF without the animation flag'):
            verify_webp_stream(make_webp_extended(
                0, 2, 2, [webp_chunk(b'ANMF', anmf_payload(data=vp8l_chunk))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ANMF chunk appears before ANIM'):
            verify_webp_stream(make_webp_extended(
                0x02, 2, 2, [webp_chunk(b'ANMF', anmf_payload(data=vp8l_chunk))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'multiple ANIM chunks'):
            verify_webp_stream(make_webp_extended(0x02, 2, 2, [anim, anim]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'multiple ICCP chunks'):
            verify_webp_stream(make_webp_extended(
                0x20, 2, 2, [webp_chunk(b'ICCP', b'a'), webp_chunk(b'ICCP', b'b'),
                             vp8l_chunk]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ICCP chunk appears after image data'):
            verify_webp_stream(make_webp_extended(
                0x20, 2, 2, [vp8l_chunk, webp_chunk(b'ICCP', b'a')]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'multiple EXIF chunks'):
            verify_webp_stream(make_webp_extended(
                0x08, 2, 2, [vp8l_chunk, webp_chunk(b'EXIF', b'a'),
                             webp_chunk(b'EXIF', b'b')]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'multiple XMP chunks'):
            verify_webp_stream(make_webp_extended(
                0x04, 2, 2, [vp8l_chunk, webp_chunk(b'XMP ', b'a'),
                             webp_chunk(b'XMP ', b'b')]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ALPH without the alpha flag'):
            verify_webp_stream(make_webp_extended(
                0, 2, 2, [webp_chunk(b'ALPH', alph_payload(0, raw_len=4)), vp8l_chunk]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'multiple ALPH chunks'):
            verify_webp_stream(make_webp_extended(
                0x10, 2, 2, [webp_chunk(b'ALPH', alph_payload(0, raw_len=4)),
                             webp_chunk(b'ALPH', alph_payload(0, raw_len=4)), vp8l_chunk]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ALPH chunk appears after image data'):
            verify_webp_stream(make_webp_extended(
                0x10, 2, 2, [vp8l_chunk, webp_chunk(b'ALPH', alph_payload(0, raw_len=4))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ALPH chunk is too short'):
            verify_webp_stream(make_webp_extended(
                0x10, 2, 2, [webp_chunk(b'ALPH', b''), vp8l_chunk]), chunk=7)
        for info_byte, message in [(0x40, 'ALPH reserved bits are set'),
                                   (0x20, 'ALPH preprocessing is unsupported'),
                                   (0x02, 'ALPH compression method is unsupported')]:
            with self.subTest(info=info_byte):
                with self.assertRaisesRegex(ValueError, message):
                    verify_webp_stream(make_webp_extended(
                        0x10, 2, 2, [webp_chunk(b'ALPH', bytes([info_byte]) + b'1234'),
                                     vp8l_chunk]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ALPH raw data size does not match'):
            verify_webp_stream(make_webp_extended(
                0x10, 2, 2, [webp_chunk(b'ALPH', alph_payload(0, raw_len=3)),
                             vp8l_chunk]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ALPH compressed data is empty'):
            verify_webp_stream(make_webp_extended(
                0x10, 2, 2, [webp_chunk(b'ALPH', alph_payload(1)),
                             vp8l_chunk]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'animated image contains top-level image data'):
            verify_webp_stream(make_webp_extended(0x02, 2, 2, [anim, vp8l_chunk]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'animated image contains top-level alpha data'):
            verify_webp_stream(make_webp_extended(
                0x12, 2, 2, [anim, webp_chunk(b'ALPH', alph_payload(0, raw_len=4)),
                             vp8l_chunk]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'misplaced or duplicate VP8X chunk'):
            verify_webp_stream(make_webp_extended(
                0, 2, 2, [webp_chunk(b'VP8X', vp8x_payload(0)), vp8l_chunk]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'multiple image bitstreams'):
            verify_webp_stream(make_webp_extended(0, 2, 2, [vp8l_chunk, vp8l_chunk]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'missing image data'):
            verify_webp_stream(make_webp_extended(0, 2, 2, []), chunk=7)
        with self.assertRaisesRegex(ValueError, 'bitstream dimensions do not match'):
            verify_webp_stream(make_webp_extended(
                0, 3, 2, [webp_chunk(b'VP8L', vp8l_payload(2, 2))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'bitstream dimensions do not match'):
            verify_webp_stream(make_webp_extended(
                0, 3, 2, [webp_chunk(b'VP8 ', vp8_payload(2, 2))]), chunk=7)
        for payload, message in [
            (vp8_payload(key_frame=False), 'not a key frame'),
            (vp8_payload(start=b'\x9d\x01\x2b'), 'start code is invalid'),
            (vp8_payload(width=0), 'dimensions are unsupported or too large'),
            (vp8_payload(width=16384, height=4097), 'dimensions are unsupported or too large'),
        ]:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    verify_webp_stream(webp_doc(webp_chunk(b'VP8 ', payload)), chunk=7)
        bad_partition = bytearray(vp8_payload(tail=b'', first_part=0))
        bad_partition[0] |= 0x20
        with self.assertRaisesRegex(ValueError, 'partition size is invalid'):
            verify_webp_stream(webp_doc(webp_chunk(b'VP8 ', bytes(bad_partition))), chunk=7)
        for payload, message in [
            (b'\x2e' + vp8l_payload()[:4] + b'x', 'signature is invalid'),
            (vp8l_payload(version=1), 'version is unsupported'),
            (vp8l_payload(16384, 16384), 'dimensions are unsupported or too large'),
        ]:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    verify_webp_stream(webp_doc(webp_chunk(b'VP8L', payload)), chunk=7)
        frame_vp8 = webp_chunk(b'VP8 ', vp8_payload(2, 2))
        frame_vp8l = webp_chunk(b'VP8L', vp8l_payload(2, 2))
        with self.assertRaisesRegex(ValueError, 'ANMF chunk has an invalid length'):
            verify_webp_stream(make_webp_extended(
                0x02, 2, 2, [anim, webp_chunk(b'ANMF', b'\x00' * 15)]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ANMF frame has no bitstream'):
            verify_webp_stream(make_webp_extended(
                0x02, 2, 2, [anim, webp_chunk(b'ANMF', anmf_payload())]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'unknown subchunk appears before its bitstream'):
            verify_webp_stream(make_webp_extended(
                0x02, 2, 2, [anim, webp_chunk(b'ANMF', anmf_payload(
                    data=webp_chunk(b'JUNK', b'x')))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ANMF frame has no bitstream'):
            verify_webp_stream(make_webp_extended(
                0x12, 2, 2, [anim, webp_chunk(b'ANMF', anmf_payload(
                    data=webp_chunk(b'ALPH', alph_payload(0, raw_len=4))))]), chunk=7)
        for x, y, width, height in [(2, 0, 4, 4), (0, 2, 4, 4), (0, 0, 5, 2)]:
            with self.subTest(x=x, y=y, width=width, height=height):
                with self.assertRaisesRegex(ValueError, 'ANMF frame is outside the canvas'):
                    verify_webp_stream(make_webp_extended(
                        0x02, 4, 4, [anim, webp_chunk(b'ANMF', anmf_payload(
                            x, y, width, height, data=frame_vp8l))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ANMF reserved bits are set'):
            verify_webp_stream(make_webp_extended(
                0x02, 2, 2, [anim, webp_chunk(b'ANMF', anmf_payload(
                    flags=0x04, data=frame_vp8l))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ANMF chunk extends beyond frame data'):
            verify_webp_stream(make_webp_extended(
                0x02, 2, 2, [anim, webp_chunk(b'ANMF', anmf_payload(
                    data=b'VP8L' + struct.pack('<I', 100) + b'12345'))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'truncated chunk header'):
            verify_webp_stream(make_webp_extended(
                0x02, 2, 2, [anim, webp_chunk(b'ANMF', anmf_payload(data=b'\x00\x01\x02'))]),
                chunk=7)
        odd_vp8l = vp8l_payload(2, 2, tail=b'')
        self.assertEqual(len(odd_vp8l), 5)
        bad_pad = b'VP8L' + struct.pack('<I', 5) + odd_vp8l + b'\x01'
        with self.assertRaisesRegex(ValueError, 'ANMF chunk padding is not zero'):
            verify_webp_stream(make_webp_extended(
                0x02, 2, 2, [anim, webp_chunk(b'ANMF', anmf_payload(data=bad_pad))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'bitstream dimensions do not match'):
            verify_webp_stream(make_webp_extended(
                0x02, 2, 2, [anim, webp_chunk(b'ANMF', anmf_payload(
                    data=webp_chunk(b'VP8L', vp8l_payload(3, 2))))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ALPH raw data size does not match'):
            verify_webp_stream(make_webp_extended(
                0x12, 2, 2, [anim, webp_chunk(b'ANMF', anmf_payload(data=(
                    webp_chunk(b'ALPH', alph_payload(0, raw_len=3)) + frame_vp8l)))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ANMF contains ALPH without the alpha flag'):
            verify_webp_stream(make_webp_extended(
                0x02, 2, 2, [anim, webp_chunk(b'ANMF', anmf_payload(data=(
                    webp_chunk(b'ALPH', alph_payload(0, raw_len=4)) + frame_vp8l)))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ANMF contains multiple ALPH chunks'):
            verify_webp_stream(make_webp_extended(
                0x12, 2, 2, [anim, webp_chunk(b'ANMF', anmf_payload(data=(
                    webp_chunk(b'ALPH', alph_payload(0, raw_len=4)) +
                    webp_chunk(b'ALPH', alph_payload(0, raw_len=4)) + frame_vp8l)))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ANMF ALPH appears after its bitstream'):
            verify_webp_stream(make_webp_extended(
                0x12, 2, 2, [anim, webp_chunk(b'ANMF', anmf_payload(data=(
                    frame_vp8l + webp_chunk(b'ALPH', alph_payload(0, raw_len=4)))))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ANMF contains multiple bitstreams'):
            verify_webp_stream(make_webp_extended(
                0x02, 2, 2, [anim, webp_chunk(b'ANMF', anmf_payload(data=(
                    frame_vp8l + frame_vp8l)))]), chunk=7)
        with self.assertRaisesRegex(ValueError, 'ANMF contains an unsupported subchunk'):
            verify_webp_stream(make_webp_extended(
                0x02, 2, 2, [anim, webp_chunk(b'ANMF', anmf_payload(data=(
                    frame_vp8l + webp_chunk(b'VP8X', vp8x_payload(0)))))]), chunk=7)
        valid_anim = make_webp_extended(0x02, 4, 4, [
            anim,
            webp_chunk(b'ANMF', anmf_payload(0, 0, 2, 2, data=frame_vp8)),
            webp_chunk(b'ANMF', anmf_payload(2, 0, 2, 2, data=frame_vp8l)),
        ])
        verify_webp_stream(valid_anim, chunk=9)
        with patch('content.WEBP_MAX_FRAMES', 1):
            with self.assertRaisesRegex(ValueError, 'too many animation frames'):
                verify_webp_stream(valid_anim, chunk=7)
        with patch('content.WEBP_MAX_CHUNKS', 2):
            with self.assertRaisesRegex(ValueError, 'too many chunks'):
                verify_webp_stream(make_webp_extended(
                    0, 2, 2, [vp8l_chunk, webp_chunk(b'JUNK', b'x')]), chunk=7)
        odd_doc = bytearray(make_webp_simple(tail=b'x'))
        self.assertEqual(len(odd_doc[-1:]), 1)
        odd_doc[-1] = 0x01
        with self.assertRaisesRegex(ValueError, 'chunk padding is not zero'):
            verify_webp_stream(bytes(odd_doc), chunk=7)
        bad_size = b'WEBP' + b'VP8 ' + struct.pack('<I', 500) + b'1234567890'
        with self.assertRaisesRegex(ValueError, 'chunk extends beyond the file'):
            verify_webp_stream(b'RIFF' + struct.pack('<I', len(bad_size)) + bad_size, chunk=7)
        trailing = make_webp_extended(0, 2, 2, [vp8l_chunk])
        body = trailing[8:] + b'\x00\x00'
        with self.assertRaisesRegex(ValueError, 'trailing data'):
            verify_webp_stream(b'RIFF' + struct.pack('<I', len(body)) + body, chunk=7)

    def test_bmp_stream_verifier_accepts_headers_palettes_and_bitfields(self):
        core8_palette = b''.join(bytes([i, 255 - i, (i * 7) & 255]) for i in range(256))
        cases = {
            'core24': make_bmp(dib_size=12, width=2, height=1, bpp=24),
            'core8': make_bmp(dib_size=12, width=2, height=1, bpp=8,
                              palette=core8_palette),
            'core4': make_bmp(dib_size=12, width=3, height=2, bpp=4),
            'core1': make_bmp(dib_size=12, width=5, height=2, bpp=1),
            'info24': make_bmp(width=3, height=2, bpp=24),
            'info24_topdown': make_bmp(width=3, height=-2, bpp=24),
            'info24_size0': make_bmp(width=2, height=1, bpp=24, size_image=0),
            'info24_palette': make_bmp(width=2, height=1, bpp=24, clr_used=2,
                                       palette=b'\x01\x02\x03\x00\x04\x05\x06\x00'),
            'info8': make_bmp(width=2, height=1, bpp=8, clr_used=4,
                              palette=b'\x10\x20\x30\x00' * 4),
            'info1': make_bmp(width=9, height=2, bpp=1, clr_used=2),
            'info40_16': make_bmp(width=2, height=1, bpp=16, compression=3),
            'info40_32': make_bmp(width=2, height=1, bpp=32, compression=3),
            'info52_32': make_bmp(dib_size=52, width=2, height=1, bpp=32,
                                  compression=3),
            'info56_32': make_bmp(dib_size=56, width=2, height=1, bpp=32,
                                  compression=3, alpha=0xff000000),
            'info108_32': make_bmp(dib_size=108, width=2, height=1, bpp=32,
                                   compression=3, alpha=0xff000000),
            'info124_24': make_bmp(dib_size=124, width=2, height=1, bpp=24,
                                   gap=b'profile-data'),
        }
        for name, doc in cases.items():
            with self.subTest(name=name):
                verify_bmp_stream(doc, chunk=3)
                check = stream_verifier(doc[:min(7, len(doc))], 'image/bmp', len(doc))
                for offset in range(7, len(doc), 7):
                    check(doc[offset:offset + 7])
                check(b'', final=True)
        for name in ('core24', 'info24', 'info40_16', 'info40_32', 'info56_32',
                     'info8', 'info124_24'):
            doc = cases[name]
            for split in range(len(doc) + 1):
                with self.subTest(split_doc=name, split=split):
                    check = stream_verifier(doc[:split], 'image/bmp', len(doc))
                    check(doc[split:], final=True)
            check = stream_verifier(b'', 'image/bmp', len(doc))
            for byte in doc:
                check(bytes([byte]))
            check(b'', final=True)
        verify_bmp_stream(make_bmp(width=16384, height=1, bpp=1), chunk=257)
        verify_bmp_stream(make_bmp(width=1, height=16384, bpp=1), chunk=4096)
        verify_bmp_stream(make_bmp(width=16384, height=4096, bpp=1), chunk=1 << 20)

    def test_bmp_stream_verifier_rejects_malformed_and_unsupported_files(self):
        bad_sig = make_bmp()
        bad_sig = b'BA' + bad_sig[2:]
        with self.assertRaisesRegex(ValueError, 'invalid signature'):
            stream_verifier(bad_sig[:42], 'image/bmp', len(bad_sig))
        good = make_bmp()
        check = stream_verifier(good[:-1], 'image/bmp', len(good))
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            check(b'', final=True)
        check = stream_verifier(b'BM\x01\x00', 'image/bmp', 20)
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            check(b'', final=True)
        with self.assertRaisesRegex(ValueError, 'file size does not match'):
            verify_bmp_stream(make_bmp(file_size=1))
        for kwargs in ({'reserved1': 1}, {'reserved2': 1}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, 'reserved fields are nonzero'):
                    verify_bmp_stream(make_bmp(**kwargs))
        for dib_size in (16, 64):
            with self.subTest(dib_size=dib_size):
                dib = struct.pack('<I', dib_size) + b'\x00' * (dib_size - 4)
                with self.assertRaisesRegex(ValueError, 'unsupported DIB header size'):
                    verify_bmp_stream(bmp_file(dib, pixels=b'\x00' * 16))
        for kwargs in [
            {'dib_size': 12, 'width': 0, 'height': 1, 'bpp': 24, 'pixels': b''},
            {'dib_size': 12, 'width': 16385, 'height': 1, 'bpp': 24, 'pixels': b''},
            {'dib_size': 12, 'width': 2, 'height': 1, 'bpp': 16, 'pixels': b''},
        ]:
            with self.subTest(core=kwargs):
                with self.assertRaisesRegex(
                        ValueError, 'dimensions are invalid|unsupported bit depth'):
                    verify_bmp_stream(make_bmp(**kwargs))
        with self.assertRaisesRegex(ValueError, 'unsupported plane count'):
            verify_bmp_stream(make_bmp(dib_size=12, width=2, height=1, planes=2,
                                       bpp=24, pixels=b''))
        for kwargs, message in [
            ({'width': 0, 'height': 1, 'pixels': b''}, 'dimensions are invalid'),
            ({'width': -1, 'height': 1, 'pixels': b''}, 'dimensions are invalid'),
            ({'width': 2, 'height': 0, 'pixels': b''}, 'dimensions are invalid'),
            ({'width': 16385, 'height': 1, 'pixels': b''}, 'dimensions are invalid'),
            ({'width': 1, 'height': 16385, 'pixels': b''}, 'dimensions are invalid'),
            ({'width': 16384, 'height': 4097, 'bpp': 1, 'pixels': b''},
             'dimensions are invalid'),
            ({'planes': 2, 'width': 2, 'height': 1, 'pixels': b''},
             'unsupported plane count'),
            ({'bpp': 2, 'width': 2, 'height': 1, 'pixels': b''},
             'unsupported bit depth'),
            ({'bpp': 64, 'width': 2, 'height': 1, 'pixels': b''},
             'unsupported bit depth'),
        ]:
            with self.subTest(info=kwargs):
                with self.assertRaisesRegex(ValueError, message):
                    verify_bmp_stream(make_bmp(**kwargs))
        for compression in (1, 2, 4, 5, 6):
            with self.subTest(compression=compression):
                with self.assertRaisesRegex(ValueError, 'unsupported compression method'):
                    verify_bmp_stream(make_bmp(width=2, height=1, bpp=24,
                                               compression=compression, pixels=b''))
        for bpp in (8, 24):
            with self.subTest(bitfields_bpp=bpp):
                with self.assertRaisesRegex(ValueError, 'bitfields require 16- or 32-bit'):
                    verify_bmp_stream(make_bmp(width=2, height=1, bpp=bpp,
                                               compression=3, pixels=b''))
        with self.assertRaisesRegex(ValueError, 'image size does not match'):
            verify_bmp_stream(make_bmp(width=2, height=1, bpp=24, size_image=1,
                                       pixels=b'\x00' * 8))
        with self.assertRaisesRegex(ValueError, 'image size does not match'):
            verify_bmp_stream(make_bmp(width=2, height=1, bpp=24, size_image=9,
                                       pixels=b'\x00' * 8))
        for bpp, clr_used in [(8, 257), (4, 17), (1, 3)]:
            with self.subTest(bpp=bpp, clr_used=clr_used):
                with self.assertRaisesRegex(ValueError, 'palette entry count is invalid'):
                    verify_bmp_stream(make_bmp(width=2, height=1, bpp=bpp,
                                               clr_used=clr_used, palette=b'',
                                               pixels=b''))
        with self.assertRaisesRegex(ValueError, 'palette reserved byte is nonzero'):
            verify_bmp_stream(make_bmp(width=2, height=1, bpp=8, clr_used=1,
                                       palette=b'\x00\x00\x00\x01', pixels=b'\x00' * 4))
        with self.assertRaisesRegex(ValueError, 'palette or masks extend beyond'):
            verify_bmp_stream(make_bmp(width=2, height=1, bpp=8, clr_used=2,
                                       palette=b'\x00' * 4, pixels=b'\x00' * 4))
        with self.assertRaisesRegex(ValueError, 'palette or masks extend beyond'):
            verify_bmp_stream(make_bmp(width=2, height=1, bpp=24, off_bits=53))
        dib40_bitfields = struct.pack('<IiiHHIIiiII', 40, 2, 1, 1, 16, 3, 4,
                                      2835, 2835, 0, 0)
        with self.assertRaisesRegex(ValueError, 'palette or masks extend beyond'):
            verify_bmp_stream(bmp_file(dib40_bitfields, masks=b'\x00' * 4,
                                       pixels=b'\x00' * 4))
        for pixels in (b'\x00' * 7, b'\x00' * 9):
            with self.subTest(pixels=len(pixels)):
                with self.assertRaisesRegex(ValueError, 'pixel data size does not match'):
                    verify_bmp_stream(make_bmp(width=2, height=1, bpp=24, pixels=pixels))
        with self.assertRaisesRegex(ValueError, 'pixel data size does not match'):
            verify_bmp_stream(make_bmp(width=2, height=1, bpp=24, off_bits=55))
        for masks in [
            (0, 0x03e0, 0x001f),
            (0x10000, 0x03e0, 0x001f),
            (0x0a00, 0x03e0, 0x001f),
            (0x0f00, 0x03e0, 0x001f),
        ]:
            with self.subTest(masks=masks):
                with self.assertRaisesRegex(ValueError, 'bitfield masks'):
                    verify_bmp_stream(make_bmp(width=2, height=1, bpp=16,
                                               compression=3, masks=masks))
        with self.assertRaisesRegex(ValueError, 'bitfield masks overlap'):
            verify_bmp_stream(make_bmp(
                dib_size=52, width=2, height=1, bpp=32, compression=3,
                masks=(0xffff0000, 0x0000ffff, 0x000000ff)))
        for kwargs, message in [
            ({'bpp': 16, 'alpha': 0x10000}, 'bitfield masks are invalid'),
            ({'bpp': 32, 'alpha': 0x05000000}, 'bitfield masks are invalid'),
            ({'bpp': 32, 'alpha': 0x00ff0000}, 'bitfield masks overlap'),
        ]:
            with self.subTest(alpha=kwargs):
                with self.assertRaisesRegex(ValueError, message):
                    verify_bmp_stream(make_bmp(dib_size=56, width=2, height=1,
                                               compression=3, **kwargs))
        palette_doc = bytearray(make_bmp(width=2, height=1, bpp=8))
        self.assertGreater(len(palette_doc), 512)
        palette_doc[54 + 200 * 4 + 3] = 1
        check = stream_verifier(bytes(palette_doc[:512]), 'image/bmp', len(palette_doc))
        with self.assertRaisesRegex(ValueError, 'palette reserved byte is nonzero'):
            check(bytes(palette_doc[512:]))

    def test_tiff_stream_verifier_accepts_directories_layouts_and_endianness(self):
        cases = {
            'little_rgb_strips': make_tiff(width=4, height=3, samples=3, bits=8,
                                           rows_per_strip=2),
            'big_gray_4bit': make_tiff(order='>', width=5, height=2, samples=1,
                                       bits=4, photometric=1, rows_per_strip=2),
            'single_inline_strip': make_tiff(width=2, height=1, samples=3, bits=8),
            'planar_rgb': make_tiff(width=2, height=2, samples=3, bits=8,
                                    planar=2, rows_per_strip=1),
            'palette4': make_tiff(width=3, height=2, samples=1, bits=4,
                                  photometric=3, color_map=[0] * 48),
            'lzw_predictor': make_tiff(width=3, height=2, compression=5,
                                       rows_per_strip=1, predictor=2),
            'deflate': make_tiff(width=3, height=2, compression=8,
                                 rows_per_strip=1),
            'packbits': make_tiff(width=3, height=2, compression=32773,
                                  rows_per_strip=1),
            'tiled_deflate': make_tiff(width=20, height=17, compression=8,
                                       tile=(16, 16)),
            'rgba_extra_samples': make_tiff(width=2, height=3, samples=4,
                                            extra_samples=[1]),
            'signed16_gray': make_tiff(width=2, height=1, samples=1, bits=16,
                                       photometric=1, sample_format=[2]),
            'incomplete_tail_ignored': make_tiff(trailing=b'\x00' * 12),
        }
        for name, doc in cases.items():
            with self.subTest(name=name):
                verify_tiff_stream(doc, chunk=3)
                check = stream_verifier(doc[:min(7, len(doc))], 'image/tiff', len(doc))
                for offset in range(7, len(doc), 7):
                    check(doc[offset:offset + 7])
                check(b'', final=True)
        for name in ('little_rgb_strips', 'big_gray_4bit', 'planar_rgb', 'palette4',
                     'tiled_deflate', 'rgba_extra_samples'):
            doc = cases[name]
            for split in range(len(doc) + 1):
                with self.subTest(split_doc=name, split=split):
                    check = stream_verifier(doc[:split], 'image/tiff', len(doc))
                    check(doc[split:], final=True)
            check = stream_verifier(b'', 'image/tiff', len(doc))
            for byte in doc:
                check(bytes([byte]))
            check(b'', final=True)

        def page(block):
            return [
                (256, 3, [2]), (257, 3, [1]), (258, 3, [8, 8, 8]),
                (259, 3, [1]), (262, 3, [2]), (277, 3, [3]),
                (273, 4, [TiffBlock(block)]), (279, 4, [6]),
            ]

        multi = tiff_document([page(0), page(1)],
                              blocks=[b'page-one', b'page-two'])
        verify_tiff_stream(multi, chunk=5)
        unsorted = tiff_document([{'entries': list(reversed(page(0))), 'sort': False}],
                                 blocks=[b'unsorted'])
        verify_tiff_stream(unsorted, chunk=4)

    def test_tiff_stream_verifier_rejects_malformed_and_unsupported_files(self):
        def entry_position(doc, tag):
            order = '<' if doc[:2] == b'II' else '>'
            ifd = struct.unpack_from(order + 'I', doc, 4)[0]
            count = struct.unpack_from(order + 'H', doc, ifd)[0]
            for index in range(count):
                pos = ifd + 2 + index * 12
                if struct.unpack_from(order + 'H', doc, pos)[0] == tag:
                    return order, pos
            raise KeyError(tag)

        def patch_entry(doc, tag, field, raw):
            order, pos = entry_position(doc, tag)
            data = bytearray(doc)
            data[pos + field:pos + field + len(raw)] = raw
            return bytes(data)

        good = make_tiff()
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            stream_verifier(b'II*\x00', 'image/tiff', 4)
        with self.assertRaisesRegex(ValueError, 'invalid byte order'):
            stream_verifier(b'XX' + good[2:], 'image/tiff', len(good))
        bigtiff = bytearray(good)
        struct.pack_into('<H', bigtiff, 2, 43)
        with self.assertRaisesRegex(ValueError, 'invalid version or uses BigTIFF'):
            stream_verifier(bytes(bigtiff[:512]), 'image/tiff', len(good))
        for first_ifd in (0, 4):
            doc = tiff_document([{'entries': [
                (256, 3, [2]), (257, 3, [1]), (258, 3, [8, 8, 8]),
                (259, 3, [1]), (262, 3, [2]), (277, 3, [3]),
                (273, 4, [TiffBlock(0)]), (279, 4, [6])]}],
                blocks=[b'123456'], first_ifd=first_ifd)
            with self.subTest(first_ifd=first_ifd):
                with self.assertRaisesRegex(ValueError, 'invalid first IFD offset'):
                    verify_tiff_stream(doc)
        doc = tiff_document([{'entries': [
            (256, 3, [2]), (257, 3, [1]), (258, 3, [8, 8, 8]),
            (259, 3, [1]), (262, 3, [2]), (277, 3, [3]),
            (273, 4, [TiffBlock(0)]), (279, 4, [6])]}],
            blocks=[b'123456'], first_ifd=999999)
        with self.assertRaisesRegex(ValueError, 'IFD offset is out of bounds'):
            verify_tiff_stream(doc)
        truncated = good[:14]
        with self.assertRaisesRegex(ValueError, 'IFD table is truncated'):
            stream_verifier(truncated[:10], 'image/tiff', len(truncated))
        too_many = bytearray(good)
        struct.pack_into('<H', too_many, 8, 513)
        with self.assertRaisesRegex(ValueError, 'too many entries'):
            verify_tiff_stream(bytes(too_many))
        with self.assertRaisesRegex(ValueError, 'unsupported tag type'):
            verify_tiff_stream(patch_entry(good, 256, 2, b'\x63\x00'))
        with self.assertRaisesRegex(ValueError, 'invalid count'):
            verify_tiff_stream(patch_entry(good, 256, 4, b'\x00\x00\x00\x00'))
        with self.assertRaisesRegex(ValueError, 'duplicate tags'):
            verify_tiff_stream(make_tiff(extra_entries=[(256, 3, [2])]))
        with self.assertRaisesRegex(ValueError, 'compression method has an invalid type or count'):
            verify_tiff_stream(patch_entry(good, 259, 2, b'\x04\x00'))
        planar = make_tiff(width=2, height=2, planar=2, rows_per_strip=1)
        with self.assertRaisesRegex(ValueError, 'tag data is out of bounds'):
            verify_tiff_stream(patch_entry(planar, 273, 8,
                                           struct.pack('<I', len(planar) + 100)))
        with self.assertRaisesRegex(ValueError, 'overlap or point backwards'):
            verify_tiff_stream(patch_entry(planar, 273, 8, struct.pack('<I', 8)))

        check = stream_verifier(good[:10], 'image/tiff', len(good))
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            check(b'', final=True)
        check = stream_verifier(good[:8], 'image/tiff', len(good) - 1)
        with self.assertRaisesRegex(ValueError, 'unexpected length'):
            check(good[8:])

        for kwargs, message in [
            ({'drop_tags': [256]}, 'missing image dimensions'),
            ({'drop_tags': [257]}, 'missing image dimensions'),
            ({'drop_tags': [262]}, 'missing a photometric interpretation'),
            ({'drop_tags': [273, 279]}, 'missing strip or tile data'),
            ({'drop_tags': [279]}, 'missing strip offsets or byte counts'),
            ({'width': 0}, 'dimensions are invalid or too large'),
            ({'width': 16385}, 'dimensions are invalid or too large'),
            ({'compression': 6}, 'unsupported compression method'),
            ({'photometric': 7}, 'unsupported photometric interpretation'),
            ({'predictor': 3}, 'unsupported predictor'),
            ({'predictor': 2, 'compression': 1}, 'predictor is not supported'),
            ({'planar': 3}, 'unsupported planar configuration'),
            ({'rows_per_strip': 0}, 'invalid rows-per-strip value'),
            ({'samples': 2, 'bits': [8, 8], 'compression': 5},
             'samples per pixel do not match'),
            ({'samples': 3, 'bits': [8, 8], 'compression': 5},
             'bits-per-sample count does not match'),
            ({'bits': [7, 7, 7], 'compression': 5}, 'unsupported bit depth'),
            ({'sample_format': [1, 1], 'compression': 5},
             'invalid sample format'),
            ({'sample_format': [1, 1, 9], 'compression': 5},
             'invalid sample format'),
            ({'samples': 4, 'extra_samples': [1, 1], 'compression': 5},
             'extra-samples data is invalid'),
            ({'samples': 4, 'extra_samples': [3], 'compression': 5},
             'extra-samples data is invalid'),
            ({'samples': 1, 'bits': 4, 'photometric': 3, 'color_map': [0] * 45},
             'color map count does not match'),
            ({'samples': 1, 'bits': 4, 'photometric': 3, 'drop_tags': [320]},
             'palette is missing its color map'),
            ({'extra_entries': [(34665, 4, [999999])]},
             'IFD pointer is out of bounds'),
            ({'samples': 3, 'rows_per_strip': 2, 'width': 4, 'height': 3,
              'compression': 5, 'offsets': [TiffBlock(0)]},
             'strip offset or byte-count count does not match'),
            ({'samples': 3, 'rows_per_strip': 2, 'width': 4, 'height': 3,
              'compression': 5, 'byte_counts': [1]},
             'strip offset or byte-count count does not match'),
            ({'samples': 3, 'rows_per_strip': 2, 'width': 4, 'height': 3,
              'byte_counts': [23, 12]},
             'strip byte count does not match its uncompressed layout'),
            ({'samples': 3, 'rows_per_strip': 2, 'width': 4, 'height': 3,
              'compression': 5, 'offsets': [7, TiffBlock(1)]},
             'data block is out of bounds'),
            ({'samples': 3, 'rows_per_strip': 2, 'width': 4, 'height': 3,
              'compression': 5, 'byte_counts': [0, 12]},
             'data block is out of bounds'),
            ({'samples': 3, 'rows_per_strip': 2, 'width': 4, 'height': 3,
              'compression': 5, 'byte_counts': [1000000, 12]},
             'data block is out of bounds'),
            ({'width': 20, 'height': 17, 'compression': 8, 'tile': (8, 16)},
             'tile dimensions are not multiples of 16'),
            ({'width': 20, 'height': 17, 'compression': 8, 'tile': (16400, 16)},
             'tile dimensions are invalid or too large'),
            ({'width': 20, 'height': 17, 'compression': 8, 'tile': (16, 16),
              'offsets': [TiffBlock(0), TiffBlock(1), TiffBlock(2)]},
             'tile offset or byte-count count does not match'),
            ({'width': 20, 'height': 17, 'compression': 8, 'tile': (16, 16),
              'drop_tags': [324]}, 'missing tile metadata'),
        ]:
            with self.subTest(kwargs=kwargs):
                doc = make_tiff(**kwargs)
                with self.assertRaisesRegex(ValueError, message):
                    verify_tiff_stream(doc)
        mixed = make_tiff(extra_entries=[
            (322, 3, [16]), (323, 3, [16]),
            (324, 4, [TiffBlock(0)]), (325, 4, [6])])
        with self.assertRaisesRegex(ValueError, 'mixes strips and tiles'):
            verify_tiff_stream(mixed)

        overlap = make_tiff(width=2, height=1, samples=3, bits=8,
                            blocks=[b'\x00' * 6], offsets=[8])
        with self.assertRaisesRegex(ValueError, 'data overlaps its metadata'):
            verify_tiff_stream(overlap)

        page_entries = lambda block: [
            (256, 3, [2]), (257, 3, [1]), (258, 3, [8, 8, 8]),
            (259, 3, [1]), (262, 3, [2]), (277, 3, [3]),
            (273, 4, [TiffBlock(block)]), (279, 4, [6])]
        cycle = tiff_document([{'entries': page_entries(0), 'next': 8}],
                              blocks=[b'123456'])
        with self.assertRaisesRegex(ValueError, 'IFD chain contains a cycle'):
            verify_tiff_stream(cycle)
        many = tiff_document(
            [{'entries': page_entries(index)} for index in range(65)],
            blocks=[b'123456'] * 65)
        with self.assertRaisesRegex(ValueError, 'contains too many IFDs'):
            verify_tiff_stream(many)

        too_large = make_tiff(width=16384, height=4097, samples=1, bits=1,
                              photometric=1, compression=5)
        with self.assertRaisesRegex(ValueError, 'dimensions are invalid or too large'):
            verify_tiff_stream(too_large)


if __name__ == '__main__':
    unittest.main()
