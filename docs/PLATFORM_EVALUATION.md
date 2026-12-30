# Platform evaluation — 18 December 2026 (updated 30 December 2026)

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
FFmpeg was **not installed** in the original local probe environment. HLS video
formats were therefore omitted from choices unless FFmpeg was available; merged
video+audio formats were also omitted. The later Railway deployment image does
include FFmpeg, so its HLS/remux behavior is recorded separately below.

## Summary

| Platform | URL patterns considered | Permission / platform requirement | Live result | Download result | Support decision |
| --- | --- | --- | --- | --- | --- |
| Facebook | `/share/v/<id>/`, `/watch/?v=<id>`, `/reel/<id>/`, `/videos/<id>/`; `fb.watch` short links resolve by HTTPS redirect first | Public post/video the user may save; no login | 1 of 2 probed video URLs extracted: `https://www.facebook.com/share/v/1F81jU6vXQ/` returned `hd`/`sd` progressive MP4 and an M4A audio format (114 s, 3 choices; selected `hd`). `https://www.facebook.com/radiokicksfm/videos/3676516585958356/` failed with `Cannot parse data` (`extraction_failed`). | `sd` downloaded as 4,101,899 bytes `video/mp4`; `hd` was 14,242,684 bytes; `verify_local_file` accepted the downloaded file. | Best-effort public video extraction through yt-dlp. Unsupported videos fail honestly. |
| Instagram | `/p/<code>/`, `/reel/<code>/`, `/reels/<code>/`, `/tv/<code>/` | Public post; no login allowed | Both `https://www.instagram.com/reel/Chunk8-jurw/` and `https://www.instagram.com/p/BQ0eAlwhDrw/` failed: “Requested content is not available, rate-limit reached or login required” → `auth_required` (HTTP 422). | None offered. | Not supported in this environment. No cookie or session workaround. |
| TikTok | `/@user/video/<id>`; `vm.tiktok.com` / `vt.tiktok.com` short links resolve by HTTPS redirect first | Public video; no login | One URL failed with “Your IP address is blocked from accessing this post” → `platform_blocked`; two others failed with “Unable to extract webpage video data” → `extraction_failed`. | None offered. | Not verified working; reports the actual block/extractor error. |
| X / Twitter | `/<user>/status/<id>`, `/i/web/status/<id>`; `t.co` short links resolve by HTTPS redirect first | Public post video the user may save | Two public video posts extracted (3 and 6 choices, 15 s and 30 s): best progressive MP4s were 728×720 (~4.0 MB) and 1280×720 (~7.8 MB); one post failed → `extraction_failed`. | Progressive `http-288` from the first post downloaded as 196,863 bytes `video/mp4` and passed file validation. | Best-effort public video extraction. Text/image-only posts can still return no downloadable formats. HLS audio choices were listed but not live-download tested. |
| Reddit | `/r/<sub>/comments/<id>/<slug>/`, `/comments/<id>/`, `old.reddit.com/...`; `redd.it` short links resolve first | Public post; no login | All three probed comment URLs failed: “Account authentication is required” → `auth_required` (HTTP 422). | None offered. | Not supported. No account/cookie integration. |
| Pinterest | `/pin/<id>/`; `pin.it` short links resolve by HTTPS redirect first | Public video pin the user may save | Two public video pins extracted 6 choices each (e.g. 57 s origami pin; selected direct `V_720P` 1080×1920 MP4). Smaller HLS video variants were omitted because FFmpeg was absent. | Direct `V_720P` downloaded as 18,403,864 bytes `video/mp4` and passed file validation. The smaller HLS variant without FFmpeg downloaded 3,582,152 bytes but failed MP4 content validation (`invalid_media`), so HLS video formats are now offered only when FFmpeg is present. | Best-effort public video pin extraction through yt-dlp when a direct MP4 is returned; image pins are not treated as video and no silent gallery save exists. |
| Mastodon | Only `https://mastodon.social/@user/<numeric-id>` public status links | Public status with media attachments | Live-checked 18 December 2026 against public `mastodon.social` statuses: a single-image status returned 200 with one option, a three-image status returned 200 with three options, and no-media/nonexistent-status requests returned structured 422; `/api/resolve` returned `choices`. | One 844,137-byte `image/png` attachment was inspected and downloaded with matching name/MIME; a 36,323,510-byte video attachment listed by the adapter was rejected by inspection with HTTP 413 (over 32 MiB). | Supported for public `mastodon.social` statuses only; other instances remain unsupported. Device/UI validation still pending. |

## Railway deployment-network spot checks (18 December 2026)

These are additional point-in-time probes from the Railway `ams` service at
`https://sharesave-production.up.railway.app`, not a new support commitment.
The Railway image includes FFmpeg and yt-dlp. Results can differ from the local
probe environment because the public egress IP and region differ.

