"""Authorized media resolution policy, URL classification and yt-dlp normalization.

This module does not touch the network. It classifies HTTPS URLs by platform,
normalizes yt-dlp metadata into bounded public format choices, and maps
extractor failures to honest unsupported-source errors. Authentication, private
content, DRM and access-control bypasses are deliberately out of scope.
"""
import ipaddress
import math
import re
from urllib.parse import parse_qs, urlsplit

LIMIT_BYTES = 32 * 1024 * 1024
MAX_CHOICES = 24
MAX_SELECTOR_LENGTH = 129
FORMAT_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')
SELECTOR_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}(?:\+[A-Za-z0-9][A-Za-z0-9_.-]{0,63})?$')

EXTENSION_MIMES = {
    'mp4': 'video/mp4', 'm4v': 'video/mp4', 'mov': 'video/quicktime',
    'webm': 'video/webm', 'm4a': 'audio/mp4', 'mp3': 'audio/mpeg',
    'ogg': 'audio/ogg', 'oga': 'audio/ogg', 'opus': 'audio/ogg',
    'wav': 'audio/wav', 'flac': 'audio/flac',
}
AUDIO_EXTS = {'m4a', 'mp3', 'ogg', 'oga', 'opus', 'wav', 'flac'}
VIDEO_EXTS = {'mp4', 'm4v', 'mov', 'webm'}
MP4_AUDIO = {'m4a', 'mp4', 'aac'}
WEBM_AUDIO = {'webm', 'ogg', 'oga', 'opus'}
ALLOWED_PROTOCOLS = {'https', 'http', 'm3u8', 'm3u8_native', 'http_dash_segments',
                     'http_dash_fragments', 'dash', 'https+http'}
PLATFORM_LABELS = {
    'facebook': 'Facebook', 'instagram': 'Instagram', 'tiktok': 'TikTok',
    'threads': 'Threads', 'x': 'X', 'reddit': 'Reddit',
    'pinterest': 'Pinterest', 'mastodon': 'Mastodon', 'youtube': 'YouTube',
    'vimeo': 'Vimeo', 'dailymotion': 'Dailymotion',
    'soundcloud': 'SoundCloud', 'twitch': 'Twitch',
    'streamable': 'Streamable', 'imgur': 'Imgur',
    'archive': 'Internet Archive', 'wikimedia': 'Wikimedia',
    'generic': 'Web media',
}
PLATFORM_DOMAINS = (
    ('facebook', ('facebook.com', 'fb.com', 'fb.watch', 'm.facebook.com')),
    ('instagram', ('instagram.com', 'instagr.am')),
    ('tiktok', ('tiktok.com',)),
    ('threads', ('threads.com', 'threads.net')),
    ('x', ('x.com', 'twitter.com', 't.co')),
    ('reddit', ('reddit.com', 'redd.it', 'redditmedia.com')),
    ('pinterest', ('pinterest.com', 'pin.it')),
    ('mastodon', ('mastodon.social',)),
    ('youtube', ('youtube.com', 'youtu.be')),
    ('vimeo', ('vimeo.com',)),
    ('dailymotion', ('dailymotion.com', 'dai.ly')),
    ('soundcloud', ('soundcloud.com',)),
    ('twitch', ('twitch.tv',)),
    ('streamable', ('streamable.com',)),
    ('imgur', ('imgur.com',)),
    ('archive', ('archive.org',)),
    ('wikimedia', ('wikimedia.org', 'wikipedia.org')),
)
# Social/video page hosts that should be handed directly to yt-dlp instead of
# attempting a direct-file HEAD request first. Direct-file-friendly hosts such
# as archive.org and wikimedia.org deliberately try HEAD first and fall back to
# extraction when the response is a web page.
MEDIA_PAGE_HOSTS = {
    'facebook.com', 'instagram.com', 'tiktok.com', 'threads.com',
    'threads.net', 'x.com', 'twitter.com', 'reddit.com', 'pinterest.com',
    'mastodon.social', 'youtube.com', 'youtu.be', 'vimeo.com', 'dailymotion.com',
    'soundcloud.com', 'twitch.tv', 'streamable.com',
}
THREADS_POST_PATH_RE = re.compile(
    r'^/@[A-Za-z0-9._]{1,64}/post/([A-Za-z0-9_-]{1,64})(?:/media)?/?$')
