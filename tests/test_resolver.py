import unittest

import resolver


def media_format(fmt_id, **overrides):
    value = {
        'format_id': fmt_id,
        'ext': 'mp4',
        'url': 'https://cdn.example.com/' + fmt_id,
        'protocol': 'https',
        'vcodec': 'avc1.640028',
        'acodec': 'mp4a.40.2',
        'width': 1280,
        'height': 720,
        'filesize': 1024 * 1024,
        'tbr': 2500,
        'quality': 5,
    }
    value.update(overrides)
    return value


class PlatformTests(unittest.TestCase):
    def test_platform_classification(self):
        cases = [
            ('https://www.facebook.com/share/v/abc/', 'facebook'),
            ('https://fb.watch/abc/', 'facebook'),
            ('https://m.facebook.com/radiokicksfm/videos/1/', 'facebook'),
            ('https://www.instagram.com/reel/abc/', 'instagram'),
            ('https://instagr.am/p/abc/', 'instagram'),
            ('https://www.tiktok.com/@user/video/123', 'tiktok'),
            ('https://www.threads.com/@instagram/post/DQNCKbZjq-v', 'threads'),
            ('https://www.threads.net/@instagram/post/DQNCKbZjq-v', 'threads'),
            ('https://x.com/user/status/123', 'x'),
            ('https://twitter.com/user/status/123', 'x'),
            ('https://t.co/abc', 'x'),
            ('https://www.reddit.com/r/a/comments/x/y/', 'reddit'),
            ('https://redd.it/abc', 'reddit'),
            ('https://www.pinterest.com/pin/123/', 'pinterest'),
            ('https://pin.it/abc', 'pinterest'),
            ('https://mastodon.social/@user/123', 'mastodon'),
            ('https://youtu.be/abc', 'youtube'),
            ('https://example.com/a.mp4', 'generic'),
            ('https://notfacebook.com/a', 'generic'),
            ('http://www.facebook.com/a', 'generic'),
            ('/relative/path', 'generic'),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(resolver.platform_for(url), expected)
        self.assertEqual(resolver.platform_label('facebook'), 'Facebook')
        self.assertEqual(resolver.platform_label('threads'), 'Threads')
        self.assertEqual(resolver.platform_label('unknown'), 'Web media')

    def test_shared_media_page_hosts(self):
        self.assertTrue(resolver.is_shared_or_media_page('https://www.facebook.com/share/v/x/'))
        self.assertTrue(resolver.is_shared_or_media_page('https://www.reddit.com/r/a/comments/x/'))
        self.assertFalse(resolver.is_shared_or_media_page('https://example.com/a.mp4'))
        self.assertFalse(resolver.is_shared_or_media_page('https://notfacebook.com/a'))
        self.assertFalse(resolver.is_shared_or_media_page('not a url'))
        # Media-page domains and their subdomains go straight to extraction.
        self.assertTrue(resolver.is_shared_or_media_page('https://vm.tiktok.com/abc/'))
        self.assertTrue(resolver.is_shared_or_media_page('https://www.threads.com/@user/post/abc'))
        self.assertTrue(resolver.is_shared_or_media_page('https://www.threads.net/@user/post/abc'))
        # Short-link/direct hosts try the direct-file HEAD path first and fall back to extraction.
        for url in ('https://i.imgur.com/abc.jpg', 'https://t.co/abc', 'https://pin.it/abc',
                    'https://fb.watch/abc/'):
            self.assertFalse(resolver.is_shared_or_media_page(url))
            self.assertNotEqual(resolver.platform_for(url), 'generic')

    def test_mastodon_status_links(self):
        for url in ('https://mastodon.social/@alice/123', 'https://mastodon.social/@alice/123/'):
            self.assertTrue(resolver.is_mastodon_status(url))
        for url in (
            'http://mastodon.social/@alice/123',
            'https://mastodon.social/@alice/123?x=1',
            'https://mastodon.social/@alice/123#frag',
            'https://mastodon.social/@alice',
            'https://mastodon.social/@alice/123/extra',
            'https://other.social/@alice/123',
        ):
            self.assertFalse(resolver.is_mastodon_status(url))

    def test_threads_post_links(self):
        cases = [
            ('https://www.threads.com/@instagram/post/DQNCKbZjq-v', 'DQNCKbZjq-v'),
            ('https://www.threads.net/@user.name/post/abc_123/', 'abc_123'),
            ('https://threads.com/@a/post/x/media', 'x'),
            ('https://www.threads.com/@a/post/x?xmt=abc#frag', None),
            ('https://www.threads.com/@a/post/x/?xmt=abc', 'x'),
            ('http://www.threads.com/@a/post/x', None),
            ('https://user:pass@www.threads.com/@a/post/x', None),
            ('https://www.threads.com:8443/@a/post/x', None),
            ('https://www.threads.com/@a', None),
            ('https://www.threads.com/p/x', None),
            ('https://notthreads.com/@a/post/x', None),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(resolver.threads_post_code(url), expected)

    def test_safe_https_media_url(self):
        for url in ('https://instagram.fabb1-2.fna.fbcdn.net/v.mp4?sig=abc',
                    'https://cdn.example.com/a.mp4'):
            self.assertTrue(resolver.safe_https_media_url(url))
        for url in ('http://cdn.example.com/a.mp4', 'https://user:pass@cdn.example.com/a.mp4',
                    'https://cdn.example.com:8443/a.mp4', 'https://127.0.0.1/a.mp4',
                    'https://localhost/a.mp4', 'https://cdn.example.com\\a', 'not a url', None):
            self.assertFalse(resolver.safe_https_media_url(url))

    def test_safe_format_ids_and_names(self):
        for value in ('hd', 'http-2176', '137+140', 'a' * 64, 'a' * 64 + '+' + 'b' * 64):
            self.assertTrue(resolver.is_safe_format_id(value))
        for value in ('best video', 'a+b+c', '+a', 'a+', '-a', '', 'a' * 65, None, 123, 'a/b', 'a;b'):
            self.assertFalse(resolver.is_safe_format_id(value))
        self.assertEqual(resolver.safe_name('facebook', 'mp4'), 'sharesave-facebook.mp4')
        self.assertEqual(resolver.safe_name('Web Media!', 'M4A'), 'sharesave-webmedia.m4a')
        self.assertEqual(resolver.safe_name('', ''), 'sharesave-media.bin')
        self.assertEqual(resolver.safe_name('x' * 100, 'mp4'), 'sharesave-' + 'x' * 32 + '.mp4')
        self.assertLessEqual(len(resolver.safe_name('x' * 100, 'y' * 200)), 160)

    def test_mime_mapping(self):
        self.assertEqual(resolver.mime_for_ext('mp4'), 'video/mp4')
        self.assertEqual(resolver.mime_for_ext('M4A'), 'audio/mp4')
        self.assertEqual(resolver.mime_for_ext('webm'), 'video/webm')
        self.assertIsNone(resolver.mime_for_ext('exe'))


class YouTubeUrlTests(unittest.TestCase):
    VIDEO_ID = 'mFNnA20hBc4'

    def test_youtube_urls_normalize_to_single_watch_link(self):
        canonical = 'https://www.youtube.com/watch?v=' + self.VIDEO_ID
        cases = (
            'https://www.youtube.com/watch?v=' + self.VIDEO_ID,
            'https://youtube.com/watch?v=' + self.VIDEO_ID + '&si=tracking&list=PL123',
            'https://m.youtube.com/watch?v=' + self.VIDEO_ID + '&t=42s',
            'https://www.youtube.com/shorts/' + self.VIDEO_ID + '?si=tracking',
            'https://youtube.com/shorts/' + self.VIDEO_ID + '/?feature=share',
            'https://youtu.be/' + self.VIDEO_ID + '?si=tracking',
            'https://www.youtube.com/embed/' + self.VIDEO_ID + '?start=1',
            'https://www.youtube.com/embed/' + self.VIDEO_ID + '/',
        )
        for url in cases:
            with self.subTest(url=url):
                self.assertEqual(resolver.youtube_video_url(url), canonical)
        self.assertTrue(resolver.is_shared_or_media_page('https://youtu.be/' + self.VIDEO_ID))

    def test_youtube_unsupported_and_invalid_urls_are_rejected(self):
        cases = (
            ('https://www.youtube.com/playlist?list=PL123', 'playlist_unsupported'),
            ('https://www.youtube.com/live/' + self.VIDEO_ID, 'live_unsupported'),
            ('https://www.youtube.com/watch?v=' + self.VIDEO_ID + '&v=' + self.VIDEO_ID, 'unsupported_source'),
            ('https://www.youtube.com/watch?v=short', 'unsupported_source'),
            ('https://www.youtube.com/watch', 'unsupported_source'),
            ('https://www.youtube.com/channel/UC123', 'unsupported_source'),
            ('https://www.youtube.com/@creator', 'unsupported_source'),
            ('https://www.youtube.com/c/creator', 'unsupported_source'),
            ('https://www.youtube.com/user/creator', 'unsupported_source'),
            ('https://www.youtube.com/results?search_query=test', 'unsupported_source'),
            ('https://www.youtube.com/shorts/' + self.VIDEO_ID + '/extra', 'unsupported_source'),
            ('https://youtu.be/' + self.VIDEO_ID + '/extra', 'unsupported_source'),
            ('https://www.youtube.com/feed/subscriptions', 'unsupported_source'),
            ('http://www.youtube.com/watch?v=' + self.VIDEO_ID, 'invalid_url'),
            ('https://user:pass@www.youtube.com/watch?v=' + self.VIDEO_ID, 'invalid_url'),
            ('https://www.youtube.com:8443/watch?v=' + self.VIDEO_ID, 'invalid_url'),
            ('https://www.youtube.com/watch?v=' + self.VIDEO_ID + ' extra', 'invalid_url'),
            ('https://youtube.com.evil.example/watch?v=' + self.VIDEO_ID, 'invalid_url'),
            ('https://notyoutube.com/watch?v=' + self.VIDEO_ID, 'invalid_url'),
            ('not a url', 'invalid_url'),
            (None, 'invalid_url'),
        )
        for url, code in cases:
            with self.subTest(url=url):
                with self.assertRaises(resolver.ExtractionError) as ctx:
                    resolver.youtube_video_url(url)
                self.assertEqual(ctx.exception.code, code)

    def test_safe_thumbnail_url_allowlist(self):
        for url in (
            'https://i.ytimg.com/vi/' + self.VIDEO_ID + '/hqdefault.jpg',
            'https://i9.ytimg.com/vi/' + self.VIDEO_ID + '/hq720.jpg?sqp=abc&rs=def',
            'https://img.youtube.com/vi/' + self.VIDEO_ID + '/0.jpg',
        ):
            with self.subTest(url=url):
                self.assertTrue(resolver.safe_thumbnail_url(url))
        for url in (
            'http://i.ytimg.com/vi/x/hqdefault.jpg',
            'https://evil.example/hqdefault.jpg',
            'https://i.ytimg.com.evil.example/hqdefault.jpg',
            'https://notytimg.com/hqdefault.jpg',
            'https://user:pass@i.ytimg.com/vi/x/hqdefault.jpg',
            'https://i.ytimg.com:8443/vi/x/hqdefault.jpg',
            'https://127.0.0.1/hqdefault.jpg',
            'https://localhost/hqdefault.jpg',
            'https://i.ytimg.com\\x.jpg',
            'https://i.ytimg.com/vi/x/hqdefault.jpg\n',
            'not a url',
            None,
        ):
            with self.subTest(url=url):
                self.assertFalse(resolver.safe_thumbnail_url(url))


class ErrorMappingTests(unittest.TestCase):
    def test_specific_errors(self):
        cases = [
            ('ERROR: DRM protected stream', 'drm_protected', 422),
            ('ERROR: Sign in to confirm your age', 'auth_required', 422),
            ("ERROR: Sign in to confirm you’re not a bot. Use --cookies-from-browser or --cookies for the authentication.", 'platform_blocked', 422),
            ('ERROR: This video is not available in your country', 'region_restricted', 422),
            ('ERROR: Your IP address is blocked by the platform', 'platform_blocked', 422),
            ('ERROR: Unsupported URL: https://example.com/', 'unsupported_source', 422),
            ('ERROR: HTTP Error 429: Too Many Requests', 'rate_limited', 503),
            ('ERROR: ffmpeg not found. Please install', 'ffmpeg_required', 422),
            ('ERROR: Requested format is not available', 'format_unavailable', 422),
            ('ERROR: No video formats found', 'no_downloadable_formats', 422),
            ('ERROR: HTTP Error 404: Not Found', 'unavailable', 422),
        ]
        for stderr, code, status in cases:
            with self.subTest(stderr=stderr):
                error = resolver.error_for_stderr(stderr)
                self.assertEqual(error.code, code)
                self.assertEqual(error.status, status)

    def test_unknown_error_is_honest(self):
        error = resolver.error_for_stderr('ERROR: unexpected parser failure')
        self.assertEqual(error.code, 'extraction_failed')
        self.assertEqual(error.status, 422)


class NormalizationTests(unittest.TestCase):
    def facebook_formats(self):
        return [
            {'format_id': 'hd', 'ext': 'mp4', 'url': 'https://video.xx.fbcdn.net/hd',
             'protocol': 'https', 'vcodec': None, 'acodec': None, 'audio_ext': 'none',
             'video_ext': 'mp4', 'quality': -2},
            {'format_id': 'sd', 'ext': 'mp4', 'url': 'https://video.xx.fbcdn.net/sd',
             'protocol': 'https', 'vcodec': None, 'acodec': None, 'audio_ext': 'none',
             'video_ext': 'mp4', 'quality': -3},
            {'format_id': '1519718070026953a', 'ext': 'm4a', 'url': 'https://video.xx.fbcdn.net/a',
             'protocol': 'https', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'abr': 55},
            {'format_id': 'av1-1080', 'ext': 'mp4', 'url': 'https://video.xx.fbcdn.net/v',
             'protocol': 'https', 'vcodec': 'av01.0.08M.08', 'acodec': 'none',
             'width': 1920, 'height': 1080, 'filesize': 5 * 1024 * 1024},
        ]

    def test_facebook_unknown_codecs_are_progressive(self):
        data = {'title': 'A clip', 'uploader': 'Someone', 'duration': 114,
                'formats': self.facebook_formats()}
        result = resolver.normalize_metadata(data, ffmpeg_available=False, platform='facebook')
        by_id = {item['id']: item for item in result['formats']}
        self.assertEqual(result['selected'], 'hd')
        self.assertEqual(by_id['hd']['kind'], 'video')
        self.assertTrue(by_id['hd']['has_video'])
        self.assertTrue(by_id['hd']['has_audio'])
        self.assertEqual(by_id['hd']['label'], 'Video (hd) · MP4 · size unknown')
        self.assertEqual(by_id['sd']['kind'], 'video')
        self.assertEqual(by_id['1519718070026953a']['kind'], 'audio')
        self.assertEqual(by_id['1519718070026953a']['mime'], 'audio/mp4')
        self.assertEqual(by_id['1519718070026953a']['label'], 'Audio 55 kbps · M4A · size unknown')
        self.assertNotIn('av1-1080', by_id)
        self.assertEqual(result['platform_label'], 'Facebook')
        self.assertEqual(result['limit_bytes'], resolver.LIMIT_BYTES)

    def test_quality_and_dimensions_order_formats(self):
        data = {'formats': [
            media_format('low', quality=-3, height=480, width=854),
            media_format('high', quality=-2, height=480, width=854),
            media_format('big', quality=-9, height=1080, width=1920),
            media_format('unknown', quality=None, height=480, width=854),
        ]}
        result = resolver.normalize_metadata(data)
        self.assertEqual(result['selected'], 'big')
        ids = [item['id'] for item in result['formats']]
        self.assertEqual(ids[:3], ['big', 'high', 'low'])

    def test_merged_requires_ffmpeg(self):
        data = {'formats': [
            {'format_id': '137', 'ext': 'mp4', 'url': 'https://cdn.example.com/v',
             'protocol': 'https', 'vcodec': 'avc1', 'acodec': 'none',
             'width': 1920, 'height': 1080, 'filesize': 10 * 1024 * 1024},
            {'format_id': '140', 'ext': 'm4a', 'url': 'https://cdn.example.com/a',
             'protocol': 'https', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'abr': 128,
             'filesize': 128000},
        ]}
        without = resolver.normalize_metadata(data, ffmpeg_available=False)
        self.assertNotIn('137+140', [item['id'] for item in without['formats']])
        self.assertEqual(without['selected'], '140')
        with_ffmpeg = resolver.normalize_metadata(data, ffmpeg_available=True)
        by_id = {item['id']: item for item in with_ffmpeg['formats']}
        self.assertIn('137+140', by_id)
        merged = by_id['137+140']
        self.assertEqual(merged['kind'], 'merged')
        self.assertTrue(merged['requires_merge'])
        self.assertEqual(merged['ext'], 'mp4')
        self.assertEqual(merged['mime'], 'video/mp4')
        self.assertEqual(merged['filesize'], 10 * 1024 * 1024 + 128 * 1000)
        self.assertIn('1920×1080 merged video + audio', merged['label'])
        self.assertEqual(with_ffmpeg['selected'], '137+140')

    def test_progressive_preferred_over_merged(self):
        data = {'formats': [
            media_format('progressive', height=720, width=1280),
            {'format_id': '137', 'ext': 'mp4', 'url': 'https://cdn.example.com/v',
             'protocol': 'https', 'vcodec': 'avc1', 'acodec': 'none',
             'width': 1920, 'height': 1080, 'filesize': 10 * 1024 * 1024},
            {'format_id': '140', 'ext': 'm4a', 'url': 'https://cdn.example.com/a',
             'protocol': 'https', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'abr': 128},
        ]}
        result = resolver.normalize_metadata(data, ffmpeg_available=True)
        self.assertEqual(result['selected'], 'progressive')

    def test_webm_opus_merge_container(self):
        data = {'formats': [
            {'format_id': 'vp9', 'ext': 'webm', 'url': 'https://cdn.example.com/v',
             'protocol': 'https', 'vcodec': 'vp9', 'acodec': 'none', 'width': 640, 'height': 360},
            {'format_id': 'opus', 'ext': 'webm', 'url': 'https://cdn.example.com/a',
             'protocol': 'https', 'vcodec': 'none', 'acodec': 'opus', 'abr': 96},
        ]}
        result = resolver.normalize_metadata(data, ffmpeg_available=True)
        by_id = {item['id']: item for item in result['formats']}
        self.assertEqual(by_id['vp9+opus']['ext'], 'webm')
        self.assertEqual(by_id['vp9+opus']['mime'], 'video/webm')

    def test_hls_video_formats_require_ffmpeg(self):
        hls = media_format('V_HLSV4', protocol='m3u8_native', width=240, height=424)
        direct = media_format('V_720P', width=1080, height=1920, quality=2)
        without = resolver.normalize_metadata({'formats': [hls, direct]}, ffmpeg_available=False)
        self.assertEqual([item['id'] for item in without['formats']], ['V_720P'])
        with_ffmpeg = resolver.normalize_metadata({'formats': [hls, direct]}, ffmpeg_available=True)
        self.assertEqual([item['id'] for item in with_ffmpeg['formats']], ['V_720P', 'V_HLSV4'])

    def test_incompatible_merge_pool_omitted(self):
        data = {'formats': [
            {'format_id': 'vp9', 'ext': 'webm', 'url': 'https://cdn.example.com/v',
             'protocol': 'https', 'vcodec': 'vp9', 'acodec': 'none', 'width': 640, 'height': 360},
            {'format_id': 'm4a', 'ext': 'm4a', 'url': 'https://cdn.example.com/a',
             'protocol': 'https', 'vcodec': 'none', 'acodec': 'mp4a', 'abr': 96},
        ]}
        result = resolver.normalize_metadata(data, ffmpeg_available=True)
        self.assertEqual([item['id'] for item in result['formats']], ['m4a'])

    def test_filters_unsafe_or_oversized_formats(self):
        data = {'formats': [
            media_format('private-ip', url='https://127.0.0.1/x'),
            media_format('plain-http', url='http://cdn.example.com/x'),
            media_format('drm', has_drm=True),
            media_format('huge', filesize=resolver.LIMIT_BYTES + 1),
            media_format('huge-approx', filesize=None, filesize_approx=resolver.LIMIT_BYTES + 1),
            media_format('bad-proto', protocol='rtmp'),
            media_format('bad-ext', ext='exe'),
            media_format('bad-id', format_id='bad id'),
            media_format('zero-size', filesize=0),
            media_format('ok', filesize=None),
        ]}
        result = resolver.normalize_metadata(data)
        self.assertEqual([item['id'] for item in result['formats']], ['ok'])

    def test_rejects_playlist_live_and_drm(self):
        cases = [
            ({'formats': [], 'entries': [{}]}, 'playlist_unsupported'),
            ({'_type': 'playlist', 'formats': [media_format('a')]}, 'playlist_unsupported'),
            ({'_type': 'multi_video', 'formats': [media_format('a')]}, 'playlist_unsupported'),
            ({'is_live': True, 'formats': [media_format('a')]}, 'live_unsupported'),
            ({'live_status': 'is_upcoming', 'formats': [media_format('a')]}, 'live_unsupported'),
            ({'_has_drm': True, 'formats': [media_format('a')]}, 'drm_protected'),
            ({'has_drm': True, 'formats': [media_format('a')]}, 'drm_protected'),
        ]
        for data, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(resolver.ExtractionError) as ctx:
                    resolver.normalize_metadata(data)
                self.assertEqual(ctx.exception.code, code)

    def test_thumbnail_metadata_is_sanitized_and_prefers_bounded_size(self):
        formats = [media_format('hd')]
        result = resolver.normalize_metadata({
            'title': 'A YouTube clip',
            'uploader': 'Uploader',
            'duration': 61,
            'thumbnails': [
                {'url': 'http://i.ytimg.com/vi/abc/hqdefault.jpg', 'width': 480},
                {'url': 'https://evil.example/thumb.jpg', 'width': 1280},
                {'url': 'https://i.ytimg.com/vi/abc/hq720.jpg', 'width': 1280},
                {'url': 'https://i.ytimg.com/vi/abc/maxres.jpg', 'width': 1920},
                {'url': 'https://i.ytimg.com/vi/abc/default.jpg', 'width': 120},
            ],
            'formats': formats,
        }, platform='youtube')
        self.assertEqual(result['thumbnail'], 'https://i.ytimg.com/vi/abc/hq720.jpg')
        self.assertEqual(result['title'], 'A YouTube clip')
        self.assertEqual(result['uploader'], 'Uploader')
        self.assertEqual(result['duration'], 61)

        direct = resolver.normalize_metadata({
            'thumbnail': 'https://img.youtube.com/vi/abc/0.jpg',
            'formats': formats,
        }, platform='youtube')
        self.assertEqual(direct['thumbnail'], 'https://img.youtube.com/vi/abc/0.jpg')

        # Non-allowlisted CDNs are omitted instead of exposed to the browser.
        other = resolver.normalize_metadata({
            'thumbnail': 'https://video.xx.fbcdn.net/thumb.jpg',
            'formats': formats,
        }, platform='facebook')
        self.assertIsNone(other['thumbnail'])

    def test_single_format_fallback(self):
        data = media_format('direct', title='  Hello   world  ', uploader='x' * 250)
        data.pop('formats', None)
        result = resolver.normalize_metadata(data)
        self.assertEqual(result['title'], 'Hello world')
        self.assertEqual(len(result['uploader']), 100)
        self.assertEqual(result['formats'][0]['id'], 'direct')
        self.assertEqual(result['selected'], 'direct')

    def test_no_formats_and_invalid_shapes(self):
        with self.assertRaises(resolver.ExtractionError) as ctx:
            resolver.normalize_metadata({'formats': []})
        self.assertEqual(ctx.exception.code, 'no_downloadable_formats')
        with self.assertRaises(resolver.ExtractionError) as ctx:
            resolver.normalize_metadata([{'ext': 'mp4'}])
        self.assertEqual(ctx.exception.status, 502)

    def test_choice_limits_and_deduplication(self):
        formats = [media_format('f%03d' % index, height=100 + index) for index in range(40)]
        result = resolver.normalize_metadata({'formats': formats})
        self.assertLessEqual(len(result['formats']), resolver.MAX_CHOICES)
        self.assertEqual(len({item['id'] for item in result['formats']}), len(result['formats']))
        self.assertEqual(result['formats'][0]['id'], 'f039')


class PreferredFormatTests(unittest.TestCase):
    def choices(self):
        return [
            {'id': '1080p', 'kind': 'video', 'ext': 'mp4', 'height': 1080, 'width': 1920,
             'filesize': 9_000_000, 'has_video': True, 'has_audio': True, 'requires_merge': False},
            {'id': '720p', 'kind': 'video', 'ext': 'webm', 'height': 720, 'width': 1280,
             'filesize': 4_000_000, 'has_video': True, 'has_audio': True, 'requires_merge': False},
            {'id': '480p', 'kind': 'video', 'ext': 'mp4', 'height': 480, 'width': 854,
             'filesize': 2_000_000, 'has_video': True, 'has_audio': True, 'requires_merge': False},
            {'id': 'audio', 'kind': 'audio', 'ext': 'm4a', 'height': None, 'width': None,
             'filesize': 1_000_000, 'has_video': False, 'has_audio': True, 'requires_merge': False},
        ]

    def test_default_best_and_selected(self):
        formats = self.choices()
        self.assertEqual(resolver.select_preferred_format(formats)['id'], '1080p')
        self.assertEqual(resolver.select_preferred_format(formats, prefer='best')['id'], '1080p')
        self.assertEqual(resolver.select_preferred_format(formats, selected='480p')['id'], '480p')

    def test_resolution_caps_and_smallest_fallback(self):
        formats = self.choices()
        self.assertEqual(resolver.select_preferred_format(formats, resolution='1080')['id'], '1080p')
        self.assertEqual(resolver.select_preferred_format(formats, resolution='720')['id'], '720p')
        self.assertEqual(resolver.select_preferred_format(formats, resolution='480')['id'], '480p')
        self.assertEqual(resolver.select_preferred_format(formats, resolution='360')['id'], '480p')
        low = formats + [
            {'id': '360p', 'kind': 'video', 'ext': 'mp4', 'height': 360, 'width': 640,
             'filesize': 500_000, 'has_video': True, 'has_audio': True, 'requires_merge': False},
        ]
        self.assertEqual(resolver.select_preferred_format(low, resolution='360')['id'], '360p')
        self.assertEqual(resolver.select_preferred_format(low, resolution='480')['id'], '480p')
        low_only = [choice for choice in low if choice['id'] != '480p']
        self.assertEqual(resolver.select_preferred_format(low_only, resolution='480')['id'], '360p')
        # No choice at or below the cap: smallest listed video, not audio or the largest.
        above = [choice for choice in formats if choice['id'] != '480p']
        self.assertEqual(resolver.select_preferred_format(above, resolution='480')['id'], '720p')
        # Unknown resolution values fall back rather than inventing a format.
        self.assertEqual(resolver.select_preferred_format(formats, resolution='8k')['id'], '1080p')

    def test_compact_and_audio_preferences(self):
        formats = self.choices()
        self.assertEqual(resolver.select_preferred_format(formats, prefer='compact')['id'], 'audio')
        self.assertEqual(resolver.select_preferred_format(formats, resolution='compact')['id'], 'audio')
        self.assertEqual(resolver.select_preferred_format(formats, prefer='audio')['id'], 'audio')
        self.assertEqual(resolver.select_preferred_format(formats, resolution='audio', format='m4a')['id'], 'audio')

    def test_format_preference_falls_back_to_listed_choices(self):
        formats = self.choices()
        self.assertEqual(resolver.select_preferred_format(formats, format='webm')['id'], '720p')
        self.assertEqual(resolver.select_preferred_format(formats, format='mp4')['id'], '1080p')
        # Unavailable format still yields a listed choice.
        self.assertEqual(resolver.select_preferred_format(formats, format='mp3')['id'], '1080p')
        # Audio-only preference without listed audio falls back to listed formats.
        video_only = [choice for choice in formats if choice['kind'] != 'audio']
        self.assertEqual(resolver.select_preferred_format(video_only, prefer='audio')['id'], '1080p')
        # Resolution cap combined with format preference.
        self.assertEqual(resolver.select_preferred_format(formats, resolution='720', format='mp4')['id'], '480p')

    def test_invalid_or_empty_inputs(self):
        self.assertIsNone(resolver.select_preferred_format(None))
        self.assertIsNone(resolver.select_preferred_format([]))
        self.assertIsNone(resolver.select_preferred_format([{'id': ''}, None, 'x']))
        self.assertIsNone(resolver.select_preferred_format([{'ext': 'mp4'}]))
        # Single choice is returned regardless of preference.
        one = [self.choices()[1]]
        for kwargs in ({'prefer': 'compact'}, {'resolution': 'audio'}, {'format': 'mp4'}):
            self.assertEqual(resolver.select_preferred_format(one, **kwargs)['id'], '720p')


if __name__ == '__main__':
    unittest.main()