| Source | Probe URL | Observed result | Download result |
| --- | --- | --- | --- |
| Streamable | `https://streamable.com/moo` | Metadata returned one 852×480 MP4 choice. | `mp4` downloaded as 3,044,857 bytes `video/mp4`; `ftyp` header checked. |
| SoundCloud | `https://soundcloud.com/giovannisarani/mezzo-valzer` | Metadata returned `hls_aac_160k` and `hls_aac_96k` with `ffmpeg: true`. | `hls_aac_160k` downloaded as 3,634,704 bytes `audio/mp4`; `ftyp` header checked. Metadata estimated 3,602,680 bytes, so extracted-media `expected_size` was made advisory after the initial request returned a false 409. |
| Facebook | `https://www.facebook.com/share/v/1F81jU6vXQ/?mibextid=wwXIfr` | `extraction_failed` (422) from this egress IP. | None offered. Honest failure; not a permanent platform guarantee. |
| Instagram | `https://www.instagram.com/reel/Chunk8-jurw/` | `extraction_failed` (422) from this egress IP. | None offered. Honest failure; no login/cookie workaround. |

The Railway deployment has no nftables host egress boundary or Caddy proxy; it
uses Railway's managed TLS edge, app-layer URL/DNS/TLS validation and the
yt-dlp loopback proxy. These results do not change the public-release gates.

### Operator-reported Facebook Shortcut result (22 December 2026)

On 22 December 2026 the operator reported that a Facebook download through the
published iPhone Shortcut works. The exact Facebook URL, device, job/status
response and final Photos/Files save were not captured, so this is
operator-reported evidence and not a repository-captured probe or support
guarantee. It does not show that the specific `/share/r/` URL that returned
HTTP 422 `extraction_failed` from the Railway egress on 21 December now
succeeds; see `docs/SHORTCUT_SOCIAL_FAILURES.md` for the dated investigation.
The operator note is separate from the API-level verification below.

### 22 December 2026 follow-up: dual-stack DNS fix and live verification

Railway extraction failed for dual-stack Facebook/Instagram hosts because
`_validated_public_host()` validated all A/AAAA answers then pinned
`sorted(ips)[0]`. Lexicographic sorting selected IPv6; the Railway container
has no IPv6 route, so `LocalEgressProxy` failed at `connect` with
`OSError errno=101` (`ENETUNREACH`), surfaced as HTTP 422 `extraction_failed`.
Local DNS returned IPv4 only. Commit `b87295e` now prefers a validated public
IPv4 answer when both families exist (IPv6-only hosts still use IPv6 and any
non-public answer still rejects the host), removes temporary URL-redacted
diagnostics, and adds a regression test; deployment
`0cddd7e7-a293-473d-b570-ccfedd8babf8` observed `SUCCESS`.

Point-in-time live results at `https://sharesave-production.up.railway.app`
from 22 December 2026:

| Source | Probe URL | `/api/resolve` | Download / Shortcut |
| --- | --- | --- | --- |
| Facebook | `https://www.facebook.com/share/v/1CdQAXvWpV/?mibextid=wwXIfr` | HTTP 200 `media`, 11 formats (`hd`/`sd` MP4, merged video+audio, M4A), duration 91 s | `/api/file` `format_id:"hd"` returned 10,123,669 bytes `video/mp4` (`ftypisom` MP4) in 7.6 s; async `/api/shortcut/download` reached `ready` (`format_id:"hd"`, `save_to:"photos"`, `verification:"file_staged_unverified_save"`), served the file once, reuse returned 410. |
| Instagram | `https://www.instagram.com/reel/DhFz9iDTOdu/?dmpr=YmJvbTl1bHMxc3R2` | HTTP 200 `media`, title “Video by javascriptmastery”, formats 1–3, merged 1080×1920/720×1280/540×960/360×640, M4A audio, `ffmpeg:true` | `/api/file` `format_id:"3"` returned 3,049,295 bytes `video/mp4` (`ftypisom` MP4) in 6.3 s. |
| Facebook | `https://www.facebook.com/share/v/1F81jU6vXQ/?mibextid=wwXIfr` | HTTP 200 `media`, 11 formats | Not downloaded in this follow-up. |
| Instagram | `https://www.instagram.com/reel/DhM-dSls9z2/?fqnt=NnQ4Nm02Y2ZpNzcz` | HTTP 200 `media`, 8 formats | Not downloaded in this follow-up. |
| Facebook | `https://www.facebook.com/share/r/1AAvSd9UC1/?mibextid=wwXIfr` | HTTP 422 `unsupported_source` live; local yt-dlp 2025.10.14 still extracts 3 choices | Not offered live; link-variant/deployment mismatch remains open. |