YOUTUBE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')
# Only these public image CDNs may be fetched through the same-origin
# thumbnail proxy. The browser never receives a direct remote image URL and
# CSP does not need to be relaxed.
THUMBNAIL_DOMAINS = ('ytimg.com', 'img.youtube.com')


class ExtractionError(Exception):
    def __init__(self, code, message, status=422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _matches(host, domain):
    return host == domain or host.endswith('.' + domain)


def platform_for(raw):
    try:
        u = urlsplit(raw)
    except (ValueError, TypeError):
        return 'generic'
    if u.scheme != 'https':
        return 'generic'
    host = (u.hostname or '').lower().rstrip('.')
    if not host:
        return 'generic'
    for platform, domains in PLATFORM_DOMAINS:
        if any(_matches(host, domain) for domain in domains):
            return platform
    return 'generic'


def platform_label(platform):
    return PLATFORM_LABELS.get(platform, 'Web media')


def is_shared_or_media_page(raw):
    """True for social/video page hosts that should skip direct-file HEAD."""
    try:
        u = urlsplit(raw)
    except (ValueError, TypeError):
        return False
    host = (u.hostname or '').lower().rstrip('.')
    return any(_matches(host, domain) for domain in MEDIA_PAGE_HOSTS)


def youtube_video_url(raw):
    """Return the canonical single-video watch URL for a YouTube link.

    Accepts watch, Shorts, youtu.be and embed links, ignores tracking and
    playlist query parameters, and rejects playlists, channels, search and
    live URLs before any extraction or network request.
    """
    try:
        u = urlsplit(raw)
    except (ValueError, TypeError):
        raise ExtractionError('invalid_url', 'Use a single public YouTube video link.')
    if (u.scheme != 'https' or u.username or u.password or u.port not in (None, 443) or
            any(ord(c) < 33 or ord(c) == 127 for c in raw)):
        raise ExtractionError('invalid_url', 'Use a single public HTTPS YouTube video link.')
    host = (u.hostname or '').lower().rstrip('.')
    if not (_matches(host, 'youtube.com') or _matches(host, 'youtu.be')):
        raise ExtractionError('invalid_url', 'Use a single public YouTube video link.')
    path = u.path or '/'
    segments = [part for part in path.split('/') if part]
    if _matches(host, 'youtu.be'):
        if len(segments) == 1 and YOUTUBE_ID_RE.fullmatch(segments[0]):
            return 'https://www.youtube.com/watch?v=' + segments[0]
        raise ExtractionError('unsupported_source',
                              'Use a single public YouTube video, Shorts, youtu.be or embed link.')
    if not segments:
        raise ExtractionError('unsupported_source',
                              'Use a single public YouTube video, Shorts, youtu.be or embed link.')
    first = segments[0]
    if first == 'playlist':
        raise ExtractionError('playlist_unsupported', 'Playlists are not supported; use a single media link.')
    if first == 'live':
        raise ExtractionError('live_unsupported', 'Live and upcoming streams are not supported.')
    video_id = None
    if first == 'watch' and len(segments) == 1:
        values = parse_qs(u.query, keep_blank_values=True).get('v') or []
        if len(values) == 1 and YOUTUBE_ID_RE.fullmatch(values[0]):
            video_id = values[0]
    elif first in ('shorts', 'embed') and len(segments) == 2:
        if YOUTUBE_ID_RE.fullmatch(segments[1]):
            video_id = segments[1]
    elif first in ('channel', 'c', 'user', 'results') or first.startswith('@'):
        raise ExtractionError('unsupported_source',
                              'Channels, profiles and search pages are not supported; use a single video link.')
    if not video_id:
        raise ExtractionError('unsupported_source',
                              'Use a single public YouTube video, Shorts, youtu.be or embed link.')
    return 'https://www.youtube.com/watch?v=' + video_id


def safe_thumbnail_url(url):
    """Allow only public HTTPS thumbnail URLs on the configured image CDNs."""
    if not safe_https_media_url(url):
        return False
    try:
        host = (urlsplit(url).hostname or '').lower().rstrip('.')
    except ValueError:
        return False
    return any(_matches(host, domain) for domain in THUMBNAIL_DOMAINS)


def is_mastodon_status(raw):
    try:
        u = urlsplit(raw)
    except (ValueError, TypeError):
        return False
    if u.scheme != 'https' or u.netloc != 'mastodon.social' or u.query or u.fragment:
        return False
    return bool(re.fullmatch(r'/@[A-Za-z0-9_]+/[0-9]+/?', u.path))


def threads_post_code(raw):
    """Return the shortcode for a public Threads post URL, else None."""
    try:
        u = urlsplit(raw)
    except (ValueError, TypeError):
        return None
    if u.scheme != 'https' or u.username or u.password or u.port not in (None, 443) or u.fragment:
        return None
    host = (u.hostname or '').lower().rstrip('.')
    if not (_matches(host, 'threads.com') or _matches(host, 'threads.net')):
        return None
    if any(ord(c) < 33 or ord(c) == 127 for c in raw):
        return None
    match = THREADS_POST_PATH_RE.fullmatch(u.path)
    return match.group(1) if match else None


def safe_https_media_url(url):
    """Validate a public HTTPS media URL without fetching it."""
    if not isinstance(url, str) or not url.startswith('https://'):
        return False
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or '').lower().rstrip('.')
        if (parsed.scheme != 'https' or not host or
                parsed.username or parsed.password or parsed.port not in (None, 443) or
                host == 'localhost' or host.endswith('.localhost') or '\\' in url or
                any(ord(c) < 33 or ord(c) == 127 for c in url)):
            return False
        try:
            address = ipaddress.ip_address(host)
            if not address.is_global or address.is_multicast:
                return False
        except ValueError:
            pass
    except ValueError:
        return False
    return True


