"""Small, explicit file-signature gate for the direct-file relay.

This checks container headers, JSON syntax and CSV structure; not safety or semantics.
"""
import codecs, re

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