Temporary downloaded files were inspected for `ftypisom` headers and removed;
the server validated the extracted streams. These are point-in-time
best-effort outcomes depending on URL form, egress and extractor updates, not
platform guarantees, and ShareSave still cannot verify a final browser or
iPhone Photos/Files save. Production gates remain open.

## Mastodon adapter live checks (18 December 2026)

Point-in-time checks of `/api/mastodon` and `/api/resolve` on the Railway
private-test deployment (`https://sharesave-production.up.railway.app`, code
commit `304e714`), which uses the documented public status API at
`mastodon.social`. Only public `mastodon.social` status links are accepted;
other instances and private statuses are out of scope. Requests were spaced to
stay within the 12/minute per-client quota.

| Case | Probe URL | Observed result |
| --- | --- | --- |
| Single image attachment | `https://mastodon.social/@idiot_cola/117809052227415863` | `POST /api/mastodon` HTTP 200 `application/json`, one option (`type: image`, `files.mastodon.social` JPEG URL). |
| Multiple image attachments | `https://mastodon.social/@jesusJAT/117808950663545688` | `POST /api/mastodon` HTTP 200, three unique options (all `image`, `files.mastodon.social` JPEG URLs); not downloaded. |
| Missing media | `https://mastodon.social/@rudigermeyer/117809159968573085` | HTTP 422 `{"detail":"No supported direct media attachments found on this public status."}`. |
| Unavailable/nonexistent status | `https://mastodon.social/@probe/999999999999999999999` | HTTP 422 `{"detail":"Public status unavailable."}`. |
| Resolve + inspect + download | `https://mastodon.social/@rumbleandhoney/117809112087877070` | `/api/resolve` HTTP 200 `{kind:"choices",source:"mastodon.social",options:[{url,type:"image",description:"..."}]}`; `/api/inspect` returned `70b3d8fbf39f4c5a.png`, `image/png`, 844,137 bytes; `/api/file` with those expected fields returned 844,137 bytes starting `89504e470d0a1a0a` (SHA-256 prefix `b8a4fd03e8d198b7`), `X-ShareSave-Name: 70b3d8fbf39f4c5a.png` and `X-ShareSave-Mime: image/png`. |
| Attachment failing inspection | `https://mastodon.social/@hotsexyfatgirlchannel/117806955110162489` (video attachment, HEAD `Content-Type: video/mp4`, `Content-Length: 36323510`) | `/api/mastodon` returned the video option, then `/api/inspect` on its `files.mastodon.social` URL returned HTTP 413 `{"detail":"File exceeds the 32 MiB limit of this starter."}`. |
| Other instance | `https://mastodon.online/@user/117806955110162489` | HTTP 422 `{"detail":"Only public mastodon.social status links are supported."}`. |

Instance and federation limits (live probes plus implementation limits): the adapter accepts only
`https://mastodon.social/@user/<numeric-id>` paths (the username is ignored for
lookup; an optional trailing slash is accepted) and fetches only the fixed
public status API path. The response must be public; private, direct and
followers-only statuses, other Mastodon instances, remote account URLs using
`@domain` in the path, and statuses whose API response is non-JSON, oversized
or has ambiguous length are unsupported or rejected. Attachment URLs returned
by mastodon.social are checked only for public HTTPS destination when the
status is listed; type/size/content validation happens when the user selects
one (as the 413 video case shows). Federated/remote origin URLs were not
exercised beyond rejecting a non-`mastodon.social` instance link; listing and
attachment fetch availability depend on mastodon.social's public API and rate
limits. No physical-device or browser-flow UI check is recorded here.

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
  against the 32 MiB limit, name and MIME metadata, and deleted after the
  response. Extracted-media `expected_size` is advisory because extractor sizes
  can be estimates or change during HLS remux; name/MIME mismatches still fail
  with HTTP 409.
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

## Apple Shortcuts handoff (18 December 2026)

`POST /api/shortcut/download` uses the same resolver, URL/IP/TLS validation,
content validators, 32 MiB cap, identity and quota rules as the web flow, so it
does not add platform coverage. It stages one validated file (direct file,
first listed public `mastodon.social` attachment, or selected extracted media)
in a private temporary directory and returns a short-lived, single-use,
peer-bound download link; it never claims iOS completed a Photos/Files save.
The `/ios` page documents the exact Shortcut actions and optional `async: true`
polling. `SHARESAVE_IOS_SHORTCUT_URL` is unset by default; the install button
remains disabled until an operator configures a validated iCloud Shortcut link.
On 18 December 2026 the operator supplied the link
`https://www.icloud.com/shortcuts/19159c5c8b31413f92605b40b3f31967` for the Railway
private test; on 19 December 2026 the operator updated it to
`https://www.icloud.com/shortcuts/6949aa099905487c8ab51a4d934108c9` (both
recorded below). Physical-iPhone testing and the final OS save remain unverified.

