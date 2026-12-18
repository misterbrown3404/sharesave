"""Small, explicit file-signature gate for the direct-file relay.

Checks container headers, JSON syntax, CSV structure and ZIP/OOXML/GZIP/TAR/PNG/GIF/JPEG/WebP/BMP/TIFF
containers; not safety, semantics or malware status.
"""
import codecs, functools, heapq, re, struct, zlib

TEXT_MIMES = {'text/plain', 'text/csv', 'application/json'}
ZIP_MIMES = {
    'application/zip', 'application/x-zip-compressed',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'application/vnd.openxmlformats-officedocument.presentationml.presentation',
}
ISO_MIMES = {'video/mp4', 'audio/mp4', 'audio/x-m4a', 'video/quicktime'}
SUPPORTED_MIMES = TEXT_MIMES | ZIP_MIMES | ISO_MIMES | {
    'application/octet-stream', 'application/pdf', 'application/gzip',
    'application/x-rar-compressed', 'application/vnd.rar', 'application/x-tar',
    'image/jpeg', 'image/png', 'image/gif', 'image/webp', 'image/bmp',
    'image/tiff', 'image/avif', 'image/heic',
    'audio/mpeg', 'audio/wav', 'audio/x-wav', 'audio/ogg', 'video/ogg',
    'audio/flac', 'audio/webm', 'video/webm',
}
DANGEROUS_EXTENSIONS = {
    '.html', '.htm', '.xhtml', '.svg', '.js', '.mjs', '.xml',
    '.exe', '.bat', '.cmd', '.ps1', '.sh', '.jar', '.apk', '.dmg',
}
ACTIVE_MARKERS = (b'<!doctype html', b'<html', b'<script', b'<svg', b'<?xml')
_MARKER_OVERLAP = max(map(len, ACTIVE_MARKERS)) - 1
ARCHIVE_DANGEROUS_EXTENSIONS = DANGEROUS_EXTENSIONS | {
    '.dll', '.msi', '.scr', '.com', '.vbs', '.vbe', '.wsf', '.wsh',
    '.hta', '.lnk', '.url', '.reg', '.pif', '.cpl', '.gadget',
}
OOXML_REQUIRED = {
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document': ('word/document.xml',),
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': ('xl/workbook.xml',),
    'application/vnd.openxmlformats-officedocument.presentationml.presentation': ('ppt/presentation.xml',),
}
ZIP_MAX_ENTRIES = 2048
ZIP_MAX_NAME = 4096
ZIP_MAX_ENTRY_UNCOMPRESSED = 64 * 1024 * 1024
ZIP_MAX_TOTAL_UNCOMPRESSED = 64 * 1024 * 1024
ZIP_MAX_RATIO = 100
ZIP_MAX_RATIO_FLOOR = 1024 * 1024
ZIP_ALLOWED_FLAGS = 0x0006 | 0x0800
GZIP_MAX_MEMBERS = 1024
GZIP_MAX_FIELD = 4096
GZIP_MAX_UNCOMPRESSED = 64 * 1024 * 1024
GZIP_MAX_RATIO = 100
GZIP_MAX_RATIO_FLOOR = 1024 * 1024
GZIP_OUTPUT_CHUNK = 65536
TAR_BLOCK = 512
TAR_MAX_ENTRIES = 2048
TAR_MAX_NAME = 4096
TAR_MAX_TOTAL_CONTENT = 64 * 1024 * 1024
TAR_TYPES = {b'0': 'file', b'\x00': 'file', b'5': 'dir'}
TAR_VERSIONS = {b'00', b'\x00\x00', b' \x00', b'  '}
PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
PNG_MAX_CHUNKS = 65536
PNG_MAX_DIMENSION = 16384
PNG_MAX_PIXELS = 64 * 1024 * 1024
PNG_BIT_DEPTHS = {0: {1, 2, 4, 8, 16}, 2: {8, 16}, 3: {1, 2, 4, 8}, 4: {8, 16}, 6: {8, 16}}
PNG_CRITICAL = {b'IHDR', b'PLTE', b'IDAT', b'IEND'}


class PNGStreamVerifier:
    """Incremental PNG chunk, CRC, ordering and dimension-policy check.

    Validates the signature, chunk type/length bounds, chunk CRCs, IHDR
    parameters and dimension/pixel caps, PLTE rules, consecutive IDAT chunks,
    the empty IEND and no trailing bytes. Compressed image data is not
    decompressed or pixel-decoded.
    """
    def __init__(self, total_size):
        self.total_size = total_size
        self.buf = bytearray()
        self.consumed = 0
        self.state = 'signature'
        self.done = False
        self.chunks = 0
        self.chunk_type = b''
        self.data_left = 0
        self.collect = None
        self.crc = 0
        self.ihdr_seen = False
        self.plte_seen = False
        self.idat_started = False
        self.idat_ended = False
        self.color_type = None
        self.bit_depth = None

    def feed(self, data, final=False):
        if data:
            if self.done:
                raise ValueError('PNG response has trailing data.')
            if self.consumed + len(self.buf) + len(data) > self.total_size:
                raise ValueError('PNG response has trailing data or an unexpected length.')
            self.buf.extend(data)
        self._drain()
        if final and not self.done:
            raise ValueError('PNG response is incomplete.')

    def _take(self, count):
        data = bytes(self.buf[:count])
        del self.buf[:count]
        self.consumed += count
        return data

    def _drain(self):
        while True:
            if self.state == 'done':
                if self.buf or self.consumed != self.total_size:
                    raise ValueError('PNG response has trailing data or an unexpected length.')
                return
            if self.state == 'signature':
                if len(self.buf) < len(PNG_SIGNATURE):
                    return
                if self._take(len(PNG_SIGNATURE)) != PNG_SIGNATURE:
                    raise ValueError('PNG response has an invalid signature.')
                self.state = 'chunk_header'
                continue
            if self.state == 'chunk_header':
                if len(self.buf) < 8:
                    return
                offset = self.consumed
                raw = self._take(8)
                length = struct.unpack('>I', raw[:4])[0]
                ctype = raw[4:8]
                if length & 0x80000000:
                    raise ValueError('PNG response has an invalid chunk length.')
                if any(not (65 <= byte <= 90 or 97 <= byte <= 122) for byte in ctype):
                    raise ValueError('PNG response has an invalid chunk type.')
                if ctype[2] & 0x20:
                    raise ValueError('PNG response has an invalid reserved chunk-type bit.')
                if self.chunks >= PNG_MAX_CHUNKS:
                    raise ValueError('PNG response contains too many chunks.')
                if ctype == b'IHDR':
                    if self.chunks != 0 or self.ihdr_seen:
                        raise ValueError('PNG response IHDR must be the first and only header chunk.')
                    if length != 13:
                        raise ValueError('PNG response has an invalid IHDR length.')
                else:
                    if not self.ihdr_seen:
                        raise ValueError('PNG response must start with IHDR.')
                    if ctype == b'IEND':
                        if length != 0:
                            raise ValueError('PNG response has an invalid IEND length.')
                    elif ctype == b'PLTE':
                        if self.plte_seen or self.idat_started:
                            raise ValueError('PNG response PLTE is duplicated or appears after IDAT.')
                        if self.color_type in (0, 4):
                            raise ValueError('PNG response PLTE is not allowed for grayscale images.')
                        if length == 0 or length % 3 != 0 or length > 768:
                            raise ValueError('PNG response has an invalid PLTE length.')
                    elif ctype == b'IDAT':
                        if self.idat_ended:
                            raise ValueError('PNG response IDAT chunks must be consecutive.')
                        if self.color_type == 3 and not self.plte_seen:
                            raise ValueError('PNG response indexed image is missing PLTE before IDAT.')
                    elif 65 <= ctype[0] <= 90 and ctype not in PNG_CRITICAL:
                        raise ValueError('PNG response uses an unsupported critical chunk.')
                    if ctype != b'IDAT' and self.idat_started:
                        self.idat_ended = True
                if offset + 12 + length > self.total_size:
                    raise ValueError('PNG response chunk extends beyond the file.')
                self.chunks += 1
                self.chunk_type = ctype
                self.data_left = length
                self.collect = bytearray() if ctype in (b'IHDR', b'PLTE') else None
                self.crc = zlib.crc32(ctype, 0)
                if ctype == b'IDAT':
                    self.idat_started = True
                self.state = 'chunk_data' if length else 'chunk_crc'
                continue
            if self.state == 'chunk_data':
                if not self._chunk_data():
                    return
                continue
            if self.state == 'chunk_crc':
                if len(self.buf) < 4:
                    return
                stored = struct.unpack('>I', self._take(4))[0]
                if stored != (self.crc & 0xffffffff):
                    raise ValueError('PNG response chunk checksum does not match.')
                self._finish_chunk()
                continue
            raise ValueError('PNG response has an invalid state.')

    def _chunk_data(self):
        if not self.buf:
            return False
        take = min(len(self.buf), self.data_left, 65536)
        raw = self._take(take)
        self.crc = zlib.crc32(raw, self.crc)
        if self.collect is not None:
            self.collect.extend(raw)
        self.data_left -= take
        if self.data_left == 0:
            self.state = 'chunk_crc'
        return True

    def _finish_chunk(self):
        ctype = self.chunk_type
        if ctype == b'IHDR':
            width, height, depth, color, compression, filter_method, interlace = struct.unpack(
                '>IIBBBBB', bytes(self.collect))
            if depth not in PNG_BIT_DEPTHS.get(color, set()):
                raise ValueError('PNG response has an unsupported color type or bit depth.')
            if (width == 0 or height == 0 or width > PNG_MAX_DIMENSION or
                    height > PNG_MAX_DIMENSION or width * height > PNG_MAX_PIXELS):
                raise ValueError('PNG response dimensions are unsupported or too large.')
            if compression != 0 or filter_method != 0 or interlace not in (0, 1):
                raise ValueError('PNG response has unsupported IHDR parameters.')
            self.ihdr_seen = True
            self.color_type = color
            self.bit_depth = depth
        elif ctype == b'PLTE':
            entries = len(self.collect) // 3
            if self.color_type == 3 and entries > (1 << self.bit_depth):
                raise ValueError('PNG response palette has too many entries.')
            self.plte_seen = True
        elif ctype == b'IEND':
            if not self.idat_started:
                raise ValueError('PNG response is missing image data.')
            self.state = 'done'
            self.done = True
            return
        self.state = 'chunk_header'


GIF_MAX_FRAMES = 2048
GIF_MAX_PIXELS = 64 * 1024 * 1024
GIF_EXTENSIONS = {0x01, 0xF9, 0xFE, 0xFF}


class GIFStreamVerifier:
    """Incremental GIF87a/89a block, palette, frame and dimension policy check.

    Validates the logical screen descriptor, color-table sizes, image
    descriptors within the canvas, LZW minimum code sizes, sub-block framing,
    known extension headers, frame count and pixel caps, at least one image
    frame and the trailer with no trailing bytes. LZW image data is not
    decompressed or decoded and extension payload semantics are not inspected.
    """
    def __init__(self, total_size):
        self.total_size = total_size
        self.buf = bytearray()
        self.consumed = 0
        self.state = 'header'
        self.done = False
        self.width = 0
        self.height = 0
        self.has_gct = False
        self.frames = 0
        self.image_has_data = False
        self.ext_label = None

    def feed(self, data, final=False):
        if data:
            if self.done:
                raise ValueError('GIF response has trailing data.')
            if self.consumed + len(self.buf) + len(data) > self.total_size:
                raise ValueError('GIF response has trailing data or an unexpected length.')
            self.buf.extend(data)
        self._drain()
        if final and not self.done:
            raise ValueError('GIF response is incomplete.')

    def _take(self, count):
        data = bytes(self.buf[:count])
        del self.buf[:count]
        self.consumed += count
        return data

    def _drain(self):
        while True:
            if self.state == 'done':
                if self.buf or self.consumed != self.total_size:
                    raise ValueError('GIF response has trailing data or an unexpected length.')
                return
            if self.state == 'header':
                if len(self.buf) < 13:
                    return
                if bytes(self.buf[:6]) not in (b'GIF87a', b'GIF89a'):
                    raise ValueError('GIF response has an invalid signature.')
                width, height = struct.unpack('<HH', bytes(self.buf[6:10]))
                if width == 0 or height == 0 or width * height > GIF_MAX_PIXELS:
                    raise ValueError('GIF response dimensions are unsupported or too large.')
                packed = self.buf[10]
                self.has_gct = bool(packed & 0x80)
                table = 3 << ((packed & 7) + 1) if self.has_gct else 0
                if len(self.buf) < 13 + table:
                    return
                self._take(13 + table)
                self.width = width
                self.height = height
                self.state = 'block'
                continue
            if self.state == 'block':
                if not self.buf:
                    return
                introducer = self.buf[0]
                if introducer == 0x2C:
                    self._take(1)
                    self.state = 'image'
                    continue
                if introducer == 0x21:
                    self._take(1)
                    self.state = 'ext_label'
                    continue
                if introducer == 0x3B:
                    self._take(1)
                    if self.frames == 0:
                        raise ValueError('GIF response contains no image frames.')
                    if self.buf or self.consumed != self.total_size:
                        raise ValueError('GIF response has trailing data after its trailer.')
                    self.state = 'done'
                    self.done = True
                    return
                raise ValueError('GIF response contains an invalid block introducer.')
            if self.state == 'image':
                if len(self.buf) < 9:
                    return
                left, top, frame_width, frame_height = struct.unpack('<HHHH', bytes(self.buf[:8]))
                packed = self.buf[8]
                if (frame_width == 0 or frame_height == 0 or
                        left + frame_width > self.width or top + frame_height > self.height):
                    raise ValueError('GIF response image frame is empty or outside the canvas.')
                has_lct = bool(packed & 0x80)
                table = 3 << ((packed & 7) + 1) if has_lct else 0
                if not self.has_gct and not has_lct:
                    raise ValueError('GIF response image is missing a color table.')
                if self.frames >= GIF_MAX_FRAMES:
                    raise ValueError('GIF response contains too many image frames.')
                need = 10 + table
                if len(self.buf) < need:
                    return
                minimum = self.buf[9 + table]
                if not 2 <= minimum <= 8:
                    raise ValueError('GIF response has an unsupported LZW minimum code size.')
                self._take(need)
                self.frames += 1
                self.image_has_data = False
                self.state = 'image_blocks'
                continue
            if self.state in ('image_blocks', 'ext_blocks'):
                if not self._subblock(self.state == 'image_blocks'):
                    return
                continue
            if self.state == 'ext_label':
                if not self.buf:
                    return
                label = self.buf[0]
                if label not in GIF_EXTENSIONS:
                    raise ValueError('GIF response uses an unsupported extension block.')
                self._take(1)
                self.ext_label = label
                if label == 0xF9:
                    self.state = 'ext_gce'
                elif label in (0x01, 0xFF):
                    self.state = 'ext_fixed'
                else:
                    self.state = 'ext_blocks'
                continue
            if self.state == 'ext_gce':
                if len(self.buf) < 6:
                    return
                if self.buf[0] != 4 or self.buf[5] != 0:
                    raise ValueError('GIF response has a malformed graphic control extension.')
                self._take(6)
                self.state = 'block'
                continue
            if self.state == 'ext_fixed':
                if not self.buf:
                    return
                expected = 12 if self.ext_label == 0x01 else 11
                if self.buf[0] != expected:
                    raise ValueError('GIF response has a malformed extension header.')
                if len(self.buf) < 1 + expected:
                    return
                self._take(1 + expected)
                self.state = 'ext_blocks'
                continue
            raise ValueError('GIF response has an invalid state.')

    def _subblock(self, image):
        if not self.buf:
            return False
        size = self.buf[0]
        if size == 0:
            if image and not self.image_has_data:
                raise ValueError('GIF response image has no data sub-blocks.')
            self._take(1)
            self.state = 'block'
            return True
        if len(self.buf) < 1 + size:
            return False
        self._take(1 + size)
        if image:
            self.image_has_data = True
        return True