def is_safe_format_id(value):
    return isinstance(value, str) and bool(SELECTOR_RE.fullmatch(value)) and len(value) <= MAX_SELECTOR_LENGTH


def mime_for_ext(ext):
    return EXTENSION_MIMES.get((ext or '').lower())


def safe_name(platform, ext):
    base = re.sub(r'[^a-z0-9]', '', (platform or 'media').lower()) or 'media'
    ext = re.sub(r'[^a-z0-9]', '', (ext or '').lower()) or 'bin'
    return ('sharesave-' + base[:32] + '.' + ext)[:160]


def _int(value, default=None):
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
        return int(value)
    try:
        parsed = int(value)
        return parsed if parsed >= 0 else default
    except (TypeError, ValueError):
        return default


def _number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
        return float(value)
    return None


def _finite_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return None


def _truncate(value, length):
    text = re.sub(r'\s+', ' ', str(value or '')).strip()
    return text[:length]


def error_for_stderr(stderr):
    text = (stderr or '').lower()
    if any(word in text for word in ('widevine', 'playready', 'fairplay', 'drm-protected', 'has_drm', 'this video is drm', 'drm protected', 'drm-protected')):
        return ExtractionError('drm_protected', 'This media is DRM-protected and is not supported.')
    if any(word in text for word in ('not a bot', 'captcha', 'bot check')):
        return ExtractionError('platform_blocked', 'The platform is blocking requests from this server.')
    if any(word in text for word in (
        'login required', 'sign in', 'log in', 'cookies', 'authentication',
        'private video', 'private post', 'members-only', 'members only',
        'age-restricted', 'age restricted', 'requires authentication',
        'not authorized', 'account is required', 'please log in', 'private account',
    )):
        return ExtractionError('auth_required', 'This source requires authentication, a private session, or cookies and is not supported.')
    if any(word in text for word in ('not available in your country', 'geo-restricted', 'geo restricted', 'blocked it in your country', 'not available in your region')):
        return ExtractionError('region_restricted', 'This source is restricted in the server region and is not supported.')
    if any(word in text for word in ('your ip address is blocked', 'blocked from accessing this post', 'blocked from your location')):
        return ExtractionError('platform_blocked', 'The platform is blocking requests from this server.')
    if 'unsupported url' in text:
        return ExtractionError('unsupported_source', 'No permitted extractor supports this URL.')
    if any(word in text for word in ('too many requests', 'http error 429', 'rate-limit', 'rate limit')):
        return ExtractionError('rate_limited', 'The source is rate-limiting extraction. Try again later.', 503)
    if any(word in text for word in ('ffmpeg not found', 'ffmpeg is not installed', 'ffmpeg is required', 'ffprobe and ffmpeg not found', 'ffmpeg not installed')):
        return ExtractionError('ffmpeg_required', 'This format requires FFmpeg on the server.')
    if any(word in text for word in ('requested format is not available', 'requested format not available')):
        return ExtractionError('format_unavailable', 'That format is no longer available. Inspect the link again.')
    if any(word in text for word in ('no video formats found', 'no formats found', 'no media found', 'there are no formats', 'no downloadable', 'no video could be found', 'no video found', 'no videos found')):
        return ExtractionError('no_downloadable_formats', 'No downloadable public media formats were found on this page.')
    if any(word in text for word in ('video unavailable', 'http error 404', 'not found', 'has been removed', 'deleted', 'no longer available')):
        return ExtractionError('unavailable', 'The media is unavailable or has been removed.')
    return ExtractionError('extraction_failed', 'Could not extract downloadable media from this page.')