The Railway test deployment (commit `84ef723`, deployment
`966068c9-d331-4aa0-9475-c6ef0058c02e` observed `SUCCESS`) was checked live on
18 December 2026 with `SHARESAVE_PUBLIC_BASE_URL=https://sharesave-production.up.railway.app`
and `SHARESAVE_SHORTCUT_DB=/data/sharesave-shortcuts.sqlite3`; at the time of
those checks no iCloud Shortcut link was configured (`configured:false`, install
button disabled).
Sync direct-file staging (Python `LICENSE`, 13,804 bytes, `text/plain`,
`save_to:files`) returned a public download URL, exact bytes and attachment
headers, then 410 on reuse, 404 for an unknown token and 410 for delivered job
status. Async polling (`async:true`) worked for the Python logo PNG (15,770
bytes, `image/png`, `save_to:photos`) and Streamable `https://streamable.com/moo`
(`sharesave-streamable.mp4`, 3,044,857 bytes, `video/mp4`, `save_to:photos`,
kind `media`, valid `ftyp`), serving once with subsequent 410; a failed async
image probe returned an honest failed job (422 `unavailable`) and a request
burst hit 429. Structured 400 `invalid_url` and 422 `invalid_request` responses,
`/ios` headers/content and `/api/ios/config` unconfigured state were also
verified. This does not add platform coverage, does not verify the final
Photos/Files save and is not a physical-iPhone test. Platform support/error
behavior for Facebook, Instagram, Streamable, SoundCloud and other sources
remains as recorded in the dated probes above (the later 22 December
operator-reported Facebook Shortcut note is separate and not a probe); Shortcut
requests receive the same honest JSON errors (for example `extraction_failed`,
`login_required` or `unavailable`) when extraction fails. Staged-file/expiry
cleanup is covered by deterministic
store tests; live expiry timing and volume persistence across redeploys were not
directly observed.

### Operator-supplied iCloud link check (18 December 2026)

After the operator supplied the published Shortcut link
`https://www.icloud.com/shortcuts/19159c5c8b31413f92605b40b3f31967`, Railway service variable
`SHARESAVE_IOS_SHORTCUT_URL` was set and deployment
`e4860aeb-f8d1-4f0a-9923-c5aa7bbd424f` (commit `43f8d88`) was observed
`SUCCESS`. Live `GET /api/ios/config` returned HTTP 200 with `no-store` and
`{"configured":true,"shortcut_url":"https://www.icloud.com/shortcuts/19159c5c8b31413f92605b40b3f31967","configuration_error":null,"api_endpoint":"/api/shortcut/download","method":"POST","async_supported":true,"link_ttl_seconds":600,"max_bytes":33554432,"save_targets":["photos","files"],...}`.
`GET /ios` returned HTTP 200 with `no-store`; a headless Chrome run after the
config fetch showed the install anchor without `aria-disabled`/`is-disabled`,
with `href` set to the iCloud link and status text `Install link configured ·
temporary downloads expire after 10 min. Opens iCloud in the Shortcuts app;
review every action before adding.`. The iCloud URL returned HTTP 200 and
headless Chrome loaded the Shortcut page named “Sharesave” with the not-found
panel hidden. No code changed; 190 tests still pass. Physical-iPhone
installation, permission prompts, Share Sheet behavior and the final
Photos/Files save remain unverified.

### Published Shortcut record inspection (18 December 2026)

The iCloud public record endpoint
`https://www.icloud.com/shortcuts/api/records/19159c5c8b31413f92605b40b3f31967`
returned record JSON and the `shortcut.shortcut` asset (1,764-byte binary plist,
`signingStatus: APPROVED`, `WFWorkflowClientVersion: 4042.0.4`). Decoding with
`plistlib` showed five actions:

1. `is.workflow.actions.getitemfromlist` — first item of `ExtensionInput`.
2. `is.workflow.actions.urlencode` — URL-encode the first shared input.
3. `is.workflow.actions.detect.link` — pass the encoded text through Detect Link.
4. `is.workflow.actions.url` — build `https://sharesave-production.up.railway.app/share?url=<encoded input>`.
5. `is.workflow.actions.openurl` — open that URL in the browser.

This is a web-share flow that opens ShareSave's SPA `/share` route and hands
off to browser saving; it is not the `/api/shortcut/download` async/API recipe
described on `/ios` and it does not itself save to Photos/Files. Republishing a
replacement requires the operator's Apple ID and Shortcuts app (no CLI/API
publish or overwrite of the existing iCloud link ID). `/ios`, `/ios.js`, Setup
copy and docs were corrected to state this; service worker cache bumped to
`sharesave-shell-v8`. No physical-iPhone test was performed.

