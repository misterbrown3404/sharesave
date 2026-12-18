# Platform evaluation — 18 December 2026

This record evaluates authorized public-media extraction through the ShareSave
resolver. It is point-in-time evidence from live metadata and limited download
probes using yt-dlp 2025.10.14 behind the loopback `LocalEgressProxy` (HTTPS
port 443 to validated public IPs only). Platform behavior varies by server IP,
region, rate limits and extractor updates; a probe failure is not a permanent
guarantee about a platform. Private, login-gated, DRM-protected, live, playlist
and multi-entry content is out of scope, and no cookie, account or browser
profile access is implemented.

Limits in effect for every probe: 32 MiB maximum file, 45-second request
deadline, a single media page, no live/upcoming streams, no playlists, no DRM.
FFmpeg was **not installed** in the probe environment. HLS video formats are
therefore omitted from choices unless FFmpeg is available; merged video+audio
formats are also omitted.

## Summary

| Platform | URL patterns considered | Permission / platform requirement | Live result | Download result | Support decision |
| --- | --- | --- | --- | --- | --- |
| Facebook | `/share/v/<id>/`, `/watch/?v=<id>`, `/reel/<id>/`, `/videos/<id>/`; `fb.watch` short links resolve by HTTPS redirect first | Public post/video the user may save; no login | 1 of 2 probed video URLs extracted: `https://www.facebook.com/share/v/1F81jU6vXQ/` returned `hd`/`sd` progressive MP4 and an M4A audio format (114 s, 3 choices; selected `hd`). `https://www.facebook.com/radiokicksfm/videos/3676516585958356/` failed with `Cannot parse data` (`extraction_failed`). | `sd` downloaded as 4,101,899 bytes `video/mp4`; `hd` was 14,242,684 bytes; `verify_local_file` accepted the downloaded file. | Best-effort public video extraction through yt-dlp. Unsupported videos fail honestly. |
| Instagram | `/p/<code>/`, `/reel/<code>/`, `/reels/<code>/`, `/tv/<code>/` | Public post; no login allowed | Both `https://www.instagram.com/reel/Chunk8-jurw/` and `https://www.instagram.com/p/BQ0eAlwhDrw/` failed: “Requested content is not available, rate-limit reached or login required” → `auth_required` (HTTP 422). | None offered. | Not supported in this environment. No cookie or session workaround. |
| TikTok | `/@user/video/<id>`; `vm.tiktok.com` / `vt.tiktok.com` short links resolve by HTTPS redirect first | Public video; no login | One URL failed with “Your IP address is blocked from accessing this post” → `platform_blocked`; two others failed with “Unable to extract webpage video data” → `extraction_failed`. | None offered. | Not verified working; reports the actual block/extractor error. |
| X / Twitter | `/<user>/status/<id>`, `/i/web/status/<id>`; `t.co` short links resolve by HTTPS redirect first | Public post video the user may save | Two public video posts extracted (3 and 6 choices, 15 s and 30 s): best progressive MP4s were 728×720 (~4.0 MB) and 1280×720 (~7.8 MB); one post failed → `extraction_failed`. | Progressive `http-288` from the first post downloaded as 196,863 bytes `video/mp4` and passed file validation. | Best-effort public video extraction. Text/image-only posts can still return no downloadable formats. HLS audio choices were listed but not live-download tested. |
| Reddit | `/r/<sub>/comments/<id>/<slug>/`, `/comments/<id>/`, `old.reddit.com/...`; `redd.it` short links resolve first | Public post; no login | All three probed comment URLs failed: “Account authentication is required” → `auth_required` (HTTP 422). | None offered. | Not supported. No account/cookie integration. |
| Pinterest | `/pin/<id>/`; `pin.it` short links resolve by HTTPS redirect first | Public video pin the user may save | Two public video pins extracted 6 choices each (e.g. 57 s origami pin; selected direct `V_720P` 1080×1920 MP4). Smaller HLS video variants were omitted because FFmpeg was absent. | Direct `V_720P` downloaded as 18,403,864 bytes `video/mp4` and passed file validation. The smaller HLS variant without FFmpeg downloaded 3,582,152 bytes but failed MP4 content validation (`invalid_media`), so HLS video formats are now offered only when FFmpeg is present. | Best-effort public video pin extraction through yt-dlp when a direct MP4 is returned; image pins are not treated as video and no silent gallery save exists. |
| Mastodon | Only `https://mastodon.social/@user/<numeric-id>` public status links | Public status with media attachments | Existing adapter uses the documented public status API; not live re-probed here. | Attachments are downloaded via the direct-file path after the user chooses one. | Supported for public `mastodon.social` statuses only; other instances remain unsupported. Live integration/device validation still pending. |