def _video_format(raw):
    ext = str(raw.get('ext') or '').lower()
    if ext not in EXTENSION_MIMES:
        return None
    fmt_id = raw.get('format_id')
    if not isinstance(fmt_id, str) or not FORMAT_ID_RE.fullmatch(fmt_id):
        return None
    if raw.get('has_drm'):
        return None
    protocol = raw.get('protocol')
    if protocol is not None and str(protocol).lower() not in ALLOWED_PROTOCOLS:
        return None
    url = raw.get('url')
    if not safe_https_media_url(url):
        return None
    vcodec = raw.get('vcodec')
    acodec = raw.get('acodec')
    if vcodec == 'none':
        has_video = False
        has_audio = acodec != 'none' or ext in AUDIO_EXTS
    elif ext in AUDIO_EXTS and vcodec is None:
        has_video = False
        has_audio = True
    elif acodec == 'none':
        has_video = True
        has_audio = False
    else:
        has_video = raw.get('video_ext') != 'none' or ext in VIDEO_EXTS or vcodec is not None
        has_audio = (not has_video or vcodec is None or acodec is not None or
                     raw.get('audio_ext') not in (None, 'none') or raw.get('video_ext') in VIDEO_EXTS)
    if not has_video and not has_audio:
        return None
    if not has_video and ext in VIDEO_EXTS and vcodec != 'none':
        return None
    if has_video and ext in AUDIO_EXTS:
        return None
    size = _int(raw.get('filesize'))
    if size is None:
        size = _int(raw.get('filesize_approx'))
    if size is not None and (size <= 0 or size > LIMIT_BYTES):
        return None
    width, height = _int(raw.get('width')), _int(raw.get('height'))
    if width == 0 or height == 0:
        width = height = None
    return {
        'id': fmt_id,
        'ext': ext,
        'protocol': str(protocol or '').lower(),
        'has_video': bool(has_video),
        'has_audio': bool(has_audio),
        'width': width or None,
        'height': height or None,
        'fps': _number(raw.get('fps')),
        'filesize': size,
        'tbr': _number(raw.get('tbr')) or _number(raw.get('abr')) or 0.0,
        'quality': _finite_number(raw.get('quality')),
        'note': _truncate(raw.get('format_note'), 40),
    }