JPEG_SOF_MARKERS = {0xC0, 0xC1, 0xC2}
JPEG_MAX_DIMENSION = 16384
JPEG_MAX_PIXELS = 64 * 1024 * 1024


class JPEGStreamVerifier:
    """Incremental Huffman JPEG marker, frame, table and scan-structure check.

    Validates single-frame baseline/extended-sequential/progressive JPEG
    streams: SOI, length-bounded marker segments, DQT/DHT/DRI structure, one
    SOF with dimensions/component/quantization bounds, SOS component and
    spectral parameters, entropy-coded scan framing (byte stuffing and restart
    markers), EOI and no trailing bytes. Compressed scan data is not decoded
    and image pixels are not verified.
    """
    def __init__(self, total_size):
        self.total_size = total_size
        self.buf = bytearray()
        self.consumed = 0
        self.state = 'start'
        self.done = False
        self.seg_marker = 0
        self.seg_validated = False
        self.seg_after = 'markers'
        self.seg_remaining = 0
        self.seg_collect = None
        self.seen_sof = False
        self.seen_sos = False
        self.components = set()

    def feed(self, data, final=False):
        if data:
            if self.done:
                raise ValueError('JPEG response has trailing data.')
            if self.consumed + len(self.buf) + len(data) > self.total_size:
                raise ValueError('JPEG response has trailing data or an unexpected length.')
            self.buf.extend(data)
        self._drain()
        if final and not self.done:
            raise ValueError('JPEG response is incomplete.')

    def _take(self, count):
        data = bytes(self.buf[:count])
        del self.buf[:count]
        self.consumed += count
        return data

    def _drain(self):
        while True:
            if self.state == 'done':
                if self.buf or self.consumed != self.total_size:
                    raise ValueError('JPEG response has trailing data or an unexpected length.')
                return
            if self.state == 'start':
                if len(self.buf) < 2:
                    return
                if self._take(2) != b'\xff\xd8':
                    raise ValueError('JPEG response has an invalid start marker.')
                self.state = 'markers'
                continue
            if self.state == 'markers':
                if not self.buf:
                    return
                if self.buf[0] != 0xFF:
                    raise ValueError('JPEG response expected a marker prefix.')
                self._take(1)
                self.state = 'marker_code'
                continue
            if self.state == 'marker_code':
                if not self.buf:
                    return
                code = self.buf[0]
                self._take(1)
                if code == 0xFF:
                    continue
                if code == 0x00:
                    raise ValueError('JPEG response has an invalid stuffed marker byte.')
                self._marker(code)
                continue
            if self.state == 'segment_length':
                if len(self.buf) < 2:
                    return
                length = struct.unpack('>H', self._take(2))[0]
                if length < 2:
                    raise ValueError('JPEG response has an invalid segment length.')
                self.seg_remaining = length - 2
                if self.consumed + self.seg_remaining > self.total_size:
                    raise ValueError('JPEG response segment extends beyond the file.')
                self.seg_collect = bytearray() if self.seg_validated else None
                self.state = 'segment_data'
                continue
            if self.state == 'segment_data':
                if self.seg_collect is not None:
                    if len(self.buf) < self.seg_remaining:
                        return
                    self.seg_collect.extend(self._take(self.seg_remaining))
                    self.seg_remaining = 0
                    self._validate_segment(bytes(self.seg_collect))
                    self.seg_collect = None
                    self.state = self.seg_after
                    continue
                if self.seg_remaining == 0:
                    self.state = self.seg_after
                    continue
                if not self.buf:
                    return
                take = min(len(self.buf), self.seg_remaining)
                self._take(take)
                self.seg_remaining -= take
                if self.seg_remaining == 0:
                    self.state = self.seg_after
                continue
            if self.state == 'scan':
                if not self.buf:
                    return
                index = self.buf.find(0xFF)
                if index < 0:
                    self._take(len(self.buf))
                    return
                if index:
                    self._take(index)
                    continue
                self._take(1)
                self.state = 'scan_ff'
                continue
            if self.state == 'scan_ff':
                if not self.buf:
                    return
                code = self.buf[0]
                self._take(1)
                if code == 0x00 or 0xD0 <= code <= 0xD7:
                    self.state = 'scan'
                    continue
                if code == 0xFF:
                    continue
                self._marker(code)
                continue
            raise ValueError('JPEG response has an invalid state.')

    def _marker(self, code):
        if code == 0xD9:
            if not self.seen_sof or not self.seen_sos:
                raise ValueError('JPEG response is missing a frame or scan.')
            self.state = 'done'
            self.done = True
            return
        if code == 0xD8:
            raise ValueError('JPEG response has a duplicate start marker.')
        if 0xD0 <= code <= 0xD7:
            raise ValueError('JPEG response has an unexpected restart marker.')
        if code in JPEG_SOF_MARKERS:
            if self.seen_sof:
                raise ValueError('JPEG response contains multiple frames.')
            self.seg_marker = code
            self.seg_validated = True
            self.seg_after = 'markers'
            self.state = 'segment_length'
            return
        if code == 0xDA:
            if not self.seen_sof:
                raise ValueError('JPEG response has scan data before its frame header.')
            self.seg_marker = code
            self.seg_validated = True
            self.seg_after = 'scan'
            self.state = 'segment_length'
            return
        if code in (0xDB, 0xC4, 0xDD):
            self.seg_marker = code
            self.seg_validated = True
            self.seg_after = 'markers'
            self.state = 'segment_length'
            return
        if code == 0xFE or 0xE0 <= code <= 0xEF:
            self.seg_marker = code
            self.seg_validated = False
            self.seg_after = 'markers'
            self.state = 'segment_length'
            return
        raise ValueError('JPEG response uses an unsupported marker.')

    def _validate_segment(self, data):
        marker = self.seg_marker
        if marker in JPEG_SOF_MARKERS:
            if len(data) < 6:
                raise ValueError('JPEG response has an invalid frame header length.')
            precision = data[0]
            height, width = struct.unpack('>HH', data[1:5])
            count = data[5]
            if len(data) != 6 + 3 * count:
                raise ValueError('JPEG response has an invalid frame header length.')
            if precision not in (8, 12):
                raise ValueError('JPEG response has an unsupported sample precision.')
            if (width == 0 or height == 0 or width > JPEG_MAX_DIMENSION or
                    height > JPEG_MAX_DIMENSION or width * height > JPEG_MAX_PIXELS):
                raise ValueError('JPEG response dimensions are unsupported or too large.')
            if not 1 <= count <= 4:
                raise ValueError('JPEG response has an unsupported component count.')
            components = set()
            for index in range(count):
                component_id = data[6 + 3 * index]
                sampling = data[7 + 3 * index]
                table_id = data[8 + 3 * index]
                horizontal = sampling >> 4
                vertical = sampling & 15
                if component_id in components:
                    raise ValueError('JPEG response has duplicate frame components.')
                if not (1 <= horizontal <= 4 and 1 <= vertical <= 4):
                    raise ValueError('JPEG response has invalid component sampling factors.')
                if table_id > 3:
                    raise ValueError('JPEG response has an invalid quantization table id.')
                components.add(component_id)
            self.components = components
            self.seen_sof = True
        elif marker == 0xDB:
            if not data:
                raise ValueError('JPEG response has an empty quantization table segment.')
            offset = 0
            while offset < len(data):
                info = data[offset]
                offset += 1
                precision = info >> 4
                table_id = info & 15
                if precision not in (0, 1) or table_id > 3:
                    raise ValueError('JPEG response has an invalid quantization table header.')
                size = 128 if precision else 64
                if offset + size > len(data):
                    raise ValueError('JPEG response has an invalid quantization table length.')
                offset += size
        elif marker == 0xC4:
            if not data:
                raise ValueError('JPEG response has an empty Huffman table segment.')
            offset = 0
            while offset < len(data):
                if offset + 17 > len(data):
                    raise ValueError('JPEG response has an invalid Huffman table length.')
                info = data[offset]
                offset += 1
                table_class = info >> 4
                table_id = info & 15
                if table_class > 1 or table_id > 3:
                    raise ValueError('JPEG response has an invalid Huffman table header.')
                counts = data[offset:offset + 16]
                offset += 16
                symbols = sum(counts)
                if symbols == 0 or symbols > 256 or offset + symbols > len(data):
                    raise ValueError('JPEG response has an invalid Huffman table length.')
                offset += symbols
        elif marker == 0xDD:
            if len(data) != 2:
                raise ValueError('JPEG response has an invalid restart interval segment.')
        elif marker == 0xDA:
            if len(data) < 4:
                raise ValueError('JPEG response has an invalid scan header length.')
            count = data[0]
            if not 1 <= count <= 4 or len(data) != 4 + 2 * count:
                raise ValueError('JPEG response has an invalid scan header length.')
            selectors = set()
            for index in range(count):
                component_id = data[1 + 2 * index]
                tables = data[2 + 2 * index]
                if component_id not in self.components or component_id in selectors:
                    raise ValueError('JPEG response scan references an unknown or duplicate component.')
                selectors.add(component_id)
                if (tables >> 4) > 3 or (tables & 15) > 3:
                    raise ValueError('JPEG response has an invalid Huffman table selector.')
            ss, se, approximation = data[1 + 2 * count:]
            ah = approximation >> 4
            al = approximation & 15
            if ss > se or se > 63 or ah > 13 or al > 13:
                raise ValueError('JPEG response has invalid scan spectral parameters.')
            self.seen_sos = True


WEBP_MAX_DIMENSION = 16384
WEBP_MAX_PIXELS = 64 * 1024 * 1024
WEBP_MAX_CHUNKS = 65536
WEBP_MAX_FRAMES = 2048
WEBP_FLAG_ICC = 0x20
WEBP_FLAG_ALPHA = 0x10
WEBP_FLAG_EXIF = 0x08
WEBP_FLAG_XMP = 0x04
WEBP_FLAG_ANIM = 0x02
WEBP_KNOWN_CHUNKS = {b'VP8X', b'VP8 ', b'VP8L', b'ALPH', b'ICCP', b'ANIM',
                     b'ANMF', b'EXIF', b'XMP '}