### Updated operator iCloud link inspection (19 December 2026)

The operator supplied the updated published Shortcut link
`https://www.icloud.com/shortcuts/6949aa099905487c8ab51a4d934108c9` and Railway
variable `SHARESAVE_IOS_SHORTCUT_URL` was updated to it. Its iCloud public
record endpoint
`https://www.icloud.com/shortcuts/api/records/6949aa099905487c8ab51a4d934108c9`
returned record JSON with `fields.name: "ShareSave"` and
`signingStatus: APPROVED`. The record's `shortcut` asset is a 7,709-byte binary
plist (the `signedShortcut` blob is 25,985 bytes, `AEA1` header). Decoding the
asset showed 61 actions implementing the asynchronous API recipe:

1. `Detect Link` on the Share Sheet extension input and take the first item,
   with an empty-input guard notification.
2. `POST https://sharesave-production.up.railway.app/api/shortcut/download`
   with JSON `url`, `async: true`, `resolution: "best"` and `format: "auto"`.
3. Poll job status up to 30 times with a 2-second delay.
4. GET the single-use `download_url`.
5. If `save_to == "photos"`, use `savetocameraroll` (Save to Photo Album); if
   `save_to == "files"`, use `documentpicker.save` with
   `AskWhereToSave = true` (Save File); then show a success notification.
6. On API failure/timeout, show honest failure/timeout notifications.

This replaces the previous link's five-action web-share flow and matches the
`/ios` API recipe. `/ios`, `/ios.js`, Setup copy, tests and docs were updated
with this disclosure; `web/sw.js` cache was bumped to `sharesave-shell-v9` and
explicit light/dark theme support with the `/theme.js` toggle was added. Commit `300ffb5` was pushed and Railway deployment
`21c02d57-a8c8-4a6f-8494-b0c9c540f043` observed `SUCCESS`; live
`GET /api/ios/config` returned `configured:true` with this exact link, and
`/ios` served the updated theme toggle and 61-action recipe disclosure. As with
every Shortcut, ShareSave reports only `file_staged_unverified_save`; physical
iPhone installation, permission prompts, Share Sheet behavior, polling timing,
Photos/Files saving, notifications and expiration/network cases remain
unverified by ShareSave. The operator reported on 19 December 2026 that
physical iPhone/Android and browser save flows worked on the live deployment;
that is operator-reported and not repository-captured device evidence, and the
detailed edge cases remain unverified.

### Merged FFmpeg video+audio live check (18 December 2026)

With a temporary static FFmpeg 7.1 binary (`SHARESAVE_FFMPEG`), the local real
FastAPI server resolved the live HLS source
`https://storage.googleapis.com/shaka-demo-assets/angel-one-hls/hls.m3u8`
(`yt-dlp -J` showed 60 s duration, video-only 482/784/1146/1410/1824 and
audio-only `default-audio-group-stream_4..9`). `resolver.normalize_metadata`
produced five merged `video + audio` choices (144p, 240p, 360p, 480p, 576p) and
four audio-only choices. `POST /api/file` for
`482+default-audio-group-stream_4` returned HTTP 200 after 38.08 s with
`Content-Length: 1715782` matching the received bytes, `X-ShareSave-Name:
sharesave-generic.mp4`, `X-ShareSave-Mime: video/mp4`, `ftypisom` header, and
FFmpeg reported 60 s H.264 192×144 video plus AAC stereo audio. Temporary
staging was cleaned up. `POST /api/file` for the 480p merged choice returned
HTTP 504 timeout at the 45-second deadline. On the Railway deployment, `/api/resolve`
returned the same five merged and four audio-only choices, and `/api/file` for
`482+default-audio-group-stream_4` returned HTTP 200 with the same 1,715,782
bytes, matching `Content-Length`/`X-ShareSave-Name`/`X-ShareSave-Mime` and
`ftypisom` header in 13.16 s (headers at 11.75 s). These were API/real-server
checks; no browser media auto-download was run.

### Facebook share shortlink fallback (22 December 2026)

Railway's yt-dlp 2026.12.12 followed `https://www.facebook.com/share/v/14y6gXbpA8k/?mibextid=wwXIfr` to a `www.facebook.com/login` redirect and raised `Unsupported URL`, while the canonical `/reel/1920243332722183/` page resolved and downloaded. The same failed for the older `/share/r/1AAvSd9UC1/` shortlink even after the dual-stack DNS fix. Commits `a7ab6dd` and `fb910fd` resolve only Facebook `/share/v/` and `/share/r/` URLs by fetching the bounded public share page through the validated egress proxy with a mobile Safari user agent, accepting only same-site HTTPS canonical/`og:url` metadata pointing at a public Facebook post/video/reel/watch/php page, and retrying the extractor once for both metadata and downloads. No cookies, login, DRM or authentication bypass is used; redirects stay on Facebook and stop at login/checkpoint pages; without safe canonical metadata the original error is returned honestly.