def _label(fmt, kind, merged_ext=None, filesize=None):
    ext = (merged_ext or fmt['ext']).upper()
    if kind == 'audio':
        quality = 'Audio'
        if fmt.get('tbr'):
            quality += ' ' + str(int(round(fmt['tbr']))) + ' kbps'
    elif kind == 'merged':
        if fmt.get('height'):
            quality = (f"{fmt['width']}×{fmt['height']}" if fmt.get('width') else f"{fmt['height']}p")
            quality += ' merged video + audio'
        else:
            quality = 'Merged video + audio'
    else:
        if fmt.get('height'):
            quality = f"{fmt['width']}×{fmt['height']}" if fmt.get('width') else f"{fmt['height']}p"
        elif fmt.get('note'):
            quality = f"Video ({fmt['note']})"
        else:
            quality = f"Video ({fmt['id']})"
    size = filesize if filesize is not None else fmt.get('filesize')
    size_text = (str(round(size / (1024 * 1024), 1)) + ' MB') if size else 'size unknown'
    label = f'{quality} · {ext} · {size_text}'
    if len(label) > 110:
        label = label[:107] + '...'
    return label


def _choice(fmt, kind, merged_ext=None, selector=None, filesize=None):
    ext = merged_ext or fmt['ext']
    return {
        'id': selector or fmt['id'],
        'label': _label(fmt, kind, merged_ext=merged_ext, filesize=filesize),
        'ext': ext,
        'mime': mime_for_ext(ext) or 'application/octet-stream',
        'width': fmt.get('width') if kind != 'audio' else None,
        'height': fmt.get('height') if kind != 'audio' else None,
        'filesize': filesize if filesize is not None else fmt.get('filesize'),
        'has_video': kind != 'audio',
        'has_audio': True if kind in ('audio', 'merged') else fmt.get('has_audio', False),
        'requires_merge': kind == 'merged',
        'kind': kind,
        'quality': fmt.get('quality'),
    }


def _thumbnail_url(data, platform):
    candidates = []
    raw_list = data.get('thumbnails')
    if isinstance(raw_list, list):
        for item in raw_list[:64]:
            if not isinstance(item, dict):
                continue
            url = item.get('url')
            if safe_thumbnail_url(url):
                candidates.append((url, _int(item.get('width')) or 0, _int(item.get('height')) or 0))
    direct = data.get('thumbnail')
    if safe_thumbnail_url(direct):
        candidates.append((direct, 0, 0))
    if not candidates:
        return None
    def rank(item):
        url, width, height = item
        if 0 < width <= 1280:
            bucket = (0, -width, url)
        elif width > 1280:
            bucket = (1, width, url)
        else:
            bucket = (2, 0, url)
        return (bucket, platform or '')
    return min(candidates, key=rank)[0]


def _public_choice(choice, platform):
    return {
        'id': choice['id'], 'name': safe_name(platform, choice['ext']),
        'label': choice['label'], 'ext': choice['ext'], 'mime': choice['mime'],
        'width': choice['width'], 'height': choice['height'],
        'filesize': choice['filesize'], 'has_video': choice['has_video'],
        'has_audio': choice['has_audio'], 'requires_merge': choice['requires_merge'],
        'kind': choice['kind'],
    }