class WebPStreamVerifier:
    """Incremental RIFF/WebP container, bitstream-header and frame policy check.

    Validates the RIFF size and chunk framing/padding, simple VP8/VP8L files,
    extended VP8X feature flags and canvas bounds, ICCP/ANIM/EXIF/XMP ordering
    and presence, ALPH headers and raw-data lengths, VP8 key-frame/VP8L
    dimension headers, and animated ANMF frame bounds/subchunks. Compressed
    image/alpha data is not decoded and pixels are not verified.
    """
    def __init__(self, total_size):
        self.total_size = total_size
        self.buf = bytearray()
        self.consumed = 0
        self.state = 'header'
        self.done = False
        self.started = False
        self.format = None
        self.flags = 0
        self.canvas_w = 0
        self.canvas_h = 0
        self.chunk_count = 0
        self.chunk_fourcc = None
        self.chunk_size = 0
        self.payload_remaining = 0
        self.chunk_pad = 0
        self.collect = bytearray()
        self.collect_target = 0
        self.seen_icc = False
        self.seen_anim = False
        self.seen_exif = False
        self.seen_xmp = False
        self.seen_alph = False
        self.image_started = False
        self.bitstreams = 0
        self.frames = 0
        self.anmf_w = 0
        self.anmf_h = 0
        self.anmf_seen_alph = False
        self.anmf_seen_bitstream = False
        self.inner_fourcc = None
        self.inner_size = 0
        self.inner_remaining = 0
        self.inner_pad = 0
        self.inner_target = 0
        self.inner_kind = None
        self.inner_collect = bytearray()

    def feed(self, data, final=False):
        if data:
            if self.done:
                raise ValueError('WebP response has trailing data.')
            if self.consumed + len(self.buf) + len(data) > self.total_size:
                raise ValueError('WebP response has trailing data or an unexpected length.')
            self.buf.extend(data)
        self._drain()
        if final and not self.done:
            raise ValueError('WebP response is incomplete.')

    def _take(self, count):
        data = bytes(self.buf[:count])
        del self.buf[:count]
        self.consumed += count
        return data

    def _drain(self):
        while True:
            state = self.state
            if state == 'done':
                if self.buf or self.consumed != self.total_size:
                    raise ValueError('WebP response has trailing data or an unexpected length.')
                return
            if state == 'header':
                if len(self.buf) < 12:
                    return
                raw = self._take(12)
                if raw[:4] != b'RIFF' or raw[8:12] != b'WEBP':
                    raise ValueError('WebP response has an invalid RIFF header.')
                size = struct.unpack('<I', raw[4:8])[0]
                if size != self.total_size - 8:
                    raise ValueError('WebP response RIFF size does not match the file length.')
                if size < 12 or size & 1:
                    raise ValueError('WebP response RIFF size is invalid.')
                self.state = 'chunk_header'
                continue
            if state == 'chunk_header':
                if self.consumed == self.total_size:
                    self._finalize()
                    continue
                if self.total_size - self.consumed < 8:
                    raise ValueError('WebP response has trailing data.')
                if len(self.buf) < 8:
                    return
                fourcc = self._take(4)
                size = struct.unpack('<I', self._take(4))[0]
                self._begin_chunk(fourcc, size)
                continue
            if state == 'payload':
                if self.payload_remaining == 0:
                    self.state = 'pad' if self.chunk_pad else 'finish'
                    continue
                if not self.buf:
                    return
                if len(self.collect) < self.collect_target:
                    need = self.collect_target - len(self.collect)
                    take = min(len(self.buf), self.payload_remaining, need)
                    self.collect.extend(self._take(take))
                    self.payload_remaining -= take
                    continue
                take = min(len(self.buf), self.payload_remaining)
                self._take(take)
                self.payload_remaining -= take
                continue
            if state == 'pad':
                if not self.buf:
                    return
                if self._take(1) != b'\x00':
                    raise ValueError('WebP response chunk padding is not zero.')
                self.state = 'finish'
                continue
            if state == 'finish':
                self._finish_chunk()
                continue
            if state == 'anmf_header':
                if len(self.buf) < 16:
                    return
                self._take_anmf_header()
                continue
            if state == 'anmf_chunk_header':
                if self.payload_remaining == 0:
                    self._finish_anmf()
                    self.state = 'pad' if self.chunk_pad else 'finish'
                    continue
                if self.payload_remaining < 8:
                    raise ValueError('WebP response ANMF frame data ends with a truncated chunk header.')
                if len(self.buf) < 8:
                    return
                raw = self._take(8)
                self.payload_remaining -= 8
                fourcc = raw[:4]
                size = struct.unpack('<I', raw[4:])[0]
                self._begin_inner_chunk(fourcc, size)
                continue
            if state == 'anmf_payload':
                if self.inner_remaining == 0:
                    self.state = 'anmf_pad' if self.inner_pad else 'anmf_chunk_finish'
                    continue
                if not self.buf:
                    return
                if len(self.inner_collect) < self.inner_target:
                    need = self.inner_target - len(self.inner_collect)
                    take = min(len(self.buf), self.inner_remaining, need)
                    self.inner_collect.extend(self._take(take))
                    self.inner_remaining -= take
                    self.payload_remaining -= take
                    continue
                take = min(len(self.buf), self.inner_remaining)
                self._take(take)
                self.inner_remaining -= take
                self.payload_remaining -= take
                continue
            if state == 'anmf_pad':
                if self.payload_remaining < 1:
                    raise ValueError('WebP response ANMF frame data ends before chunk padding.')
                if not self.buf:
                    return
                if self._take(1) != b'\x00':
                    raise ValueError('WebP response ANMF chunk padding is not zero.')
                self.payload_remaining -= 1
                self.state = 'anmf_chunk_finish'
                continue
            if state == 'anmf_chunk_finish':
                self._finish_inner_chunk()
                self.state = 'anmf_chunk_header'
                continue
            raise ValueError('WebP response has an invalid state.')

    def _begin_chunk(self, fourcc, size):
        if self.chunk_count >= WEBP_MAX_CHUNKS:
            raise ValueError('WebP response contains too many chunks.')
        self.chunk_count += 1
        pad = size & 1
        if size + pad > self.total_size - self.consumed:
            raise ValueError('WebP response chunk extends beyond the file.')
        self.chunk_fourcc = fourcc
        self.chunk_size = size
        self.payload_remaining = size
        self.chunk_pad = pad
        self.collect = bytearray()
        self.collect_target = 0
        if not self.started:
            self.started = True
            self._begin_first_chunk(fourcc, size)
        elif self.format == 'simple':
            raise ValueError('WebP response simple format contains trailing data or extra chunks.')
        else:
            self._begin_extended_chunk(fourcc, size)

    def _begin_first_chunk(self, fourcc, size):
        if fourcc == b'VP8X':
            if size != 10:
                raise ValueError('WebP response VP8X chunk has an invalid length.')
            self.format = 'extended'
            self.collect_target = 10
            self.state = 'payload'
            return
        if fourcc not in (b'VP8 ', b'VP8L'):
            raise ValueError('WebP response has an unsupported first chunk.')
        self.format = 'simple'
        need = 10 if fourcc == b'VP8 ' else 5
        if size < need:
            raise ValueError('WebP response image chunk is too short.')
        self.collect_target = need
        self.state = 'payload'

    def _begin_extended_chunk(self, fourcc, size):
        if fourcc in (b'VP8 ', b'VP8L'):
            if self.flags & WEBP_FLAG_ANIM:
                raise ValueError('WebP response animated image contains top-level image data.')
            if self.bitstreams:
                raise ValueError('WebP response contains multiple image bitstreams.')
            need = 10 if fourcc == b'VP8 ' else 5
            if size < need:
                raise ValueError('WebP response image chunk is too short.')
            self.bitstreams += 1
            self.image_started = True
            self.collect_target = need
            self.state = 'payload'
            return
        if fourcc == b'ALPH':
            if self.flags & WEBP_FLAG_ANIM:
                raise ValueError('WebP response animated image contains top-level alpha data.')
            if not (self.flags & WEBP_FLAG_ALPHA):
                raise ValueError('WebP response contains ALPH without the alpha flag.')
            if self.seen_alph:
                raise ValueError('WebP response contains multiple ALPH chunks.')
            if self.bitstreams:
                raise ValueError('WebP response ALPH chunk appears after image data.')
            if size < 1:
                raise ValueError('WebP response ALPH chunk is too short.')
            self.seen_alph = True
            self.image_started = True
            self.collect_target = 1
            self.state = 'payload'
            return
        if fourcc == b'VP8X':
            raise ValueError('WebP response contains a misplaced or duplicate VP8X chunk.')
        if fourcc == b'ICCP':
            if not (self.flags & WEBP_FLAG_ICC):
                raise ValueError('WebP response contains ICCP without the ICC flag.')
            if self.seen_icc:
                raise ValueError('WebP response contains multiple ICCP chunks.')
            if self.image_started:
                raise ValueError('WebP response ICCP chunk appears after image data.')
            self.seen_icc = True
            self.state = 'payload'
            return
        if fourcc == b'ANIM':
            if not (self.flags & WEBP_FLAG_ANIM):
                raise ValueError('WebP response contains ANIM without the animation flag.')
            if self.seen_anim:
                raise ValueError('WebP response contains multiple ANIM chunks.')
            if size != 6:
                raise ValueError('WebP response ANIM chunk has an invalid length.')
            if self.frames or self.image_started:
                raise ValueError('WebP response ANIM chunk appears after image data.')
            self.seen_anim = True
            self.image_started = True
            self.collect_target = 6
            self.state = 'payload'
            return
        if fourcc == b'ANMF':
            if not (self.flags & WEBP_FLAG_ANIM):
                raise ValueError('WebP response contains ANMF without the animation flag.')
            if not self.seen_anim:
                raise ValueError('WebP response ANMF chunk appears before ANIM.')
            if size < 16:
                raise ValueError('WebP response ANMF chunk has an invalid length.')
            if self.frames >= WEBP_MAX_FRAMES:
                raise ValueError('WebP response contains too many animation frames.')
            self.image_started = True
            self.state = 'anmf_header'
            return
        if fourcc == b'EXIF':
            if not (self.flags & WEBP_FLAG_EXIF):
                raise ValueError('WebP response contains EXIF without the EXIF flag.')
            if self.seen_exif:
                raise ValueError('WebP response contains multiple EXIF chunks.')
            self.seen_exif = True
            self.state = 'payload'
            return
        if fourcc == b'XMP ':
            if not (self.flags & WEBP_FLAG_XMP):
                raise ValueError('WebP response contains XMP without the XMP flag.')
            if self.seen_xmp:
                raise ValueError('WebP response contains multiple XMP chunks.')
            self.seen_xmp = True
            self.state = 'payload'
            return
        self.state = 'payload'

    def _finish_chunk(self):
        fourcc = self.chunk_fourcc
        if self.format == 'simple':
            self._validate_bitstream(fourcc, bytes(self.collect), self.chunk_size)
            if self.consumed != self.total_size:
                raise ValueError('WebP response simple format contains trailing data or extra chunks.')
            self.state = 'chunk_header'
            return
        if fourcc == b'VP8X':
            self.flags, self.canvas_w, self.canvas_h = self._validate_vp8x(bytes(self.collect))
        elif fourcc in (b'VP8 ', b'VP8L'):
            self._validate_bitstream(fourcc, bytes(self.collect), self.chunk_size,
                                     (self.canvas_w, self.canvas_h))
        elif fourcc == b'ALPH':
            self._validate_alph(bytes(self.collect), self.chunk_size, self.canvas_w, self.canvas_h)
        self.state = 'chunk_header'

    def _validate_vp8x(self, data):
        if len(data) != 10:
            raise ValueError('WebP response VP8X chunk has an invalid length.')
        flags = data[0]
        if flags & 0xc1:
            raise ValueError('WebP response VP8X reserved bits are set.')
        if any(data[1:4]):
            raise ValueError('WebP response VP8X reserved bytes are nonzero.')
        width = 1 + (data[4] | data[5] << 8 | data[6] << 16)
        height = 1 + (data[7] | data[8] << 8 | data[9] << 16)
        if (width > WEBP_MAX_DIMENSION or height > WEBP_MAX_DIMENSION or
                width * height > WEBP_MAX_PIXELS):
            raise ValueError('WebP response dimensions are unsupported or too large.')
        return flags, width, height

    def _validate_bitstream(self, fourcc, data, size, expected=None):
        if fourcc == b'VP8 ':
            tag = data[0] | data[1] << 8 | data[2] << 16
            if tag & 1:
                raise ValueError('WebP response VP8 bitstream is not a key frame.')
            if data[3:6] != b'\x9d\x01\x2a':
                raise ValueError('WebP response VP8 bitstream start code is invalid.')
            width = struct.unpack('<H', data[6:8])[0] & 0x3fff
            height = struct.unpack('<H', data[8:10])[0] & 0x3fff
            if 10 + (tag >> 5) > size:
                raise ValueError('WebP response VP8 bitstream partition size is invalid.')
        else:
            if data[0] != 0x2f:
                raise ValueError('WebP response VP8L bitstream signature is invalid.')
            bits = struct.unpack('<I', data[1:5])[0]
            if bits >> 29:
                raise ValueError('WebP response VP8L bitstream version is unsupported.')
            width = (bits & 0x3fff) + 1
            height = ((bits >> 14) & 0x3fff) + 1
        if (width == 0 or height == 0 or width > WEBP_MAX_DIMENSION or
                height > WEBP_MAX_DIMENSION or width * height > WEBP_MAX_PIXELS):
            raise ValueError('WebP response dimensions are unsupported or too large.')
        if expected is not None and (width, height) != expected:
            raise ValueError('WebP response bitstream dimensions do not match its canvas or frame.')
        return width, height

    def _validate_alph(self, data, size, width, height):
        info = data[0]
        if info & 0xc0:
            raise ValueError('WebP response ALPH reserved bits are set.')
        if ((info >> 4) & 3) > 1:
            raise ValueError('WebP response ALPH preprocessing is unsupported.')
        method = info & 3
        if method > 1:
            raise ValueError('WebP response ALPH compression method is unsupported.')
        if method == 0:
            if size - 1 != width * height:
                raise ValueError('WebP response ALPH raw data size does not match the image dimensions.')
        elif size < 2:
            raise ValueError('WebP response ALPH compressed data is empty.')

    def _take_anmf_header(self):
        raw = self._take(16)
        self.payload_remaining -= 16
        x = 2 * (raw[0] | raw[1] << 8 | raw[2] << 16)
        y = 2 * (raw[3] | raw[4] << 8 | raw[5] << 16)
        width = 1 + (raw[6] | raw[7] << 8 | raw[8] << 16)
        height = 1 + (raw[9] | raw[10] << 8 | raw[11] << 16)
        if raw[15] & 0xfc:
            raise ValueError('WebP response ANMF reserved bits are set.')
        if x + width > self.canvas_w or y + height > self.canvas_h:
            raise ValueError('WebP response ANMF frame is outside the canvas.')
        self.anmf_w = width
        self.anmf_h = height
        self.anmf_seen_alph = False
        self.anmf_seen_bitstream = False
        if self.payload_remaining == 0:
            raise ValueError('WebP response ANMF frame has no bitstream.')
        self.state = 'anmf_chunk_header'

    def _begin_inner_chunk(self, fourcc, size):
        pad = size & 1
        if size + pad > self.payload_remaining:
            raise ValueError('WebP response ANMF chunk extends beyond frame data.')
        if self.chunk_count >= WEBP_MAX_CHUNKS:
            raise ValueError('WebP response contains too many chunks.')
        self.chunk_count += 1
        self.inner_fourcc = fourcc
        self.inner_size = size
        self.inner_remaining = size
        self.inner_pad = pad
        self.inner_collect = bytearray()
        if fourcc == b'ALPH':
            if self.anmf_seen_alph:
                raise ValueError('WebP response ANMF contains multiple ALPH chunks.')
            if self.anmf_seen_bitstream:
                raise ValueError('WebP response ANMF ALPH appears after its bitstream.')
            if not (self.flags & WEBP_FLAG_ALPHA):
                raise ValueError('WebP response ANMF contains ALPH without the alpha flag.')
            if size < 1:
                raise ValueError('WebP response ANMF ALPH chunk is too short.')
            self.anmf_seen_alph = True
            self.inner_kind = 'alph'
            self.inner_target = 1
        elif fourcc in (b'VP8 ', b'VP8L'):
            if self.anmf_seen_bitstream:
                raise ValueError('WebP response ANMF contains multiple bitstreams.')
            need = 10 if fourcc == b'VP8 ' else 5
            if size < need:
                raise ValueError('WebP response ANMF bitstream chunk is too short.')
            self.anmf_seen_bitstream = True
            self.inner_kind = 'bitstream'
            self.inner_target = need
        elif fourcc in WEBP_KNOWN_CHUNKS:
            raise ValueError('WebP response ANMF contains an unsupported subchunk.')
        else:
            if not self.anmf_seen_bitstream:
                raise ValueError('WebP response ANMF unknown subchunk appears before its bitstream.')
            self.inner_kind = 'unknown'
            self.inner_target = 0
        self.state = 'anmf_payload'

    def _finish_inner_chunk(self):
        if self.inner_kind == 'alph':
            self._validate_alph(bytes(self.inner_collect), self.inner_size,
                                self.anmf_w, self.anmf_h)
        elif self.inner_kind == 'bitstream':
            self._validate_bitstream(self.inner_fourcc, bytes(self.inner_collect),
                                     self.inner_size, (self.anmf_w, self.anmf_h))

    def _finish_anmf(self):
        if not self.anmf_seen_bitstream:
            raise ValueError('WebP response ANMF frame has no bitstream.')
        self.frames += 1

    def _finalize(self):
        if not self.started:
            raise ValueError('WebP response contains no image data.')
        if self.format == 'extended':
            if self.flags & WEBP_FLAG_ANIM:
                if not self.seen_anim:
                    raise ValueError('WebP response animated image is missing ANIM.')
                if self.frames < 1:
                    raise ValueError('WebP response animated image contains no frames.')
            elif self.bitstreams != 1:
                raise ValueError('WebP response is missing image data.')
            if self.flags & WEBP_FLAG_ICC and not self.seen_icc:
                raise ValueError('WebP response is missing its ICCP chunk.')
            if self.flags & WEBP_FLAG_EXIF and not self.seen_exif:
                raise ValueError('WebP response is missing its EXIF chunk.')
            if self.flags & WEBP_FLAG_XMP and not self.seen_xmp:
                raise ValueError('WebP response is missing its XMP chunk.')
        self.state = 'done'
        self.done = True