Live on deployment `195bc14e-7166-4665-9efe-0717cbc0efde` (`fb910fd`, `SUCCESS`) on 22 December 2026: the supplied `/share/v/14y6gXbpA8k/` resolved HTTP 200 `media` (8 formats) and `/api/file` `format_id:"hd"` returned HTTP 200, 9,026,204 bytes `video/mp4` (`ftypisom` MP4, SHA-256 matching the canonical `/reel/` workaround); the supplied `/share/r/1AAvSd9UC1/` resolved HTTP 200 `media` (11 formats) and `/api/file` `format_id:"sd"` returned HTTP 200, 3,527,098 bytes `video/mp4` (`ftypisom`). Invalid share code and `https://example.com/` returned honest 422 `unsupported_source`. These are point-in-time server/API checks, not guaranteed Facebook coverage; final browser/Photos/Files saves remain unverified by ShareSave. Local fixture tests (`213` Python tests) cover share-URL validation, metadata parsing, unsafe target rejection and download retry/cleanup.

### Public Threads extraction and YouTube runtime check (23 December 2026)

Commit `5bc7d3b` adds a bounded public Threads adapter to `ytdlp.py` (no
yt-dlp Threads extractor exists) and updates `requirements.txt` to
`yt-dlp[default,deno]>=2026.12.12,<2027` (Python 3.11+; Railway image uses
Python 3.12) so yt-dlp has `yt-dlp-ejs 0.9.0` and a Deno runtime for its own
normal extraction logic. The runtime is not used to bypass login, cookies or
bot checks.

- Threads URL handling accepts only HTTPS `threads.com`/`threads.net`
  `@user/post/<code>` paths (optional `/media`, query stripped before fetch),
  validates same-site redirects (max 3, login/checkpoint refused) and fetches at
  most 4 MiB of public HTML through the existing validated `LocalEgressProxy`
  with a mobile Safari user agent and HTML `Accept` header. It parses embedded
  JSON post objects by matching `code` with bounded traversal, extracts safe
  public HTTPS `video_versions` (deduplicated, format IDs `v<type>` such as
  `v101`, `v102`, `v103`, no credentials/private IP/custom ports), and reports
  `source: "threads-public-page"` instead of falsely claiming `yt-dlp`.
- If the main post page is blocked or lacks post JSON, the adapter fetches the
  post's public `/embed` page and parses only safe public HTTPS
  `<video>`/`<source>` URLs as format `embed`; no auth bypass is involved.
  Downloads re-fetch the public post/embed page and resolve the selector to a
  fresh CDN URL for yt-dlp's generic download path (`--format best`). Stale
  selectors return `format_unavailable`; posts with no public video return
  `no_downloadable_formats`; 401/302-to-login → `auth_required`, 403 →
  `platform_blocked`, 404/410 → `unavailable`, 429 → `rate_limited` (503).
- `resolver.py` classifies Threads posts as platform `threads`/label `Threads`,
  adds `threads.com`/`threads.net` to media-page hosts, shares
  `safe_https_media_url` with the existing format validator, and accepts an
  explicit `normalize_metadata(..., source=...)` for the honest source label.

Local bounded verification (23 December 2026):

| Case | Result |
| --- | --- |
| `https://www.threads.com/@instagram/post/DQNCKbZjq-v` | Metadata returned 3 formats `v101`–`v103` (720×1280 MP4, `source: threads-public-page`, selected `v103`); yt-dlp download of `v103` produced 2,552,492 bytes `video/mp4` with `ftypisom` header and temporary files removed. |
| `https://www.threads.com/@zuck/post/DhBo9uzkuuy/media` | Metadata returned 3 formats `v101`–`v103` (960×720 MP4, selected `v103`). |
| `https://www.threads.com/@nasa/post/DaDiBxclMT9` (image post) | Honest `no_downloadable_formats` (“This Threads post has no public downloadable video.”). |
| Public `/embed` page for the first post | Parsed a safe public HTTPS `<source>` MP4 URL; ranged probe returned HTTP 206 `video/mp4`, total 613,346 bytes. |

Railway deployment-network check on `8eac4fa1-81e7-4184-a545-e92e4c0de20a`
(commit `5bc7d3b`, `SUCCESS`; `30` Node tests and `230` Python tests passed
locally, including Threads parser/metadata/download/embed/error tests):