## Other yt-dlp extractors probed

These are not platform commitments; the generic media-page path uses yt-dlp for
other public HTTPS pages and applies the same validation and error mapping.

| Source | Probe URL | Observed result | Decision / note |
| --- | --- | --- | --- |
| SoundCloud | `https://soundcloud.com/giovannisarani/mezzo-valzer` | Metadata returned 2 HLS AAC audio choices (M4A, selected 160 kbps ~3.4 MB). | `hls_aac_96k` downloaded as 2,196,998 bytes `audio/mp4` and passed validation. Public audio works best-effort. |
| Streamable | `https://streamable.com/moo` | Metadata returned one 852×480 MP4. | `mp4` downloaded as 3,044,857 bytes `video/mp4` and passed validation. Best-effort public video works. |
| Vimeo | `https://vimeo.com/76979871` | “The web client only works when logged-in” → `auth_required`. | Not supported without login. |
| Dailymotion | `https://www.dailymotion.com/video/x2iuewm_...` | “The media is unavailable or has been removed.” → `unavailable`. | Not verified working from this environment. |
| YouTube | `https://www.youtube.com/watch?v=BaW_jenozKc` | “This video is unavailable” → `extraction_failed`. | Not verified working from this IP. When extraction does succeed, merged DASH video+audio choices additionally require FFmpeg. |
| Archive.org | `https://archive.org/details/Cops1922` | Detail page failed: the extractor's metadata request uses plain HTTP, which the HTTPS-only egress proxy rejects (HTTP 405 surfaced) → `extraction_failed`. | Detail pages are not supported by the proxy policy. Direct HTTPS file URLs can still use the direct-file engine if they meet its validation rules (not live-tested here). |
| Wikimedia Commons | `https://commons.wikimedia.org/wiki/File:Die_Temperaturkurve_der_Erde_(ZDF,_Terra_X)_720p_HD_50FPS.webm` | HTTP 429 surfaced → `rate_limited` (HTTP 503). | Not verified working; retry later may differ. |
| Imgur | `https://imgur.com/gallery/9tJ4H` | Gallery metadata has multiple entries → `playlist_unsupported`. | Gallery/album pages are not downloaded. Single direct image file URLs (`i.imgur.com/...`) use the direct-file engine path, not the media extractor. |

## Requirements and security behavior

- Content must be authorized by the user; the UI asks the user to confirm
  permission before saving. No DRM, authentication, private-post, paywall or
  login bypass exists.
- `yt-dlp` runs with an empty, fixed environment (no cookies, no browser profile,
  no cache, no plugins, no external config, no playlists, no retries) and sends
  all connections through `LocalEgressProxy`, which accepts only HTTPS `CONNECT`
  to port 443 after public-IP validation. HTTP metadata endpoints and private,
  loopback, link-local, metadata and multicast destinations are rejected.
- Extracted metadata and downloads are bounded: metadata output 4 MiB, metadata
  traffic 16 MiB, download traffic 80 MiB, subprocess stdout/stderr caps, process
  group kill on timeout, and a single-file temporary work directory. Downloaded
  bytes are re-validated with `verify_local_file` before being streamed, checked
  against the 32 MiB limit and `expected_*` metadata, and deleted after the
  response.
- FFmpeg is optional. Without it, merged `video+audio` formats and HLS video
  formats are not offered. With FFmpeg installed, yt-dlp can remux HLS and merge
  selected video+audio locally; FFmpeg receives only local temporary files and
  never fetches network content because yt-dlp's downloaders are pinned to native
  through the proxy.
- Error mapping is explicit: `auth_required`, `drm_protected`, `region_restricted`,
  `platform_blocked`, `rate_limited` (503), `ffmpeg_required`, `unsupported_source`,
  `format_unavailable`, `no_downloadable_formats`, `unavailable`, `timeout` (504),
  `file_too_large`, `invalid_format`, `invalid_media`, `extractor_unavailable`, and
  generic `extraction_failed`. Unsupported or blocked sources are never presented
  as working support.

## Reproduce

The probes used the same public URLs listed above through
`ytdlp.metadata(url, deadline, server.resolve_public_proxy)`, and selected
downloads used `ytdlp.download(url, format_id, deadline, server.resolve_public_proxy)`
followed by `server.verify_local_file(...)`. Results depend on network egress
and platform state; do not turn this record into a claim of universal platform
coverage.