def normalize_metadata(data, ffmpeg_available=False, platform='generic', source='yt-dlp'):
    if not isinstance(data, dict):
        raise ExtractionError('extraction_failed', 'The extractor returned an unexpected response.', 502)
    if data.get('_has_drm') or data.get('has_drm'):
        raise ExtractionError('drm_protected', 'This media is DRM-protected and is not supported.')
    if data.get('_type') in ('playlist', 'multi_video') or (data.get('entries') and not data.get('formats')):
        raise ExtractionError('playlist_unsupported', 'Playlists are not supported; use a single media link.')
    if data.get('is_live') or data.get('live_status') in ('is_live', 'is_upcoming'):
        raise ExtractionError('live_unsupported', 'Live and upcoming streams are not supported.')
    title = _truncate(data.get('title') or data.get('fulltitle') or 'Untitled media', 200)
    uploader = _truncate(data.get('uploader') or data.get('channel') or '', 100)
    duration = _int(data.get('duration'))
    raw_formats = data.get('formats') if isinstance(data.get('formats'), list) else []
    if not raw_formats and data.get('url') and data.get('ext'):
        raw_formats = [data]
    parsed = []
    seen = set()
    for raw in raw_formats[:500]:
        if not isinstance(raw, dict):
            continue
        fmt = _video_format(raw)
        if not fmt or fmt['id'] in seen:
            continue
        # Native HLS video output needs FFmpeg to remux TS segments into a valid MP4.
        if not ffmpeg_available and fmt['has_video'] and fmt['protocol'].startswith('m3u8'):
            continue
        seen.add(fmt['id'])
        parsed.append(fmt)
    progressive = [f for f in parsed if f['has_video'] and f['has_audio']]
    video_only = [f for f in parsed if f['has_video'] and not f['has_audio'] and f['ext'] in VIDEO_EXTS]
    audio_only = [f for f in parsed if f['has_audio'] and not f['has_video']]
    rank = lambda f: (f['height'] or 0, f['width'] or 0, f['tbr'], f['quality'] if f['quality'] is not None else -999.0, f['filesize'] or 0)
    progressive.sort(key=rank, reverse=True)
    video_only.sort(key=rank, reverse=True)
    audio_only.sort(key=lambda f: (f['tbr'], f['quality'] if f['quality'] is not None else -999.0, f['filesize'] or 0), reverse=True)

    choices = []
    for fmt in progressive[:6]:
        choices.append(_choice(fmt, 'video'))
    if ffmpeg_available and video_only and audio_only:
        for vfmt in video_only[:8]:
            if vfmt['ext'] in ('mp4', 'm4v', 'mov'):
                pool = [a for a in audio_only if a['ext'] in MP4_AUDIO]
                merged_ext = 'mp4'
            elif vfmt['ext'] == 'webm':
                pool = [a for a in audio_only if a['ext'] in WEBM_AUDIO]
                merged_ext = 'webm'
            else:
                pool = []
                merged_ext = None
            if not pool:
                continue
            audio = pool[0]
            selector = vfmt['id'] + '+' + audio['id']
            if not is_safe_format_id(selector):
                continue
            size = None
            if vfmt.get('filesize') and audio.get('filesize'):
                size = vfmt['filesize'] + audio['filesize']
                if size > LIMIT_BYTES:
                    continue
            choices.append(_choice(vfmt, 'merged', merged_ext=merged_ext,
                                   selector=selector, filesize=size))
    for fmt in audio_only[:4]:
        choices.append(_choice(fmt, 'audio'))
    if not choices:
        raise ExtractionError('no_downloadable_formats',
                              'No downloadable public non-DRM media formats were found within the 32 MiB limit.')
    unique = []
    ids = set()
    for choice in choices:
        if choice['id'] in ids:
            continue
        ids.add(choice['id'])
        unique.append(choice)
        if len(unique) >= MAX_CHOICES:
            break
    kind_rank = {'video': 3, 'merged': 2, 'audio': 1}
    def score(choice):
        return (kind_rank.get(choice['kind'], 0), choice['height'] or 0,
                choice['width'] or 0, choice['quality'] if choice['quality'] is not None else -999.0,
                choice['filesize'] or 0, choice['id'])
    selected = max(unique, key=score)['id']
    return {
        'kind': 'media',
        'platform': platform,
        'platform_label': platform_label(platform),
        'source': source,
        'title': title,
        'uploader': uploader,
        'duration': duration,
        'thumbnail': _thumbnail_url(data, platform),
        'formats': [_public_choice(choice, platform) for choice in unique],
        'selected': selected,
        'ffmpeg': bool(ffmpeg_available),
        'limit_bytes': LIMIT_BYTES,
    }


def classify_extractor_error(stderr):
    return error_for_stderr(stderr)