| Case | Railway `/api/resolve` result |
| --- | --- |
| Public Threads video post above | HTTP 503 `rate_limited`; Threads returned HTTP 429 from the Railway `ams` egress IP for both the main post page and the public `/embed` fallback. Honest failure; no proxy rotation, cookie or bypass workaround was added. |
| `https://www.youtube.com/watch?v=jNQXAC9IVRw` | HTTP 422 `auth_required`. A temporary redacted stderr-category diagnostic on diagnostic deployment `a754ba1b-f1f3-433c-a9d3-20f1f6cb78c9` observed YouTube “not a bot”/sign-in/cookie text (`flags=not_a_bot,sign_in,cookies`); the diagnostic logging was removed before final commit `5bc7d3b`. In a local `python:3.12` container with `yt-dlp 2026.12.12` + `yt-dlp-ejs` + Deno, a public YouTube `--skip-download` probe succeeded from the local network, so the Railway failure is a platform bot-check/egress limitation rather than missing JS runtime. No authentication/bot-check bypass was attempted. |

These are point-in-time, egress-dependent results. Threads extraction is
verified from the local network but not from the Railway deployment; YouTube
remains best-effort and returned an honest auth-required error from Railway.
Final browser/Photos/Files saves remain unverified by ShareSave.

### Reported YouTube Short follow-up (24 December 2026)

The operator reported `https://youtube.com/shorts/mFNnA20hBc4?si=q67qJSKNAotJD3gi`
showing `Failed` with “This source requires authentication, a private session,
or cookies and is not supported.” Live Railway probes on 24 December 2026
showed this was intermittent bot-check behavior, not a permanent login gate:

| Check | Result |
| --- | --- |
| Railway `POST /api/resolve` | HTTP 200 in 5.5 s: `kind:"media"`, `platform:"youtube"`, `source:"yt-dlp"`, `selected:"18"`, `ffmpeg:true`, duration 38 s, uploader `Shivam Gupta`; format `18` = `360×480 · MP4 · 1.0 MB` (`width:360`, `height:480`, `filesize:1080905`, `kind:"video"`, `requires_merge:false`), with merged/audio choices also listed. |
| Railway `POST /api/file` (`format_id:"18"`, `expected_name:"sharesave-youtube.mp4"`, `expected_mime:"video/mp4"`) | HTTP 200 in 11.5 s: `Content-Length: 1080905`, `X-ShareSave-Mime: video/mp4`, `X-ShareSave-Name: sharesave-youtube.mp4`, body prefix `00000018667479706d703432` (`ftypmp42`), size 1,080,905 bytes. |
| Local fresh current-stack container (`yt-dlp 2026.12.12`, `yt-dlp-ejs 0.9.0`, Deno 2.9.10, FFmpeg) | 6 of 7 metadata attempts (selected `18`) and 5 of 6 download attempts succeeded; failures returned `auth_required`. An instrumented metadata failure captured YouTube's “Sign in to confirm you’re not a bot. Use --cookies-from-browser or --cookies for the authentication.” stderr. Successful downloads were 1,080,905 bytes `video/mp4` (`ftypmp42`). |

`resolver.py` previously fell through to the `sign in`/`cookies` auth matcher
for that bot-check string. Commit `2cc7e35` maps `not a bot`, `captcha` and
`bot check` stderr text to `platform_blocked` (“The platform is blocking
requests from this server.”) before the auth matcher and adds a regression case
in `tests/test_resolver.py`. `PYTHONPYCACHEPREFIX=/private/tmp/sharesave-pycache sh deploy/release-check.sh`
passed outside the sandbox (`30` Node tests, `230` Python tests, syntax checks,
`git diff --check`). Railway deployment `ed38b42d-8a94-4122-b371-e6667005d1ca`
observed `SUCCESS`; post-deploy `/healthz` returned HTTP 200 with all checks
`ok`. Temporary probe response/body files and the local probe image were
removed/cleaned up. No cookies, authentication, PO-token, player-client
workaround or bot-check bypass was added; YouTube extraction remains
intermittent/egress-dependent and final browser/Photos/Files saves remain
unverified.

### YouTube/media presentation and thumbnail proxy (30 December 2026)

This change adds product-quality YouTube/media handling without changing the
extraction boundary or claiming new live evidence:

- `resolver.youtube_video_url` accepts HTTPS `youtube.com` watch/Shorts/embed
  URLs and `youtu.be` links (11-character video ID), strips tracking/playlist
  query parameters, canonicalizes to `https://www.youtube.com/watch?v=<id>`,
  and rejects playlists, live/upcoming streams, channels, profiles, search,
  extra paths, credentials, custom ports and non-HTTPS links before any
  network request. `ytdlp.py` canonicalizes YouTube URLs before metadata and
  download; extraction remains the generic yt-dlp path (no YouTube-specific
  extractor, no cookies, PO tokens, alternate player clients, proxies, retry
  evasion or bot-check bypass).
