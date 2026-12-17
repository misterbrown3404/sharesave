"""Small, explicit file-signature gate for the direct-file relay.

This checks container headers, not the safety or full structure of a document.
"""
import codecs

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


def text_stream_verifier(prefix):
    """Continue UTF-8/NUL and active-markup validation after prefix checks."""
    decoder = codecs.getincrementaldecoder('utf-8')()
    decoder.decode(prefix, final=False)
    overlap = prefix[-_MARKER_OVERLAP:].lower()
    def check(chunk, final=False):
        nonlocal overlap
        if b'\x00' in chunk:raise ValueError('Text response contains binary data.')
        if chunk:
            window = overlap + chunk.lower()
            if has_active_markup(window):raise ValueError('Active web content is not supported.')
            overlap = window[-_MARKER_OVERLAP:]
        try:decoder.decode(chunk, final=final)
        except UnicodeDecodeError:raise ValueError('Text response is not UTF-8.')
    return check