def select_preferred_format(formats, prefer=None, selected=None, resolution=None, format=None):
    """Select one of the already-listed server formats for shortcut clients.

    `resolution` accepts best, 1080, 720, 480, 360, compact or audio; `format`
    accepts auto, mp4, webm, m4a, mp3, ogg or related listed extensions.
    `prefer` (best/compact/audio) remains supported for older clients. The
    function never invents a format: when a preference has no matching listed
    choice it falls back transparently to the closest listed option.
    """
    if not isinstance(formats, list):
        return None
    choices = [choice for choice in formats if isinstance(choice, dict) and choice.get('id')]
    if not choices:
        return None
    allowed_resolutions = ('best', '1080', '720', '480', '360', 'compact', 'audio')
    preferred_resolution = str(resolution).lower() if resolution is not None else None
    if preferred_resolution not in allowed_resolutions:
        preferred_resolution = prefer if prefer in ('best', 'compact', 'audio') else 'best'
    wanted_format = str(format or 'auto').lower()
    if wanted_format not in ('auto', 'mp4', 'webm', 'm4a', 'mp3', 'ogg', 'oga', 'mov', 'wav', 'flac'):
        wanted_format = 'auto'
    def matches_format(choice):
        ext = str(choice.get('ext') or '').lower()
        if wanted_format == 'auto':
            return True
        if wanted_format == 'mp4':
            return ext in ('mp4', 'm4v', 'mov')
        return ext == wanted_format
    def score(choice):
        kind_rank = {'video': 3, 'merged': 2, 'audio': 1}
        height = choice.get('height')
        width = choice.get('width')
        filesize = choice.get('filesize')
        return (
            kind_rank.get(choice.get('kind'), 0),
            height if isinstance(height, (int, float)) and not isinstance(height, bool) else 0,
            width if isinstance(width, (int, float)) and not isinstance(width, bool) else 0,
            choice.get('quality') if isinstance(choice.get('quality'), (int, float)) and not isinstance(choice.get('quality'), bool) else -999.0,
            filesize if isinstance(filesize, (int, float)) and not isinstance(filesize, bool) else 0,
            str(choice.get('id')),
        )
    def positive_number(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0

    if preferred_resolution == 'audio':
        pool = [choice for choice in choices
                if choice.get('kind') == 'audio'
                or (choice.get('kind') not in ('video', 'merged')
                    and choice.get('has_video') is False and choice.get('has_audio') is True)]
        if not pool:
            pool = choices[:]
        if wanted_format not in ('auto', 'audio'):
            matching = [choice for choice in pool if matches_format(choice)]
            if matching:
                pool = matching
        return pool[0]

    pool = choices[:]
    if preferred_resolution in ('1080', '720', '480', '360'):
        video_pool = [choice for choice in pool
                      if choice.get('kind') in ('video', 'merged')
                      or positive_number(choice.get('height'))]
        if video_pool:
            pool = video_pool
        cap = int(preferred_resolution)
        capped = [choice for choice in pool
                  if isinstance(choice.get('height'), (int, float))
                  and not isinstance(choice.get('height'), bool)
                  and 0 < choice.get('height') <= cap]
        if capped:
            pool = capped
        else:
            # No listed choice is at or below the cap: use the smallest listed
            # height rather than jumping to the largest file.
            pool = sorted(pool, key=lambda choice: (
                choice.get('height') if isinstance(choice.get('height'), (int, float)) and not isinstance(choice.get('height'), bool) else 0,
                choice.get('width') if isinstance(choice.get('width'), (int, float)) and not isinstance(choice.get('width'), bool) else 0,
                choice.get('filesize') if positive_number(choice.get('filesize')) else float('inf'),
                str(choice.get('id')),
            ))[:1]

    if wanted_format != 'auto':
        matching = [choice for choice in pool if matches_format(choice)]
        if matching:
            pool = matching

    if preferred_resolution == 'compact':
        known = [choice for choice in pool if positive_number(choice.get('filesize'))]
        if known:
            return min(known, key=lambda choice: (
                choice['filesize'],
                1 if choice.get('requires_merge') else 0,
                choice.get('height') or 0,
                str(choice.get('id')),
            ))
        return min(pool, key=lambda choice: (
            choice.get('height') or 0,
            choice.get('width') or 0,
            choice.get('filesize') if isinstance(choice.get('filesize'), (int, float))
            and not isinstance(choice.get('filesize'), bool) else float('inf'),
            str(choice.get('id')),
        ))

    if selected:
        match = next((choice for choice in pool if choice.get('id') == selected), None)
        if match:
            return match
    return max(pool, key=score)