- `resolver` exposes a sanitized `thumbnail` only when metadata lists a safe
  public HTTPS URL on allowlisted image CDNs (`ytimg.com`, `img.youtube.com`),
  preferring a listed width at or below 1280 px. The browser fetches it via
  the bounded same-origin `POST /api/thumbnail` proxy and converts the image
  blob to a `data:` URL, so CSP remains `img-src 'self' data:` and remote
  image URLs are never placed in the DOM. The proxy validates the host
  allowlist, public DNS answers and pinned TLS, follows no redirects, requires
  identity encoding and an unambiguous `Content-Length` if present, enforces
  an 8-second deadline and 2 MiB cap, accepts only JPEG/PNG/WebP/GIF MIME, runs
  full structural image validation (no pixel decoding), releases quota leases
  on every path and returns `no-store`/`nosniff`.
- UI: media cards display title, uploader, formatted duration, platform/source
  and thumbnail placeholder/loaded image; the format selector is grouped into
  video / merged / audio (`groupFormats`, omitting empty groups and preserving
  unknown kinds honestly); failure states show guidance for `platform_blocked`,
  `auth_required`, `region_restricted`, `playlist_unsupported`,
  `live_unsupported`, `no_downloadable_formats`, `ffmpeg_required`,
  `extractor_unavailable`, `unsupported_source`, `unavailable` and
  `file_too_large`; `360` was added to resolution preferences. No synthetic
  formats or transcoding were added; audio-only still selects only listed
  formats.
- Hardening: `/api/file` media staging now validates the extractor result
  shape, tempdir containment, regular non-symlink file, actual size against
  the reported size and 32 MiB limit, and routes streaming/cleanup through a
  shared idempotent cleanup that also runs on staging failures, stream aborts
  and early client disconnects.
- Verification: deterministic mocked/fixture tests only (`244` Python tests,
  `32` Node tests, passing; `deploy/release-check.sh` passed outside the
  sandbox). Commit `2e949ba` pushed to `main`; Railway deployment
  `5da12a57-a879-49dd-a405-c3b64c08be34` observed `SUCCESS` and non-quota
  static checks confirmed `/healthz`, `/api/ios/config` `360` option, strict
  `img-src 'self' data:` CSP, `/ios` `360` copy and `sharesave-shell-v10`. No
  new live YouTube resolve/download probe and no physical-device
  or browser E2E thumbnail UI check were performed for this change. The
  24 December 2026 live evidence and 23 December 2026 limitations above remain
  the latest live YouTube observations: YouTube is best-effort and
  egress-dependent from Railway, `platform_blocked` is reported honestly, final
  browser/Photos/Files saves remain unverified by ShareSave, and all
  production gates remain open.

### Operator-authorized YouTube link check (30 December 2026)

After the 30 December UI/thumbnail change, the operator supplied an authorized
public YouTube link (video id `FX1ER3RJEaU`, originally shared as a `youtu.be`
URL with query parameters) and approved live verification. Results:

| Check | Result |
| --- | --- |
| Public YouTube oEmbed from the local network | HTTP 200 with title, author and `i.ytimg.com` thumbnail URL; the video is public. |
| Railway `POST /api/resolve` (`https://youtu.be/FX1ER3RJEaU?si=…`) | HTTP 422 `{"code":"platform_blocked","message":"The platform is blocking requests from this server."}` in 2.82 s, after canonicalization to `https://www.youtube.com/watch?v=FX1ER3RJEaU`. |
| Railway `POST /api/thumbnail` for the video's `i.ytimg.com` thumbnail | HTTP 200 in 0.81 s, `image/jpeg`, 16,330 bytes, JPEG magic `ffd8ffe0`, `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`. |

This confirms the new thumbnail proxy works live for the authorized video while
YouTube extraction from the Railway egress is currently blocked by YouTube's
bot check. No bypass (cookies, PO tokens, alternate clients, proxy rotation or
retry evasion) was attempted or added. YouTube remains best-effort and
egress-dependent on this deployment; final browser/Photos/Files saves remain
unverified by ShareSave.

## Reproduce

The probes used the same public URLs listed above through
`ytdlp.metadata(url, deadline, server.resolve_public_proxy)`, and selected
downloads used `ytdlp.download(url, format_id, deadline, server.resolve_public_proxy)`
followed by `server.verify_local_file(...)`. Results depend on network egress
and platform state; do not turn this record into a claim of universal platform
coverage.