BMP_MAX_DIMENSION = 16384
BMP_MAX_PIXELS = 64 * 1024 * 1024
BMP_CORE_HEADER = 12
BMP_INFO_HEADERS = {40, 52, 56, 108, 124}


def _bmp_contiguous(mask):
    low = mask & -mask
    return ((mask + low) & mask) == 0


class BMPStreamVerifier:
    """Incremental uncompressed BMP header, palette and bitfield policy check.

    Validates the 14-byte file header (size, reserved fields, pixel offset),
    BITMAPCOREHEADER and BITMAPINFOHEADER/V2/V3/V4/V5 dimensions/planes/depth,
    BI_RGB and BI_BITFIELDS uncompressed layouts, sizeImage and pixel bounds,
    bitfield mask ranges/contiguity/non-overlap and 4-byte palette entry
    reserved bytes. Pixel bytes are counted, not interpreted or decoded.
    """
    def __init__(self, total_size):
        self.total_size = total_size
        self.buf = bytearray()
        self.consumed = 0
        self.state = 'file_header'
        self.done = False
        self.off_bits = 0
        self.dib_size = 0
        self.dib = bytearray()
        self.dib_remaining = 0
        self.masks = bytearray()
        self.extra_mask_bytes = 0
        self.palette_remaining = 0
        self.palette_pos = 0
        self.palette_entry_size = 4

    def feed(self, data, final=False):
        if data:
            if self.done:
                raise ValueError('BMP response has trailing data.')
            if self.consumed + len(self.buf) + len(data) > self.total_size:
                raise ValueError('BMP response has trailing data or an unexpected length.')
            self.buf.extend(data)
        self._drain()
        if final and not self.done:
            raise ValueError('BMP response is incomplete.')

    def _take(self, count):
        data = bytes(self.buf[:count])
        del self.buf[:count]
        self.consumed += count
        return data

    def _drain(self):
        while True:
            state = self.state
            if state == 'done':
                if self.buf or self.consumed != self.total_size:
                    raise ValueError('BMP response has trailing data or an unexpected length.')
                return
            if state == 'file_header':
                if len(self.buf) < 14:
                    return
                raw = self._take(14)
                if raw[:2] != b'BM':
                    raise ValueError('BMP response has an invalid signature.')
                size, reserved1, reserved2, off_bits = struct.unpack('<IHHI', raw[2:])
                if size != self.total_size:
                    raise ValueError('BMP response file size does not match the file length.')
                if reserved1 or reserved2:
                    raise ValueError('BMP response file header reserved fields are nonzero.')
                self.off_bits = off_bits
                self.state = 'dib_size'
                continue
            if state == 'dib_size':
                if len(self.buf) < 4:
                    return
                raw = self._take(4)
                size = struct.unpack('<I', raw)[0]
                if size != BMP_CORE_HEADER and size not in BMP_INFO_HEADERS:
                    raise ValueError('BMP response uses an unsupported DIB header size.')
                self.dib_size = size
                self.dib = bytearray(raw)
                self.dib_remaining = size - 4
                self.state = 'dib_rest'
                continue
            if state == 'dib_rest':
                if not self.buf:
                    return
                take = min(len(self.buf), self.dib_remaining)
                self.dib.extend(self._take(take))
                self.dib_remaining -= take
                if self.dib_remaining:
                    continue
                self._parse_dib(bytes(self.dib))
                continue
            if state == 'masks':
                if not self.buf:
                    return
                take = min(len(self.buf), 12 - len(self.masks))
                self.masks.extend(self._take(take))
                if len(self.masks) < 12:
                    continue
                self._validate_mask_bytes(bytes(self.masks), self.pending_mask_bpp)
                self._finish_layout()
                continue
            if state == 'palette':
                if not self.buf:
                    return
                take = min(len(self.buf), self.palette_remaining)
                raw = self._take(take)
                if self.palette_entry_size == 4:
                    for index, value in enumerate(raw):
                        if (self.palette_pos + index) % 4 == 3 and value:
                            raise ValueError('BMP response palette reserved byte is nonzero.')
                self.palette_pos += take
                self.palette_remaining -= take
                if self.palette_remaining == 0:
                    self.state = 'skip'
                continue
            if state == 'skip':
                if self.buf:
                    self._take(len(self.buf))
                if self.consumed == self.total_size:
                    self.state = 'done'
                    self.done = True
                    continue
                return
            raise ValueError('BMP response has an invalid state.')

    def _check_dims(self, width, height):
        if (width <= 0 or height <= 0 or width > BMP_MAX_DIMENSION or
                height > BMP_MAX_DIMENSION or width * height > BMP_MAX_PIXELS):
            raise ValueError('BMP response dimensions are invalid or too large.')

    def _parse_dib(self, dib):
        size = struct.unpack_from('<I', dib, 0)[0]
        self.extra_mask_bytes = 0
        if size == BMP_CORE_HEADER:
            width, height, planes, bpp = struct.unpack_from('<HHHH', dib, 4)
            self._check_dims(width, height)
            if planes != 1:
                raise ValueError('BMP response uses an unsupported plane count.')
            if bpp not in (1, 4, 8, 24):
                raise ValueError('BMP response uses an unsupported bit depth.')
            self.entry_size = 3
            self.palette_entries = (1 << bpp) if bpp <= 8 else 0
            self.required = ((width * bpp + 31) // 32) * 4 * height
        else:
            width, height, planes, bpp, compression, size_image = struct.unpack_from(
                '<iiHHII', dib, 4)
            if width <= 0 or height == 0:
                raise ValueError('BMP response dimensions are invalid or too large.')
            self._check_dims(width, abs(height))
            if planes != 1:
                raise ValueError('BMP response uses an unsupported plane count.')
            if bpp not in (1, 4, 8, 16, 24, 32):
                raise ValueError('BMP response uses an unsupported bit depth.')
            if compression not in (0, 3):
                raise ValueError('BMP response uses an unsupported compression method.')
            if compression == 3 and bpp not in (16, 32):
                raise ValueError('BMP response bitfields require 16- or 32-bit depth.')
            clr_used = struct.unpack_from('<I', dib, 32)[0]
            if bpp <= 8:
                entries = clr_used or (1 << bpp)
                if entries < 1 or entries > (1 << bpp):
                    raise ValueError('BMP response palette entry count is invalid.')
            else:
                entries = clr_used
            self.entry_size = 4
            self.palette_entries = entries
            stride = ((width * bpp + 31) // 32) * 4
            self.required = stride * abs(height)
            if size_image not in (0, self.required):
                raise ValueError('BMP response image size does not match its dimensions.')
            if size == 40 and compression == 3:
                self.extra_mask_bytes = 12
                self.pending_mask_bpp = bpp
            elif compression == 3:
                alpha = struct.unpack_from('<I', dib, 52)[0] if size >= 56 else 0
                self._validate_mask_bytes(dib[40:52], bpp, alpha)
        palette_bytes = self.palette_entries * self.entry_size
        header_end = 14 + size + self.extra_mask_bytes
        palette_end = header_end + palette_bytes
        if self.off_bits < palette_end:
            raise ValueError('BMP response palette or masks extend beyond the pixel data offset.')
        if self.off_bits + self.required != self.total_size:
            raise ValueError('BMP response pixel data size does not match the file length.')
        if size == 40 and compression == 3:
            self.state = 'masks'
            return
        self._finish_layout()

    def _validate_mask_bytes(self, raw, bpp, alpha=None):
        if isinstance(raw, (bytes, bytearray)):
            r, g, b = struct.unpack('<III', raw[:12])
        else:
            r, g, b = raw
        mask_max = (1 << bpp) - 1
        for mask in (r, g, b):
            if mask == 0 or mask > mask_max or not _bmp_contiguous(mask):
                raise ValueError('BMP response bitfield masks are invalid.')
        a = alpha
        if a is None:
            a = 0
        if a:
            if a > mask_max or not _bmp_contiguous(a):
                raise ValueError('BMP response bitfield masks are invalid.')
            if a & (r | g | b):
                raise ValueError('BMP response bitfield masks overlap.')
        if (r & g) or (r & b) or (g & b):
            raise ValueError('BMP response bitfield masks overlap.')

    def _finish_layout(self):
        self.palette_entry_size = self.entry_size
        self.palette_remaining = self.palette_entries * self.entry_size
        self.palette_pos = 0
        if self.palette_remaining:
            self.state = 'palette'
        else:
            self.state = 'skip'


TIFF_MAX_DIRECTORIES = 64
TIFF_MAX_ENTRIES = 512
TIFF_MAX_SAMPLES = 32
TIFF_MAX_DATA_BLOCKS = 65536
TIFF_MAX_VALUE_BYTES = 1024 * 1024
TIFF_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1,
                   8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4}
TIFF_BITS = {1, 2, 4, 8, 16, 32}
TIFF_COMPRESSIONS = {1, 5, 8, 32773, 32946}
TIFF_PHOTOMETRIC = {0, 1, 2, 3, 4, 5, 6, 8, 9, 10}
TIFF_BASE_SAMPLES = {0: 1, 1: 1, 2: 3, 3: 1, 4: 1, 5: 4, 6: 3, 8: 3, 9: 3, 10: 3}
TIFF_CAPTURE_TAGS = {
    258: ({3}, TIFF_MAX_SAMPLES),
    273: ({3, 4}, TIFF_MAX_DATA_BLOCKS),
    279: ({3, 4}, TIFF_MAX_DATA_BLOCKS),
    324: ({3, 4}, TIFF_MAX_DATA_BLOCKS),
    325: ({3, 4}, TIFF_MAX_DATA_BLOCKS),
    338: ({3}, TIFF_MAX_SAMPLES),
    339: ({3}, TIFF_MAX_SAMPLES),
}
TIFF_SCALAR_TAGS = {
    254: ({4}, None, 'new subfile type'),
    255: ({3}, None, 'subfile type'),
    256: ({3, 4}, 'dimensions', 'image width'),
    257: ({3, 4}, 'dimensions', 'image length'),
    259: ({3}, 'compression', 'compression method'),
    262: ({3}, 'photometric', 'photometric interpretation'),
    266: ({3}, 'fill_order', 'fill order'),
    274: ({3}, 'orientation', 'orientation'),
    277: ({3}, 'samples', 'samples per pixel'),
    278: ({3, 4}, 'rows', 'rows per strip'),
    284: ({3}, 'planar', 'planar configuration'),
    296: ({3}, 'resolution', 'resolution unit'),
    317: ({3}, 'predictor', 'predictor'),
    322: ({3, 4}, 'tile', 'tile width'),
    323: ({3, 4}, 'tile', 'tile length'),
}
TIFF_POINTER_TAGS = {34665, 34853, 40965}


class TIFFStreamVerifier:
    """Incremental classic-TIFF directory, tag, layout and range policy check.

    Validates byte order/version, IFD chains and entry tables, tag types and
    counts, required baseline image tags, dimensions and pixel caps, allowed
    compression/photometric/sample settings, color-map counts for palettes,
    strip/tile offsets and byte counts, exact uncompressed strip sizes, and
    data bounds/overlap against header, IFD and tag payload ranges. It seeks
    through the response without buffering pixel data; out-of-line tag
    values must follow their IFD table in the stream. Compressed payloads
    and ancillary/EXIF/SubIFD structures are not decoded or inspected.
    """
    def __init__(self, total_size):
        if total_size < 8:
            raise ValueError('TIFF response is incomplete.')
        self.total_size = total_size
        self.buf = bytearray()
        self.start = 0
        self.received = 0
        self.actions = []
        self.sequence = 0
        self.done = False
        self.order = '<'
        self.ifd_offsets = set()
        self.pending_ifds = 0
        self.pending_values = 0
        self.directories = []
        self.finalized = 0
        self.metadata_ranges = [(0, 8)]
        self.data_ranges = []
        self.data_blocks = 0
        self._schedule(0, 8, self._parse_header)

    def feed(self, data, final=False):
        if data:
            if self.done:
                raise ValueError('TIFF response has trailing data.')
            if self.received + len(data) > self.total_size:
                raise ValueError('TIFF response has trailing data or an unexpected length.')
            self.buf.extend(data)
            self.received += len(data)
        self._drain()
        if final:
            if self.done:
                return
            if self.received != self.total_size:
                raise ValueError('TIFF response is incomplete.')
            if self.actions or self.pending_ifds or self.pending_values:
                raise ValueError('TIFF response is incomplete.')
            if not self.directories or self.finalized != len(self.directories):
                raise ValueError('TIFF response is incomplete.')
            self._check_data_ranges()
            self.done = True

    def _schedule(self, start, end, callback):
        if start < self.start or end < start or end > self.total_size:
            raise ValueError('TIFF response metadata offsets overlap or point backwards.')
        self.sequence += 1
        heapq.heappush(self.actions, (start, self.sequence, end, callback))

    def _drain(self):
        while self.actions:
            start, _, end, callback = self.actions[0]
            if start < self.start:
                raise ValueError('TIFF response metadata offsets overlap or point backwards.')
            if start > self.start:
                skip = min(start - self.start, len(self.buf))
                if skip:
                    del self.buf[:skip]
                    self.start += skip
                if self.start < start:
                    return
            length = end - start
            if length > len(self.buf):
                return
            heapq.heappop(self.actions)
            raw = bytes(self.buf[:length])
            del self.buf[:length]
            self.start += length
            callback(raw)
        if self.buf:
            self.start += len(self.buf)
            self.buf.clear()

    def _parse_header(self, raw):
        if raw[:2] == b'II':
            self.order = '<'
        elif raw[:2] == b'MM':
            self.order = '>'
        else:
            raise ValueError('TIFF response has an invalid byte order.')
        if struct.unpack(self.order + 'H', raw[2:4])[0] != 42:
            raise ValueError('TIFF response has an invalid version or uses BigTIFF.')
        first = struct.unpack(self.order + 'I', raw[4:8])[0]
        if first < 8:
            raise ValueError('TIFF response has an invalid first IFD offset.')
        self._schedule_ifd(first)

    def _schedule_ifd(self, offset):
        if offset in self.ifd_offsets:
            raise ValueError('TIFF response IFD chain contains a cycle.')
        if len(self.ifd_offsets) >= TIFF_MAX_DIRECTORIES:
            raise ValueError('TIFF response contains too many IFDs.')
        if offset < 8 or offset + 6 > self.total_size:
            raise ValueError('TIFF response IFD offset is out of bounds.')
        self.ifd_offsets.add(offset)
        self.pending_ifds += 1
        self._schedule(offset, offset + 2,
                       functools.partial(self._parse_ifd_count, offset))

    def _parse_ifd_count(self, offset, raw):
        count = struct.unpack(self.order + 'H', raw)[0]
        if count > TIFF_MAX_ENTRIES:
            raise ValueError('TIFF response IFD contains too many entries.')
        end = offset + 2 + count * 12 + 4
        if end > self.total_size:
            raise ValueError('TIFF response IFD table is truncated.')
        self._schedule(offset + 2, end,
                       functools.partial(self._parse_ifd_table, offset, count))

    def _parse_ifd_table(self, offset, count, raw):
        self.metadata_ranges.append((offset, offset + 2 + count * 12 + 4))
        state = {'offset': offset, 'tags': set(), 'values': {},
                 'counts': {}, 'pending': 0}
        self.directories.append(state)
        for index in range(count):
            pos = index * 12
            tag, typ, elements = struct.unpack_from(self.order + 'HHI', raw, pos)
            if tag in state['tags']:
                raise ValueError('TIFF response IFD contains duplicate tags.')
            state['tags'].add(tag)
            if typ not in TIFF_TYPE_SIZES:
                raise ValueError('TIFF response has an unsupported tag type.')
            if elements < 1:
                raise ValueError('TIFF response tag has an invalid count.')
            size = elements * TIFF_TYPE_SIZES[typ]
            field = raw[pos + 8:pos + 12]
            if size <= 4:
                value_offset = None
                value_bytes = field[:size]
            else:
                value_offset = struct.unpack(self.order + 'I', field)[0]
                if value_offset < 8 or value_offset + size > self.total_size:
                    raise ValueError('TIFF response tag data is out of bounds.')
                value_bytes = None
                self.metadata_ranges.append((value_offset, value_offset + size))
            if tag in TIFF_CAPTURE_TAGS:
                types, max_count = TIFF_CAPTURE_TAGS[tag]
                if typ not in types:
                    raise ValueError('TIFF response tag %d has an invalid type.' % tag)
                if elements > max_count or size > TIFF_MAX_VALUE_BYTES:
                    raise ValueError('TIFF response tag %d has an invalid count.' % tag)
                if value_offset is None:
                    state['values'][tag] = self._decode_values(
                        typ, elements, value_bytes)
                else:
                    state['pending'] += 1
                    self.pending_values += 1
                    self._schedule(
                        value_offset, value_offset + size,
                        functools.partial(self._capture_tag, state, tag, typ, elements))
            elif tag == 320:
                if typ != 3:
                    raise ValueError('TIFF response color map has an invalid type.')
                if elements > 3 * (1 << 16):
                    raise ValueError('TIFF response color map has an invalid count.')
                state['counts'][tag] = elements
            elif tag in TIFF_SCALAR_TAGS:
                types, rule, label = TIFF_SCALAR_TAGS[tag]
                if typ not in types or elements != 1:
                    raise ValueError('TIFF response %s has an invalid type or count.' % label)
                value = self._decode_values(typ, 1, value_bytes)[0]
                self._validate_scalar(rule, value, label)
                state['values'][tag] = [value]
            elif tag in TIFF_POINTER_TAGS:
                if typ not in (4, 13) or elements != 1:
                    raise ValueError('TIFF response IFD pointer has an invalid type or count.')
                pointer = self._decode_values(typ, 1, value_bytes)[0]
                if pointer < 8 or pointer + 2 > self.total_size:
                    raise ValueError('TIFF response IFD pointer is out of bounds.')
        next_offset = struct.unpack_from(self.order + 'I', raw, count * 12)[0]
        self.pending_ifds -= 1
        if next_offset:
            self._schedule_ifd(next_offset)
        if state['pending'] == 0:
            self._finalize_directory(state)

    def _decode_values(self, typ, count, raw):
        if typ == 3:
            if len(raw) != count * 2:
                raise ValueError('TIFF response tag data is truncated.')
            return list(struct.unpack(self.order + str(count) + 'H', raw))
        if typ in (4, 13):
            if len(raw) != count * 4:
                raise ValueError('TIFF response tag data is truncated.')
            return list(struct.unpack(self.order + str(count) + 'I', raw))
        return list(raw)

    def _validate_scalar(self, rule, value, label):
        if rule == 'dimensions' and value < 1:
            raise ValueError('TIFF response dimensions are invalid or too large.')
        if rule == 'compression' and value not in TIFF_COMPRESSIONS:
            raise ValueError('TIFF response uses an unsupported compression method.')
        if rule == 'photometric' and value not in TIFF_PHOTOMETRIC:
            raise ValueError('TIFF response uses an unsupported photometric interpretation.')
        if rule == 'fill_order' and value not in (1, 2):
            raise ValueError('TIFF response uses an unsupported fill order.')
        if rule == 'orientation' and value not in range(1, 9):
            raise ValueError('TIFF response uses an invalid orientation.')
        if rule == 'samples' and not 1 <= value <= TIFF_MAX_SAMPLES:
            raise ValueError('TIFF response has an invalid samples-per-pixel count.')
        if rule == 'rows' and value < 1:
            raise ValueError('TIFF response has an invalid rows-per-strip value.')
        if rule == 'planar' and value not in (1, 2):
            raise ValueError('TIFF response uses an unsupported planar configuration.')
        if rule == 'resolution' and value not in (1, 2, 3):
            raise ValueError('TIFF response uses an invalid resolution unit.')
        if rule == 'predictor' and value not in (1, 2):
            raise ValueError('TIFF response uses an unsupported predictor.')
        if rule == 'tile' and value < 1:
            raise ValueError('TIFF response tile dimensions are invalid.')

    def _capture_tag(self, state, tag, typ, count, raw):
        state['values'][tag] = self._decode_values(typ, count, raw)
        state['pending'] -= 1
        self.pending_values -= 1
        if state['pending'] == 0:
            self._finalize_directory(state)

    def _finalize_directory(self, state):
        values = state['values']
        tags = state['tags']
        counts = state['counts']
        if 256 not in values or 257 not in values:
            raise ValueError('TIFF response IFD is missing image dimensions.')
        width, height = values[256][0], values[257][0]
        if (width > 16384 or height > 16384 or width * height > 64 * 1024 * 1024):
            raise ValueError('TIFF response dimensions are invalid or too large.')
        if 262 not in values:
            raise ValueError('TIFF response IFD is missing a photometric interpretation.')
        photometric = values[262][0]
        compression = values[259][0] if 259 in values else 1
        spp = values[277][0] if 277 in values else 1
        base = TIFF_BASE_SAMPLES[photometric]
        if spp < base:
            raise ValueError('TIFF response samples per pixel do not match its photometric interpretation.')
        if 258 in values:
            bits = values[258]
            if len(bits) != spp:
                raise ValueError('TIFF response bits-per-sample count does not match samples per pixel.')
            if any(bit not in TIFF_BITS for bit in bits):
                raise ValueError('TIFF response uses an unsupported bit depth.')
        else:
            bits = [1] * spp
        if 339 in values:
            formats = values[339]
            if len(formats) != spp or any(item not in (1, 2, 3, 4) for item in formats):
                raise ValueError('TIFF response uses an invalid sample format.')
        if 338 in values:
            extras = values[338]
            if len(extras) != spp - base or any(item not in (0, 1, 2) for item in extras):
                raise ValueError('TIFF response extra-samples data is invalid.')
        if photometric == 3:
            if spp != 1 or bits[0] > 16:
                raise ValueError('TIFF response palette layout is invalid or too large.')
            if 320 not in counts:
                raise ValueError('TIFF response palette is missing its color map.')
            if counts[320] != 3 * (1 << bits[0]):
                raise ValueError('TIFF response color map count does not match its bit depth.')
        predictor = values[317][0] if 317 in values else 1
        if predictor != 1 and compression not in (5, 8, 32946):
            raise ValueError('TIFF response predictor is not supported with its compression.')
        planar = values[284][0] if 284 in values else 1
        planes = 1 if planar == 1 else spp
        has_strip = 273 in tags or 279 in tags
        has_tile = 324 in tags or 325 in tags
        if has_strip and has_tile:
            raise ValueError('TIFF response mixes strips and tiles.')
        if has_strip:
            if 273 not in values or 279 not in values:
                raise ValueError('TIFF response is missing strip offsets or byte counts.')
            rows_per_strip = values[278][0] if 278 in values else height
            strips_per_plane = (height + rows_per_strip - 1) // rows_per_strip
            expected = strips_per_plane * planes
            offsets, byte_counts = values[273], values[279]
            if len(offsets) != expected or len(byte_counts) != expected:
                raise ValueError('TIFF response strip offset or byte-count count does not match its layout.')
            self.data_blocks += expected
            if self.data_blocks > TIFF_MAX_DATA_BLOCKS:
                raise ValueError('TIFF response contains too many data blocks.')
            for index in range(expected):
                offset, count = offsets[index], byte_counts[index]
                self._validate_block(offset, count)
                if compression == 1:
                    if planar == 1:
                        plane, strip_index = 0, index
                        bits_per_pixel = sum(bits)
                    else:
                        plane = index // strips_per_plane
                        strip_index = index % strips_per_plane
                        bits_per_pixel = bits[plane]
                    rows = min(rows_per_strip, height - strip_index * rows_per_strip)
                    row_bytes = (width * bits_per_pixel + 7) // 8
                    if count != rows * row_bytes:
                        raise ValueError('TIFF response strip byte count does not match its uncompressed layout.')
        elif has_tile:
            if 322 not in values or 323 not in values or 324 not in values or 325 not in values:
                raise ValueError('TIFF response is missing tile metadata.')
            tile_width, tile_length = values[322][0], values[323][0]
            if tile_width > 16384 or tile_length > 16384:
                raise ValueError('TIFF response tile dimensions are invalid or too large.')
            if tile_width % 16 or tile_length % 16:
                raise ValueError('TIFF response tile dimensions are not multiples of 16.')
            across = (width + tile_width - 1) // tile_width
            down = (height + tile_length - 1) // tile_length
            expected = across * down * planes
            offsets, byte_counts = values[324], values[325]
            if len(offsets) != expected or len(byte_counts) != expected:
                raise ValueError('TIFF response tile offset or byte-count count does not match its layout.')
            self.data_blocks += expected
            if self.data_blocks > TIFF_MAX_DATA_BLOCKS:
                raise ValueError('TIFF response contains too many data blocks.')
            for index in range(expected):
                self._validate_block(offsets[index], byte_counts[index])
        else:
            raise ValueError('TIFF response is missing strip or tile data.')
        state['finalized'] = True
        self.finalized += 1

    def _validate_block(self, offset, count):
        if offset < 8 or count < 1 or offset + count > self.total_size:
            raise ValueError('TIFF response data block is out of bounds.')
        self.data_ranges.append((offset, offset + count))

    def _check_data_ranges(self):
        merged = []
        for start, end in sorted(self.metadata_ranges):
            if start >= end:
                continue
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        index = 0
        for start, end in sorted(self.data_ranges):
            while index < len(merged) and merged[index][1] <= start:
                index += 1
            if index < len(merged) and merged[index][0] < end:
                raise ValueError('TIFF response data overlaps its metadata.')


def _tar_octal(field, label):
    text = field.strip(b' \x00')
    if not text or any(byte < 48 or byte > 55 for byte in text):
        raise ValueError('TAR response has an invalid %s field.' % label)
    return int(text, 8)


def _tar_path(raw_name, raw_prefix):
    name = raw_name.split(b'\x00', 1)[0]
    prefix = raw_prefix.split(b'\x00', 1)[0]
    combined = prefix + b'/' + name if prefix else name
    try:
        text = combined.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError('TAR response contains an invalid entry name.')
    if not text or len(text) > TAR_MAX_NAME or any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ValueError('TAR response contains an unsafe or oversized entry name.')
    normalized = text.replace('\\', '/')
    if normalized.startswith('/') or re.match(r'^[A-Za-z]:', normalized):
        raise ValueError('TAR response contains an unsafe entry name.')
    is_dir = normalized.endswith('/')
    core = normalized[:-1] if is_dir else normalized
    if not core or any(part in ('', '.', '..') for part in core.split('/')):
        raise ValueError('TAR response contains an unsafe entry name.')
    return core, is_dir


def has_active_markup(data):
    folded = data.lower()
    return any(marker in folded for marker in ACTIVE_MARKERS)


JSON_MAX_DEPTH = 256
JSON_MAX_NUMBER = 1024
JSON_NUMBER = re.compile(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')
JSON_WHITESPACE = ' \t\r\n'
JSON_HEX = '0123456789abcdefABCDEF'


class JSONStreamVerifier:
    """Incremental RFC 8259 syntax check with a bounded nesting depth."""
    def __init__(self):
        self.stack = []
        self.mode = 'normal'
        self.root_done = False
        self.string_role = None
        self.escaped = False
        self.unicode_digits = 0
        self.number = ''
        self.literal = ''
        self.literal_at = 0

    def feed(self, text, final=False):
        for char in text:
            if self.mode == 'string':
                self._string(char)
            elif self.mode == 'number':
                if char in '0123456789+-.eE':
                    if len(self.number) >= JSON_MAX_NUMBER:
                        raise ValueError('JSON number is too long.')
                    self.number += char
                else:
                    self._end_number()
                    self._normal(char)
            elif self.mode == 'literal':
                self._literal(char)
            else:
                self._normal(char)
        if final:
            if self.mode == 'number':
                self._end_number()
            if self.mode != 'normal' or self.stack or not self.root_done:
                raise ValueError('JSON response is not valid JSON.')

    def _push(self, kind):
        if len(self.stack) >= JSON_MAX_DEPTH:
            raise ValueError('JSON response is nested too deeply.')
        self.stack.append({'kind': kind, 'phase': 'first' if kind == 'array' else 'first_key'})

    def _normal(self, char):
        if char in JSON_WHITESPACE:
            return
        if not self.stack:
            if self.root_done:
                raise ValueError('JSON response is not valid JSON.')
            self.root_done = True
            self._value(char)
            return
        frame = self.stack[-1]
        if frame['kind'] == 'array':
            phase = frame['phase']
            if phase == 'first' and char == ']':
                self.stack.pop()
                return
            if phase in ('first', 'value'):
                frame['phase'] = 'comma'
                self._value(char)
                return
            if char == ']':
                self.stack.pop()
            elif char == ',':
                frame['phase'] = 'value'
            else:
                raise ValueError('JSON response is not valid JSON.')
            return
        phase = frame['phase']
        if phase in ('first_key', 'key'):
            if phase == 'first_key' and char == '}':
                self.stack.pop()
                return
            if char != '"':
                raise ValueError('JSON response is not valid JSON.')
            self.mode = 'string'
            self.string_role = 'key'
            return
        if phase == 'colon':
            if char != ':':
                raise ValueError('JSON response is not valid JSON.')
            frame['phase'] = 'value'
            return
        if phase == 'value':
            frame['phase'] = 'comma'
            self._value(char)
            return
        if char == '}':
            self.stack.pop()
        elif char == ',':
            frame['phase'] = 'key'
        else:
            raise ValueError('JSON response is not valid JSON.')

    def _value(self, char):
        if char == '{':
            self._push('object')
        elif char == '[':
            self._push('array')
        elif char == '"':
            self.mode = 'string'
            self.string_role = 'value'
            self.escaped = False
            self.unicode_digits = 0
        elif char == '-' or '0' <= char <= '9':
            self.number = char
            self.mode = 'number'
        elif char == 't':
            self.literal = 'true'
            self.literal_at = 1
            self.mode = 'literal'
        elif char == 'f':
            self.literal = 'false'
            self.literal_at = 1
            self.mode = 'literal'
        elif char == 'n':
            self.literal = 'null'
            self.literal_at = 1
            self.mode = 'literal'
        else:
            raise ValueError('JSON response is not valid JSON.')

    def _string(self, char):
        if self.unicode_digits:
            if char not in JSON_HEX:
                raise ValueError('JSON response is not valid JSON.')
            self.unicode_digits -= 1
            return
        if self.escaped:
            if char == 'u':
                self.unicode_digits = 4
            elif char not in '"\\/bfnrt':
                raise ValueError('JSON response is not valid JSON.')
            self.escaped = False
            return
        if char == '\\':
            self.escaped = True
        elif char == '"':
            self.mode = 'normal'
            if self.string_role == 'key':
                frame = self.stack[-1] if self.stack else None
                if not frame or frame['kind'] != 'object' or frame['phase'] not in ('first_key', 'key'):
                    raise ValueError('JSON response is not valid JSON.')
                frame['phase'] = 'colon'
            self.string_role = None
        elif ord(char) < 0x20:
            raise ValueError('JSON response is not valid JSON.')

    def _literal(self, char):
        if char != self.literal[self.literal_at]:
            raise ValueError('JSON response is not valid JSON.')
        self.literal_at += 1
        if self.literal_at == len(self.literal):
            self.mode = 'normal'
            self.literal = ''
            self.literal_at = 0

    def _end_number(self):
        if not JSON_NUMBER.fullmatch(self.number):
            raise ValueError('JSON response is not valid JSON.')
        self.number = ''
        self.mode = 'normal'


class CSVStreamVerifier:
    """Incremental RFC 4180-style CSV structure check with consistent field counts.

    Accepts comma delimiters, LF/CRLF record endings (bare CR rejected), double-quote
    quoted fields (including commas, CR/LF and newlines inside quotes), and an
    optional UTF-8 BOM at the very start of the stream.
    """
    def __init__(self):
        self.in_quotes = False
        self.quote_pending = False
        self.after_quote = False
        self.require_lf = False
        self.at_field_start = True
        self.since_newline = False
        self.at_start = True
        self.commas = 0
        self.expected_fields = None

    def feed(self, text, final=False):
        if self.at_start and text:
            if text[0] == '\ufeff':
                text = text[1:]
            self.at_start = False
        for char in text:
            self._char(char)
        if final:
            if self.quote_pending:
                self.quote_pending = False
                self.in_quotes = False
                self.after_quote = True
            if self.in_quotes:
                raise ValueError('CSV response has an unterminated quoted field.')
            if self.require_lf:
                raise ValueError('CSV response ends with a carriage return without a line feed.')
            if self.since_newline:
                self._end_record()

    def _char(self, char):
        if self.require_lf:
            if char != '\n':
                raise ValueError('CSV response has a bare carriage return.')
            self.require_lf = False
            return
        if self.quote_pending:
            self.quote_pending = False
            if char == '"':
                return
            self.in_quotes = False
            self.after_quote = True
        if self.in_quotes:
            if char == '"':
                self.quote_pending = True
            return
        if self.after_quote:
            if char == ',':
                self.after_quote = False
                self._comma()
            elif char == '\n':
                self.after_quote = False
                self._end_record()
            elif char == '\r':
                self.after_quote = False
                self._end_record()
                self.require_lf = True
            else:
                raise ValueError('CSV response has characters after a closing quote.')
            return
        if char == '"':
            if not self.at_field_start:
                raise ValueError('CSV response has a stray quote in an unquoted field.')
            self.in_quotes = True
            self.at_field_start = False
            self.since_newline = True
        elif char == ',':
            self._comma()
        elif char == '\n':
            self._end_record()
        elif char == '\r':
            self._end_record()
            self.require_lf = True
        else:
            self.at_field_start = False
            self.since_newline = True

    def _comma(self):
        self.commas += 1
        self.at_field_start = True
        self.since_newline = True

    def _end_record(self):
        fields = self.commas + 1
        if self.expected_fields is None:
            self.expected_fields = fields
        elif fields != self.expected_fields:
            raise ValueError('CSV response has rows with different numbers of fields.')
        self.commas = 0
        self.at_field_start = True
        self.since_newline = False


def _zip_name_and_path(raw, flags):
    try:
        name = raw.decode('utf-8' if flags & 0x0800 else 'cp437')
    except UnicodeDecodeError:
        raise ValueError('ZIP response contains an invalid entry name.')
    if not name or '\x00' in name or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValueError('ZIP response contains an unsafe entry name.')
    normalized = name.replace('\\', '/')
    if normalized.startswith('/') or re.match(r'^[A-Za-z]:', normalized):
        raise ValueError('ZIP response contains an unsafe entry name.')
    is_dir = normalized.endswith('/')
    core = normalized[:-1] if is_dir else normalized
    if not core or any(part in ('', '.', '..') for part in core.split('/')):
        raise ValueError('ZIP response contains an unsafe entry name.')
    return normalized, is_dir


def _zip_entry_policy(mime, normalized, is_dir):
    lower = normalized.lower()
    base = lower.rsplit('/', 1)[-1]
    suffix = '.' + base.rsplit('.', 1)[1] if '.' in base else ''
    if mime in OOXML_REQUIRED:
        parts = lower.rstrip('/').split('/')
        if any(part in ('activex', 'embeddings') for part in parts):
            raise ValueError('OOXML response contains ActiveX or embedded object parts, which are not supported.')
        if base in ('vbaproject.bin', 'vbadata.xml'):
            raise ValueError('OOXML response contains macros, which are not supported.')
        if not is_dir and suffix in (ARCHIVE_DANGEROUS_EXTENSIONS - {'.xml'}):
            raise ValueError('OOXML response contains an executable or active part.')
    elif not is_dir and suffix in ARCHIVE_DANGEROUS_EXTENSIONS:
        raise ValueError('ZIP response contains an executable or active entry.')


class ZIPStreamVerifier:
    """Incremental ZIP/OOXML container, checksum and safety-policy check.

    Requires non-ZIP64 single-disk archives whose local headers carry sizes (no
    data descriptors), allows stored/deflate entries, rejects encryption, unsafe
    paths, duplicate names, dangerous extensions, OOXML macro/ActiveX/embedded
    parts and excessive expansion, and checks local/central/EOCD consistency and
    entry CRCs across the whole stream.
    """
    def __init__(self, mime, total_size):
        self.mime = mime
        self.total_size = total_size
        self.buf = bytearray()
        self.consumed = 0
        self.state = 'next'
        self.central_started = False
        self.local = []
        self.central = []
        self.paths = set()
        self.files = set()
        self.declared_uncompressed = 0
        self.actual_uncompressed = 0
        self.cd_start = None
        self.cd_bytes = 0
        self.entry = None
        self.comment_left = 0
        self.done = False

    def feed(self, data, final=False):
        if data:
            if self.done:
                raise ValueError('ZIP response has trailing data.')
            self.buf.extend(data)
        self._drain()
        if final and not self.done:
            raise ValueError('ZIP response is incomplete.')

    def _take(self, count):
        data = bytes(self.buf[:count])
        del self.buf[:count]
        self.consumed += count
        return data

    def _drain(self):
        while True:
            if self.state == 'done':
                if self.buf or self.consumed != self.total_size:
                    raise ValueError('ZIP response has trailing data or an unexpected length.')
                return
            if self.state == 'comment':
                if not self.buf:
                    return
                count = min(len(self.buf), self.comment_left)
                self._take(count)
                self.comment_left -= count
                if self.comment_left == 0:
                    self.state = 'done'
                    self.done = True
                continue
            if self.state == 'data':
                if not self._data():
                    return
                continue
            if len(self.buf) < 4:
                return
            signature = bytes(self.buf[:4])
            if signature == b'PK\x03\x04':
                if self.central_started:
                    raise ValueError('ZIP response has local entries after its central directory.')
                if len(self.buf) < 30:
                    return
                _, _, flags, method, _, _, crc, comp_size, uncomp_size, name_len, extra_len = struct.unpack_from(
                    '<IHHHHHIIIHH', self.buf, 0)
                if name_len > ZIP_MAX_NAME:
                    raise ValueError('ZIP response contains an oversized entry name.')
                header_len = 30 + name_len + extra_len
                if len(self.buf) < header_len:
                    return
                offset = self.consumed
                raw = self._take(header_len)
                raw_name = raw[30:30 + name_len]
                self._local_entry(offset, flags, method, crc, comp_size, uncomp_size, raw_name, header_len)
            elif signature == b'PK\x01\x02':
                if len(self.buf) < 46:
                    return
                (_, _, _, _, _, _, _, _, _, _, name_len, extra_len, comment_len,
                 _, _, _, _) = struct.unpack_from('<IHHHHHHIIIHHHHHII', self.buf, 0)
                if name_len > ZIP_MAX_NAME:
                    raise ValueError('ZIP response contains an oversized entry name.')
                header_len = 46 + name_len + extra_len + comment_len
                if len(self.buf) < header_len:
                    return
                offset = self.consumed
                raw = self._take(header_len)
                self._central_entry(offset, raw, name_len, header_len)
            elif signature == b'PK\x05\x06':
                if len(self.buf) < 22:
                    return
                offset = self.consumed
                raw = self._take(22)
                self._eocd(offset, raw)
            elif signature == b'PK\x07\x08':
                raise ValueError('ZIP response uses data descriptors, which are not supported.')
            elif signature in (b'PK\x06\x06', b'PK\x06\x07', b'PK\x05\x05'):
                raise ValueError('ZIP64 and split archives are not supported.')
            else:
                raise ValueError('ZIP response has an invalid record signature.')

    def _local_entry(self, offset, flags, method, crc, comp_size, uncomp_size, raw_name, header_len):
        if len(self.local) >= ZIP_MAX_ENTRIES:
            raise ValueError('ZIP response contains too many entries.')
        if flags & 0x0001 or flags & 0x0040:
            raise ValueError('ZIP response contains encrypted entries.')
        if flags & 0x0008:
            raise ValueError('ZIP response uses data descriptors, which are not supported.')
        if flags & ~ZIP_ALLOWED_FLAGS:
            raise ValueError('ZIP response uses unsupported entry flags.')
        if method not in (0, 8):
            raise ValueError('ZIP response uses an unsupported compression method.')
        if comp_size == 0xffffffff or uncomp_size == 0xffffffff:
            raise ValueError('ZIP64 archives are not supported.')
        if uncomp_size > ZIP_MAX_ENTRY_UNCOMPRESSED:
            raise ValueError('ZIP response entry is too large.')
        if comp_size == 0 and uncomp_size != 0:
            raise ValueError('ZIP response has an invalid compressed size.')
        normalized, is_dir = _zip_name_and_path(raw_name, flags)
        _zip_entry_policy(self.mime, normalized, is_dir)
        key = normalized.rstrip('/').casefold()
        if key in self.paths:
            raise ValueError('ZIP response contains duplicate entry names.')
        self.paths.add(key)
        if not is_dir:
            self.files.add(key)
        self.declared_uncompressed += uncomp_size
        if self.declared_uncompressed > ZIP_MAX_TOTAL_UNCOMPRESSED:
            raise ValueError('ZIP response expands beyond the allowed size.')
        if uncomp_size > ZIP_MAX_RATIO_FLOOR and uncomp_size > max(1, comp_size) * ZIP_MAX_RATIO:
            raise ValueError('ZIP response compression ratio is too high.')
        data_start = offset + header_len
        if data_start + comp_size > self.total_size:
            raise ValueError('ZIP response entry extends beyond the file.')
        entry = {
            'offset': offset, 'flags': flags, 'method': method, 'crc': crc,
            'csize': comp_size, 'usize': uncomp_size, 'name': raw_name,
            'left': comp_size, 'done_crc': 0, 'done_size': 0, 'inflater': None,
        }
        self.local.append(entry)
        if comp_size == 0:
            self._finish_entry(entry)
            self.state = 'next'
        else:
            self.entry = entry
            self.state = 'data'

    def _central_entry(self, offset, raw, name_len, header_len):
        (_, _, _, flags, method, _, _, crc, comp_size, uncomp_size, _, _, _, disk_start,
         _, _, local_offset) = struct.unpack_from('<IHHHHHHIIIHHHHHII', raw, 0)
        if disk_start != 0:
            raise ValueError('ZIP response spans multiple disks.')
        if flags & 0x0001 or flags & 0x0040:
            raise ValueError('ZIP response contains encrypted entries.')
        if len(self.central) >= len(self.local):
            raise ValueError('ZIP response central directory does not match local headers.')
        local = self.local[len(self.central)]
        raw_name = raw[46:46 + name_len]
        if (flags != local['flags'] or method != local['method'] or crc != local['crc'] or
                comp_size != local['csize'] or uncomp_size != local['usize'] or
                raw_name != local['name'] or local_offset != local['offset']):
            raise ValueError('ZIP response central directory does not match local headers.')
        if offset + header_len > self.total_size:
            raise ValueError('ZIP response central directory extends beyond the file.')
        if self.cd_start is None:
            self.cd_start = offset
        self.cd_bytes += header_len
        self.central.append(raw_name)
        self.central_started = True

    def _eocd(self, offset, raw):
        (_, disk_no, cd_disk, entries_disk, entries_total, cd_size, cd_offset,
         comment_len) = struct.unpack_from('<IHHHHIIH', raw, 0)
        if disk_no or cd_disk or entries_disk != entries_total:
            raise ValueError('ZIP response spans multiple disks.')
        if entries_total == 0xffff or cd_size == 0xffffffff or cd_offset == 0xffffffff:
            raise ValueError('ZIP64 archives are not supported.')
        if entries_total != len(self.local) or entries_total != len(self.central):
            raise ValueError('ZIP response entry count does not match its directory.')
        if entries_total == 0:
            if cd_size != 0 or cd_offset != 0 or self.cd_bytes != 0:
                raise ValueError('ZIP response central directory offset or size is invalid.')
        elif cd_offset != self.cd_start or cd_size != self.cd_bytes:
            raise ValueError('ZIP response central directory offset or size is invalid.')
        if offset != cd_offset + cd_size or offset + 22 + comment_len != self.total_size:
            raise ValueError('ZIP response is incomplete or has trailing data.')
        if self.mime in OOXML_REQUIRED:
            for required in ('[content_types].xml',) + OOXML_REQUIRED[self.mime]:
                if required not in self.files:
                    raise ValueError('OOXML response is missing required document parts.')
        self.comment_left = comment_len
        if comment_len:
            self.state = 'comment'
        else:
            self.state = 'done'
            self.done = True

    def _data(self):
        entry = self.entry
        if not self.buf:
            return False
        count = min(len(self.buf), entry['left'], 65536)
        chunk = self._take(count)
        entry['left'] -= count
        if entry['method'] == 0:
            self._count_output(entry, chunk)
        else:
            if entry['inflater'] is None:
                entry['inflater'] = zlib.decompressobj(-15)
            allowed = min(
                entry['usize'] - entry['done_size'],
                ZIP_MAX_TOTAL_UNCOMPRESSED - self.actual_uncompressed,
            )
            try:
                out = entry['inflater'].decompress(chunk, allowed + 1)
            except zlib.error:
                raise ValueError('ZIP response has corrupt compressed data.')
            if len(out) > allowed:
                raise ValueError('ZIP response entry exceeds its declared size.')
            self._count_output(entry, out)
            if entry['inflater'].unconsumed_tail:
                raise ValueError('ZIP response has corrupt compressed data.')
        if entry['left'] == 0:
            self._finish_entry(entry)
            self.entry = None
            self.state = 'next'
        return True

    def _count_output(self, entry, output):
        if not output:
            return
        entry['done_size'] += len(output)
        if entry['done_size'] > entry['usize']:
            raise ValueError('ZIP response entry exceeds its declared size.')
        self.actual_uncompressed += len(output)
        if self.actual_uncompressed > ZIP_MAX_TOTAL_UNCOMPRESSED:
            raise ValueError('ZIP response expands beyond the allowed size.')
        entry['done_crc'] = zlib.crc32(output, entry['done_crc'])

    def _finish_entry(self, entry):
        if entry['method'] == 8:
            if entry['inflater'] is None:
                raise ValueError('ZIP response has corrupt compressed data.')
            try:
                tail = entry['inflater'].flush()
            except zlib.error:
                raise ValueError('ZIP response has corrupt compressed data.')
            self._count_output(entry, tail)
            if not entry['inflater'].eof or entry['inflater'].unused_data:
                raise ValueError('ZIP response compressed size does not match its data.')
        if entry['done_size'] != entry['usize'] or (entry['done_crc'] & 0xffffffff) != entry['crc']:
            raise ValueError('ZIP response entry size or checksum does not match its data.')


class GZIPStreamVerifier:
    """Incremental RFC 1952 GZIP member, header, checksum and expansion check.

    Allows concatenated members (bounded count), validates optional header
    fields and header CRC, checks deflate CRC32/ISIZE across the whole stream,
    rejects reserved flags, unsupported methods, trailing bytes and excessive
    expansion, and keeps decompressed output bounded.
    """
    def __init__(self, total_size):
        self.total_size = total_size
        self.buf = bytearray()
        self.consumed = 0
        self.state = 'header'
        self.done = False
        self.flags = 0
        self.header_crc = 0
        self.stages = []
        self.extra_left = 0
        self.field_left = 0
        self.inflater = None
        self.members = 0
        self.member_out = 0
        self.member_crc = 0
        self.total_out = 0

    def feed(self, data, final=False):
        if data:
            if self.done:
                raise ValueError('GZIP response has trailing data.')
            if self.consumed + len(self.buf) + len(data) > self.total_size:
                raise ValueError('GZIP response has trailing data or an unexpected length.')
            self.buf.extend(data)
        self._drain()
        if final and not self.done:
            raise ValueError('GZIP response is incomplete.')

    def _take(self, count):
        data = bytes(self.buf[:count])
        del self.buf[:count]
        self.consumed += count
        return data

    def _drain(self):
        while True:
            if self.state == 'done':
                if self.buf or self.consumed != self.total_size:
                    raise ValueError('GZIP response has trailing data or an unexpected length.')
                return
            if self.state == 'deflate':
                if not self._deflate():
                    return
                continue
            if self.state == 'next':
                if not self.buf:
                    if self.consumed == self.total_size:
                        self.state = 'done'
                        self.done = True
                    return
                if self.members >= GZIP_MAX_MEMBERS:
                    raise ValueError('GZIP response contains too many members.')
                self.state = 'header'
                continue
            if self.state == 'trailer':
                if len(self.buf) < 8:
                    return
                raw = self._take(8)
                crc, size = struct.unpack('<II', raw)
                if (self.member_crc & 0xffffffff) != crc or (self.member_out & 0xffffffff) != size:
                    raise ValueError('GZIP response size or checksum does not match its data.')
                self.members += 1
                self.state = 'next'
                continue
            if self.state == 'header':
                if len(self.buf) < 10:
                    return
                raw = self._take(10)
                if raw[:2] != b'\x1f\x8b':
                    raise ValueError('GZIP response has an invalid member header or trailing data.')
                if raw[2] != 8:
                    raise ValueError('GZIP response uses an unsupported compression method.')
                self.flags = raw[3]
                if self.flags & 0xe0:
                    raise ValueError('GZIP response uses reserved header flags.')
                self.header_crc = zlib.crc32(raw, 0)
                self.stages = []
                if self.flags & 0x04:
                    self.stages.append('extra')
                if self.flags & 0x08:
                    self.stages.append('fname')
                if self.flags & 0x10:
                    self.stages.append('fcomment')
                if self.flags & 0x02:
                    self.stages.append('hcrc')
                self._advance_header()
                continue
            if self.state == 'extra_len':
                if len(self.buf) < 2:
                    return
                raw = self._take(2)
                if self.flags & 0x02:
                    self.header_crc = zlib.crc32(raw, self.header_crc)
                self.extra_left = struct.unpack('<H', raw)[0]
                if self.extra_left:
                    self.state = 'extra'
                else:
                    self._advance_header()
                continue
            if self.state == 'extra':
                if not self.buf:
                    return
                raw = self._take(min(len(self.buf), self.extra_left, 65536))
                if self.flags & 0x02:
                    self.header_crc = zlib.crc32(raw, self.header_crc)
                self.extra_left -= len(raw)
                if self.extra_left == 0:
                    self._advance_header()
                continue
            if self.state in ('fname', 'fcomment'):
                if not self.buf:
                    return
                end = self.buf.find(0)
                if end < 0:
                    take = min(len(self.buf), self.field_left)
                    if take == 0 or self.field_left == 0:
                        raise ValueError('GZIP response header field is too long.')
                    raw = self._take(take)
                    self.field_left -= take
                    if self.flags & 0x02:
                        self.header_crc = zlib.crc32(raw, self.header_crc)
                    if self.field_left == 0:
                        raise ValueError('GZIP response header field is too long.')
                else:
                    count = end + 1
                    if count > self.field_left:
                        raise ValueError('GZIP response header field is too long.')
                    raw = self._take(count)
                    self.field_left -= count
                    if self.flags & 0x02:
                        self.header_crc = zlib.crc32(raw, self.header_crc)
                    self._advance_header()
                continue
            if self.state == 'hcrc':
                if len(self.buf) < 2:
                    return
                raw = self._take(2)
                if (self.header_crc & 0xffff) != struct.unpack('<H', raw)[0]:
                    raise ValueError('GZIP response header checksum does not match.')
                self._advance_header()
                continue
            raise ValueError('GZIP response has an invalid state.')

    def _advance_header(self):
        if self.stages:
            stage = self.stages.pop(0)
            if stage == 'extra':
                self.state = 'extra_len'
            elif stage == 'fname':
                self.state = 'fname'
                self.field_left = GZIP_MAX_FIELD
            elif stage == 'fcomment':
                self.state = 'fcomment'
                self.field_left = GZIP_MAX_FIELD
            else:
                self.state = 'hcrc'
        else:
            self.state = 'deflate'
            self.inflater = zlib.decompressobj(-15)
            self.member_out = 0
            self.member_crc = 0

    def _deflate(self):
        if not self.buf:
            return False
        chunk = self._take(min(len(self.buf), 65536))
        try:
            out = self.inflater.decompress(chunk, GZIP_OUTPUT_CHUNK)
        except zlib.error:
            raise ValueError('GZIP response has corrupt compressed data.')
        unused = self.inflater.unused_data
        tail = self.inflater.unconsumed_tail
        leftover = tail if len(tail) >= len(unused) else unused
        if leftover:
            self.buf[0:0] = leftover
            self.consumed -= len(leftover)
        if out:
            self.member_out += len(out)
            self.total_out += len(out)
            if self.total_out > GZIP_MAX_UNCOMPRESSED:
                raise ValueError('GZIP response expands beyond the allowed size.')
            self.member_crc = zlib.crc32(out, self.member_crc)
            if (self.total_out > GZIP_MAX_RATIO_FLOOR and
                    self.total_out > max(1, self.total_size) * GZIP_MAX_RATIO):
                raise ValueError('GZIP response compression ratio is too high.')
        if self.inflater.eof:
            self.state = 'trailer'
        return True


class TARStreamVerifier:
    """Incremental POSIX ustar TAR structure, checksum and path-policy check.

    Accepts regular files and directories only, rejects links, devices, sparse
    and PAX/GNU extension metadata, validates header checksums, octal fields,
    entry padding, the two-block end marker and trailing zero padding, bounds
    entry names/counts/content, and rejects unsafe/duplicate paths and
    dangerous filename extensions.
    """
    def __init__(self, total_size):
        if total_size % TAR_BLOCK != 0:
            raise ValueError('TAR response length is not a multiple of 512 bytes.')
        self.total_size = total_size
        self.buf = bytearray()
        self.consumed = 0
        self.state = 'header'
        self.done = False
        self.paths = set()
        self.entries = 0
        self.declared_content = 0
        self.data_left = 0
        self.pad_left = 0
        self.zero_bytes = 0

    def feed(self, data, final=False):
        if data:
            if self.done:
                raise ValueError('TAR response has trailing data.')
            if self.consumed + len(self.buf) + len(data) > self.total_size:
                raise ValueError('TAR response has trailing data or an unexpected length.')
            self.buf.extend(data)
        self._drain()
        if final and not self.done:
            raise ValueError('TAR response is incomplete.')

    def _take(self, count):
        data = bytes(self.buf[:count])
        del self.buf[:count]
        self.consumed += count
        return data

    def _drain(self):
        while True:
            if self.state == 'done':
                if self.buf or self.consumed != self.total_size:
                    raise ValueError('TAR response has trailing data or an unexpected length.')
                return
            if self.state == 'header':
                if len(self.buf) < TAR_BLOCK:
                    return
                raw = self._take(TAR_BLOCK)
                if not any(raw):
                    self.zero_bytes = TAR_BLOCK
                    self.state = 'end'
                else:
                    self._header(raw)
                continue
            if self.state == 'data':
                if not self._data():
                    return
                continue
            if self.state == 'pad':
                if not self._pad():
                    return
                continue
            if self.state == 'end':
                if not self._end():
                    return
                continue
            raise ValueError('TAR response has an invalid state.')

    def _header(self, raw):
        offset = self.consumed - TAR_BLOCK
        if self.entries >= TAR_MAX_ENTRIES:
            raise ValueError('TAR response contains too many entries.')
        stored = _tar_octal(raw[148:156], 'checksum')
        computed = sum(raw[:148]) + 8 * 32 + sum(raw[156:])
        if stored != computed:
            raise ValueError('TAR response header checksum does not match.')
        if raw[257:262] != b'ustar' or raw[262] not in (0, 32) or raw[263:265] not in TAR_VERSIONS:
            raise ValueError('TAR response uses an unsupported header format.')
        kind = raw[156:157]
        if kind not in TAR_TYPES:
            raise ValueError('TAR response contains an unsupported entry type.')
        size = _tar_octal(raw[124:136], 'size')
        if kind == b'5' and size != 0:
            raise ValueError('TAR response directory entry has nonzero size.')
        core, path_is_dir = _tar_path(raw[0:100], raw[345:500])
        if kind != b'5' and path_is_dir:
            raise ValueError('TAR response regular file name ends with a slash.')
        key = core.casefold()
        if key in self.paths:
            raise ValueError('TAR response contains duplicate entry names.')
        self.paths.add(key)
        if kind != b'5':
            base = core.rsplit('/', 1)[-1].lower()
            suffix = '.' + base.rsplit('.', 1)[1] if '.' in base else ''
            if suffix in ARCHIVE_DANGEROUS_EXTENSIONS:
                raise ValueError('TAR response contains an executable or active entry.')
        padded = ((size + TAR_BLOCK - 1) // TAR_BLOCK) * TAR_BLOCK
        if offset + TAR_BLOCK + padded > self.total_size:
            raise ValueError('TAR response entry extends beyond the file.')
        self.entries += 1
        self.declared_content += size
        if self.declared_content > TAR_MAX_TOTAL_CONTENT:
            raise ValueError('TAR response content exceeds the allowed size.')
        self.data_left = size
        self.pad_left = padded - size
        if size:
            self.state = 'data'
        elif self.pad_left:
            self.state = 'pad'
        else:
            self.state = 'header'

    def _data(self):
        if not self.buf:
            return False
        take = min(len(self.buf), self.data_left, 65536)
        self._take(take)
        self.data_left -= take
        if self.data_left == 0:
            self.state = 'pad' if self.pad_left else 'header'
        return True

    def _pad(self):
        if not self.buf:
            return False
        take = min(len(self.buf), self.pad_left, 65536)
        raw = self._take(take)
        if any(raw):
            raise ValueError('TAR response entry padding is not zero.')
        self.pad_left -= take
        if self.pad_left == 0:
            self.state = 'header'
        return True

    def _end(self):
        if self.buf:
            raw = self._take(len(self.buf))
            if any(raw):
                raise ValueError('TAR response has trailing data after its end-of-archive marker.')
            self.zero_bytes += len(raw)
        if self.consumed == self.total_size:
            if self.zero_bytes < 2 * TAR_BLOCK:
                raise ValueError('TAR response is missing its end-of-archive marker.')
            self.state = 'done'
            self.done = True
            return True
        return False


def signature(data):
    if data.startswith(b'\xff\xd8\xff'):return 'jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):return 'png'
    if data.startswith((b'GIF87a', b'GIF89a')):return 'gif'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':return 'webp'
    if data[:4] == b'RIFF' and data[8:12] == b'WAVE':return 'wav'
    if data.startswith(b'%PDF-'):return 'pdf'
    if data.startswith((b'PK\x03\x04', b'PK\x05\x06', b'PK\x07\x08')):return 'zip'
    if data[4:8] == b'ftyp':
        if data[8:12] in {b'avif', b'avis'}:return 'avif'
        if data[8:12] in {b'heic', b'heix', b'hevc', b'hevx'}:return 'heic'
        return 'iso'
    if data.startswith(b'ID3') or len(data)>1 and data[0] == 0xff and data[1] & 0xe0 == 0xe0:return 'mp3'
    if data.startswith(b'OggS'):return 'ogg'
    if data.startswith(b'fLaC'):return 'flac'
    if data.startswith(b'\x1a\x45\xdf\xa3'):return 'webm'
    if data.startswith(b'BM'):return 'bmp'
    if data.startswith((b'II*\x00', b'MM\x00*')):return 'tiff'
    if data.startswith(b'\x1f\x8b'):return 'gzip'
    if data.startswith((b'Rar!\x1a\x07\x00', b'Rar!\x1a\x07\x01\x00')):return 'rar'
    if len(data)>262 and data[257:262] == b'ustar':return 'tar'
    return None


def verify_prefix(mime, data, final=False):
    if mime not in SUPPORTED_MIMES:raise ValueError('Unsupported file type.')
    if mime in TEXT_MIMES:
        if b'\x00' in data:raise ValueError('Text response contains binary data.')
        try:codecs.getincrementaldecoder('utf-8')().decode(data, final=final)
        except UnicodeDecodeError:raise ValueError('Text response is not UTF-8.')
        if has_active_markup(data):
            raise ValueError('Active web content is not supported.')
        return
    detected=signature(data)
    allowed={
        'image/jpeg':{'jpeg'}, 'image/png':{'png'}, 'image/gif':{'gif'},
        'image/webp':{'webp'}, 'image/bmp':{'bmp'}, 'image/tiff':{'tiff'},
        'image/avif':{'avif'}, 'image/heic':{'heic'},
        'application/pdf':{'pdf'}, 'audio/mpeg':{'mp3'},
        'audio/wav':{'wav'}, 'audio/x-wav':{'wav'},
        'audio/ogg':{'ogg'}, 'video/ogg':{'ogg'}, 'audio/flac':{'flac'},
        'audio/webm':{'webm'}, 'video/webm':{'webm'},
        'application/gzip':{'gzip'}, 'application/x-rar-compressed':{'rar'},
        'application/vnd.rar':{'rar'}, 'application/x-tar':{'tar'},
    }
    if mime in ZIP_MIMES:expected={'zip'}
    elif mime in ISO_MIMES:expected={'iso'}
    elif mime == 'application/octet-stream':expected={'jpeg','png','gif','webp','wav','pdf','zip','iso','avif','heic','mp3','ogg','flac','webm','bmp','tiff','gzip','rar','tar'}
    else:expected=allowed.get(mime,set())
    if detected not in expected:raise ValueError('File contents do not match a supported file type.')


def text_stream_verifier(prefix, mime='text/plain'):
    """Continue UTF-8/NUL, active-markup, JSON and CSV structure validation."""
    decoder = codecs.getincrementaldecoder('utf-8')()
    text = decoder.decode(prefix, final=False)
    overlap = prefix[-_MARKER_OVERLAP:].lower()
    json_check = JSONStreamVerifier() if mime == 'application/json' else None
    csv_check = CSVStreamVerifier() if mime == 'text/csv' else None
    if json_check:json_check.feed(text)
    elif csv_check:csv_check.feed(text)
    def check(chunk, final=False):
        nonlocal overlap
        if b'\x00' in chunk:raise ValueError('Text response contains binary data.')
        if chunk:
            window = overlap + chunk.lower()
            if has_active_markup(window):raise ValueError('Active web content is not supported.')
            overlap = window[-_MARKER_OVERLAP:]
        try:text = decoder.decode(chunk, final=final)
        except UnicodeDecodeError:raise ValueError('Text response is not UTF-8.')
        if json_check:
            try:json_check.feed(text, final=final)
            except ValueError:raise ValueError('JSON response is not valid JSON.')
        elif csv_check:csv_check.feed(text, final=final)
    return check


def stream_verifier(prefix, mime, total_size):
    """Continue whole-stream checks for text, ZIP/OOXML, GZIP, TAR, PNG, GIF, JPEG, WebP, BMP and TIFF responses."""
    if mime in TEXT_MIMES:
        return text_stream_verifier(prefix, mime)
    if mime in ZIP_MIMES:
        check = ZIPStreamVerifier(mime, total_size)
        check.feed(prefix)
        return check.feed
    if mime == 'application/gzip':
        check = GZIPStreamVerifier(total_size)
        check.feed(prefix)
        return check.feed
    if mime == 'application/x-tar':
        check = TARStreamVerifier(total_size)
        check.feed(prefix)
        return check.feed
    if mime == 'image/png':
        check = PNGStreamVerifier(total_size)
        check.feed(prefix)
        return check.feed
    if mime == 'image/gif':
        check = GIFStreamVerifier(total_size)
        check.feed(prefix)
        return check.feed
    if mime == 'image/jpeg':
        check = JPEGStreamVerifier(total_size)
        check.feed(prefix)
        return check.feed
    if mime == 'image/webp':
        check = WebPStreamVerifier(total_size)
        check.feed(prefix)
        return check.feed
    if mime == 'image/bmp':
        check = BMPStreamVerifier(total_size)
        check.feed(prefix)
        return check.feed
    if mime == 'image/tiff':
        check = TIFFStreamVerifier(total_size)
        check.feed(prefix)
        return check.feed
    return None
