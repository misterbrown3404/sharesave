# Facebook and Instagram Shortcut investigation — 21–22 December 2026

## Update — 24 December 2026 (YouTube Short intermittent bot-check finding)

The reported YouTube Short `https://youtube.com/shorts/mFNnA20hBc4?si=q67qJSKNAotJD3gi`
failed in the web UI with `Failed` and “This source requires authentication, a
private session, or cookies and is not supported.” Live Railway probes showed
it was not permanently login-gated:

- `POST /api/resolve` returned HTTP 200 `media` in 5.5 s: `platform:"youtube"`,
  `source:"yt-dlp"`, `selected:"18"`, `ffmpeg:true`, duration 38 s, uploader
  `Shivam Gupta`; format `18` labeled `360×480 · MP4 · 1.0 MB`
  (`filesize:1080905`, not merged), plus merged/audio choices.
- `POST /api/file` with `format_id:"18"`, `expected_name:"sharesave-youtube.mp4"`
  and `expected_mime:"video/mp4"` returned HTTP 200 in 11.5 s:
  `Content-Length: 1080905`, `X-ShareSave-Mime: video/mp4`,
  `X-ShareSave-Name: sharesave-youtube.mp4`, and body prefix
  `00000018667479706d703432` (`ftypmp42`), size 1,080,905 bytes.
- A fresh local current-stack container (`yt-dlp 2026.12.12`, `yt-dlp-ejs
  0.9.0`, Deno 2.9.10, FFmpeg) succeeded on 6 of 7 metadata attempts and 5 of 6
  download attempts; failures returned `auth_required`. An instrumented
  metadata failure captured YouTube's “Sign in to confirm you’re not a bot.
  Use --cookies-from-browser or --cookies for the authentication.” stderr,
  which previously matched the auth-required words.

Commit `2cc7e35` maps `not a bot`, `captcha` and `bot check` stderr text to
`platform_blocked` (“The platform is blocking requests from this server.”)
before the auth matcher and adds a regression case. `PYTHONPYCACHEPREFIX=/private/tmp/sharesave-pycache sh deploy/release-check.sh`
passed outside the sandbox (`30` Node tests, `230` Python tests, syntax checks,
`git diff --check`). Railway deployment `ed38b42d-8a94-4122-b371-e6667005d1ca`
observed `SUCCESS`; post-deploy `/healthz` returned HTTP 200 with all checks
`ok`. Temporary probe response/body files and the local probe image were
removed/cleaned up. No cookies, authentication, PO-token, player-client
workaround or bot-check bypass was added; YouTube extraction remains
intermittent/egress-dependent and final browser/Photos/Files saves remain
unverified.

## Update — 23 December 2026 (Threads extraction added; YouTube bot-check finding)

The operator reported that Facebook, Instagram, X and TikTok video worked from
the deployment while Threads and YouTube video did not. Commit `5bc7d3b`
adds bounded public Threads post extraction without adding cookies, login or
auth bypass (details in `docs/PLATFORM_EVALUATION.md`):

- `resolver.py` recognizes HTTPS `threads.com`/`threads.net` `@user/post/<code>`
  posts as `threads`/`Threads`, validates post codes and safe public HTTPS
  media URLs, and accepts an explicit `normalize_metadata(..., source=...)`.
- `ytdlp.py` fetches the public post page through the existing validated
  `LocalEgressProxy` with a mobile Safari user agent and HTML `Accept` header
  (same-site redirects max 3, login/checkpoint refused, 4 MiB cap), parses
  embedded JSON post objects matching the post code with bounded traversal to
  list deduplicated safe public HTTPS `video_versions` (format IDs `v<type>`),
  reports `source: "threads-public-page"`, and falls back to the post's public
  `/embed` page (safe `<video>`/`<source>` URLs, format `embed`) if the main
  page is blocked or lacks post JSON.
- Downloads re-fetch the public post/embed page and resolve the selector to a
  fresh CDN URL for yt-dlp's generic download path (`--format best`). Stale
  selectors return `format_unavailable`; posts without public video return
  `no_downloadable_formats`; 401/login redirect/403/404/429 map honestly.
- `requirements.txt` now installs `yt-dlp[default,deno]>=2026.12.12,<2027`
  (Python 3.11+; Docker uses Python 3.12), providing `yt-dlp-ejs 0.9.0` and a
  Deno runtime for yt-dlp's own normal EJS logic. No bridge, cookie or
  bot-check bypass is implemented.

Validation: `PYTHONPYCACHEPREFIX=/private/tmp/sharesave-pycache sh deploy/release-check.sh`
passed outside the sandbox (`30` Node tests, `230` Python tests, syntax checks,
`git diff --check`). Railway deployment `8eac4fa1-81e7-4184-a545-e92e4c0de20a`
(`5bc7d3b`) observed `SUCCESS`. Local bounded extraction (same proxy policy)
resolved the public Threads video post `https://www.threads.com/@instagram/post/DQNCKbZjq-v`
with `v101`–`v103` (720×1280 MP4, `source: "threads-public-page"`, selected
`v103`) and downloaded 2,552,492 bytes `video/mp4` (`ftypisom`); a `/media`
post resolved 3 formats (960×720), an image-only post returned
`no_downloadable_formats`, and the public `/embed` sample parsed a safe MP4 URL
(ranged HTTP 206 `video/mp4`, total 613,346 bytes). Temporary files were
removed.

Live on Railway: the same public Threads post returned HTTP 503 `rate_limited`
(the Threads main page and `/embed` fallback both returned HTTP 429 from the
Railway `ams` egress IP), and public YouTube
`https://www.youtube.com/watch?v=jNQXAC9IVRw` returned HTTP 422 `auth_required`.
A temporary redacted stderr-category diagnostic on diagnostic deployment
`a754ba1b-f1f3-433c-a9d3-20f1f6cb78c9` observed YouTube
`flags=not_a_bot,sign_in,cookies`; the logging was removed before commit
`5bc7d3b`. In a local `python:3.12` container with `yt-dlp 2026.12.12` +
`yt-dlp-ejs` + Deno, the public YouTube `--skip-download` probe succeeded from
the local network, so the Railway failure is an egress/bot-check limitation,
not a missing JS runtime. No bypass was attempted. Threads extraction is not
claimed to work from Railway; final browser/Photos/Files saves remain
unverified and these are point-in-time best-effort results.

## Update — 22 December 2026 (root cause fixed)

The Railway extraction failures were traced to hostname resolution for dual-stack sites. `_validated_public_host()` validated every A/AAAA answer as public, then returned `sorted(ips)[0]`. On Railway DNS returned both families for Facebook/Instagram and lexicographic sorting selected IPv6; the container network has no IPv6 route, so `LocalEgressProxy` failed at `connect` with `OSError errno=101` (`ENETUNREACH`). yt-dlp reported the connection as closed without response, which surfaced as HTTP 422 `extraction_failed`. Local DNS returned only IPv4, which is why local probes succeeded. Temporary URL-redacted diagnostics (commit `72a6873`) observed `egress_proxy_error stage=connect host=www.instagram.com exc=OSError errno=101`; they were removed in the fix commit.

Commit `b87295e` changes host selection to prefer validated IPv4 answers when both families exist (IPv6 is still validated and used for IPv6-only hosts; any non-global/multicast answer still rejects the host), removes temporary diagnostics, and adds a dual-stack regression test (`205` Python tests). It was pushed to `main`; Railway deployment `0cddd7e7-a293-473d-b570-ccfedd8babf8` observed `SUCCESS`.

Live verification on the deployment (22 December 2026):

| Supplied link | `/api/resolve` | `/api/file` | Shortcut API |
| --- | --- | --- | --- |
| `https://www.facebook.com/share/v/1CdQAXvWpV/?mibextid=wwXIfr` | HTTP 200, `media`/`facebook`, 11 formats (`hd`/`sd` MP4, merged video+audio, M4A), duration 91 s | `format_id:"hd"` returned HTTP 200, 10,123,669 bytes, `video/mp4`, `ftypisom` MP4; 7.6 s | Async `POST /api/shortcut/download` (`resolution:"best"`, `format:"auto"`) reached `ready` (`format_id:"hd"`, `save_to:"photos"`, `verification:"file_staged_unverified_save"`), served 10,123,669 bytes once, reuse returned 410 |
| `https://www.instagram.com/reel/DhFz9iDTOdu/?dmpr=YmJvbTl1bHMxc3R2` | HTTP 200, `media`/`instagram`, title “Video by javascriptmastery”, uploader “JavaScript Mastery”, formats 1–3 plus merged 1080×1920/720×1280/540×960/360×640 and M4A audio, `ffmpeg:true` | `format_id:"3"` returned HTTP 200, 3,049,295 bytes, `video/mp4`, `ftypisom` MP4; 6.3 s | Not run |

These are point-in-time server/API verification results, not guaranteed platform coverage. The downloaded files were inspected for MP4 `ftypisom` headers and removed; `verify_local_file` validated the extracted streams server-side. The final browser or iOS Photos/Files save remains unverified by ShareSave.

Re-probes after the fix on 22 December 2026: the previously supplied Instagram link `https://www.instagram.com/reel/DhM-dSls9z2/?fqnt=NnQ4Nm02Y2ZpNzcz` now returns HTTP 200 `media` (8 choices, no download tested), and `https://www.facebook.com/share/v/1F81jU6vXQ/?mibextid=wwXIfr` returns HTTP 200 `media` (11 choices, no download tested). The previously supplied Facebook `https://www.facebook.com/share/r/1AAvSd9UC1/?mibextid=wwXIfr` returns HTTP 422 `unsupported_source` on Railway, while local yt-dlp 2025.10.14 still extracts metadata; that link-variant/deployment difference remains open. Also on 22 December the operator reported that a Facebook download through the published Shortcut works; the exact URL, device, job/status response and final Photos/Files save were not captured, so that remains operator-reported evidence.

## Update — 22 December 2026 (supplied Facebook share links resolve and download directly)

A second, unrelated failure affected the later supplied link `https://www.facebook.com/share/v/14y6gXbpA8k/?mibextid=wwXIfr`: Railway `/api/resolve` returned HTTP 422, while the canonical video URL `https://www.facebook.com/reel/1920243332722183/` (or the resolved post URL) resolved and downloaded. Temporary URL-redacted diagnostics (commits `c78adf0`, `201da7c`, `ea9a6ab`) showed that Railway's yt-dlp 2026.12.12 followed the share shortlink to `www.facebook.com/login?[next,rdid]` and ultimately raised `ERROR: Unsupported URL`. Local yt-dlp 2025.10.14 followed the same link to a public post page, so the behavior differs by deployed extractor version and datacenter egress. The temporary verbose diagnostics also briefly made `resolver.error_for_stderr()` misclassify the failure as `auth_required` because verbose output text mentioned `--no-cookies`; this was removed with the diagnostics.

Without cookies, login, private sessions or any auth bypass, a public mobile share page (`https://www.facebook.com/share/v/<code>/` or `/share/r/<code>/`) still returns HTTP 200 HTML with `og:url` and `canonical` metadata pointing at the public post/video/reel. Commits `a7ab6dd` and `fb910fd` add a bounded, SSRF-safe fallback:

- Applies only to HTTPS `facebook.com`/`*.facebook.com` `/share/v/<code>/` and `/share/r/<code>/` URLs on the normal form (no credentials, custom port or fragment).
- Reuses the existing `LocalEgressProxy` (validated public DNS/IP, HTTPS CONNECT port 443 only, shared traffic budget) with a mobile Safari user agent; redirects are limited to three same-site Facebook HTTPS hops and stop at `/login` or `/checkpoint`; response HTML is capped at 128 KiB with identity encoding and HTML content type.
- Accepts only same-site HTTPS canonical/`og:url` targets that point at a Facebook `posts`/`videos`/`reel`/`watch`/`video.php`/`permalink.php`/`story.php` page (no length/control-character/scheme/host/credential/port/fragment violations). It then re-runs the extractor once on that URL during metadata, and once for `/api/file` downloads (clearing leftover files from the failed attempt) using the exact requested format selector.
- If no safe canonical URL exists, the original extractor error is reported honestly (`unsupported_source` for the invalid links probed); no login/auth wall is bypassed and no fake metadata is produced. Temporary diagnostics were removed in `a7ab6dd`.

Verification (22 December 2026): `PYTHONPYCACHEPREFIX=/private/tmp/sharesave-pycache sh deploy/release-check.sh` passed outside the sandbox with `213` Python tests (8 new Facebook share-link metadata/download/redirect tests) and `30` Node tests plus syntax checks and `git diff --check`. Code commit `fb910fd` deployed as Railway deployment `195bc14e-7166-4665-9efe-0717cbc0efde`, observed `SUCCESS`. Live checks:

| Supplied link | `/api/resolve` | `/api/file` |
| --- | --- | --- |
| `https://www.facebook.com/share/v/14y6gXbpA8k/?mibextid=wwXIfr` | HTTP 200, `media`/`facebook`, title “Tired of you guys fr fr” (Mathew Abah Onoja), 8 formats including `hd`/`sd` MP4 and merged video+audio | `format_id:"hd"` returned HTTP 200, 9,026,204 bytes `video/mp4` (`ftypisom` MP4) in 17.2 s; SHA-256 `83220b5c5de02d5580331d19445236d4ded644f30f54b8ce4d1b70ff04f32ba6`, identical to the earlier canonical `/reel/1920243332722183/` workaround download |
| `https://www.facebook.com/share/r/1AAvSd9UC1/?mibextid=wwXIfr` | HTTP 200, `media`/`facebook`, title “HE IS HERE IN GOMBE” (Samuel Gideon), 11 formats | `format_id:"sd"` returned HTTP 200, 3,527,098 bytes `video/mp4` (`ftypisom` MP4) in 15.2 s |

Negative live checks on the same deployment: an invalid share code `https://www.facebook.com/share/v/1NotARealCode00/` and `https://example.com/` both returned HTTP 422 `unsupported_source`, confirming the fallback does not fabricate media or misclassify errors. Temporary live files were deleted after header/hash inspection. These are server/API-level checks; the final browser or iOS Photos/Files save remains unverified. The older `/share/r/1AAvSd9UC1/` 422 result above is superseded by this fix and retained only as dated history.

## Scope and result (21–22 December 2026 investigation)

The published 61-action iPhone Shortcut submits a shared URL to `POST /api/shortcut/download`, polls `GET /api/shortcut/job/{id}`, and only fetches a staged file after the server reports `ready`. Railway request observations on 20 December show real Shortcut submissions returning HTTP 202, three later jobs reaching HTTP 200 file fetches, and one job polling to HTTP 422 with no file fetch. This proves the API handoff works for some sources; it does not identify the URL in that failed job or verify a final Photos/Files save.

The operator supplied these two failing public page links for diagnosis on 21 December. Their permission to save the media and the exact on-device Shortcut error text have not been confirmed. **No media file was downloaded in the 21 December investigation.**

| URL | Railway private-test `/api/resolve` (21 December) | Local bounded extractor through `LocalEgressProxy` (21 December) | Conclusion at that time |
| --- | --- | --- | --- |
| `https://www.facebook.com/share/r/1AAvSd9UC1/?mibextid=wwXIfr` | HTTP 422 `extraction_failed`; removing `?mibextid=wwXIfr` gave the same result | yt-dlp 2025.10.14 returned metadata; ShareSave normalized three media choices | Recognized and extractable locally, but extraction failed on Railway. The cause was later identified on 22 December as unreachable IPv6 answer selection; after the fix Railway still returns 422 `unsupported_source` for this `/share/r/` URL. URL query cleanup alone did not fix it. |
| `https://www.instagram.com/reel/DhM-dSls9z2/?fqnt=NnQ4Nm02Y2ZpNzcz` | HTTP 422 `extraction_failed`; removing the query gave the same result | `auth_required`: source requires authentication, a private session, or cookies | No verified anonymous extraction path on 21 December. After the 22 December IPv6 fix, Railway `/api/resolve` returns HTTP 200 `media` for this link (8 choices); no download was tested for it. Do not add cookie or private-session workarounds. |

All Railway probes in the original table were against `https://sharesave-production.up.railway.app` on 21 December 2026. The `/api/resolve` probes confirm metadata behavior only; they do not run the entire Shortcut job. The local probes used the project's bounded HTTPS-only extractor, with no login, cookies, browser profile, or file download. The broad `extraction_failed` code hid the upstream yt-dlp diagnostic at that time; temporary URL-redacted diagnostics on 22 December established the IPv6 connect failure and were then removed.

## Architecture and next implementation steps

1. **Obtain the on-device failure text and permission confirmation.** Run the published Shortcut with an operator-owned public Facebook reel and Instagram reel. Record the HTTP job state/error shown by Shortcuts and whether a save action was ever reached. Do not claim a Photos/Files save from the server response.
2. **Make failures actionable without leaking source data.** If the Shortcut currently displays only a generic failure, revise its *failed* and *timeout* branches to show the API's structured `error.message` and `error.code`; do not treat a 202 pending response or 422 failed job as a save. This requires editing and republishing the iCloud Shortcut from an authorized Apple account and testing it on an iPhone. The server should keep URL-free logs. A bounded, redacted extractor reason category could be added to operator-only diagnostics after reviewing the privacy and log policy.
3. **Re-check deployment extractor differences without leaking source URLs.** The 22 December canonical-metadata fallback (`fb910fd`) resolved and downloaded both supplied share links, including the older `/share/r/` variant. Deployment yt-dlp is 2026.12.12 (Railway) versus local 2025.10.14; continue to test any extractor change through `/api/resolve`, actual staged transfer, file validation, Shortcut polling and a physical iPhone save. Server/API success for specific links is not platform coverage.
4. **Design an owner-authorized Meta adapter only after API access is established.** Confirm which account-owned media types and `source`/`media_url` fields the current Meta APIs actually permit for the app's approved scopes; obtain app review, consent and test account assets as required. Bind returned media to the authorized owner, keep tokens out of Shortcut URLs/logs, use short-lived server-side credentials, and pass media through the existing size, HTTPS egress, content validation and honest save-state pipeline. Do not promise arbitrary public Facebook/Instagram post downloads from Graph API. Meta's [Facebook Video reference](https://developers.facebook.com/docs/graph-api/reference/video) describes token/permission requirements for video access; the [Instagram API changelog](https://developers.facebook.com/docs/instagram/platform/instagram-api/changelog/) describes Instagram Login permissions. Recheck both when implementing because platform capabilities change.
5. **Keep support labels evidence-based.** Facebook and Instagram extraction remain yt-dlp best-effort: specific supplied links were live-verified for metadata and byte transfer on 22 December 2026, including Facebook share shortlinks via public canonical metadata; extraction depends on URL form, network egress and extractor updates. Never claim guaranteed platform coverage or a verified final Photos/Files save from a server staging response. The Shortcut should show a clear failure and offer a manual retry only for genuinely transient errors.

## Validation for this documentation update

The 21–22 December history above records dated results. For the 22 December Facebook share-link fallback, `PYTHONPYCACHEPREFIX=/private/tmp/sharesave-pycache sh deploy/release-check.sh` passed outside the sandbox (`30` Node tests, `213` Python tests, syntax checks and `git diff --check`). Commits `a7ab6dd` and `fb910fd` were pushed; deployment `195bc14e-7166-4665-9efe-0717cbc0efde` observed `SUCCESS`. Live `/api/resolve` and `/api/file` probes with the exact supplied `/share/v/` and `/share/r/` URLs returned HTTP 200 MP4s (9,026,204 and 3,527,098 bytes), matching the canonical workaround's SHA-256 for the `/share/v/` video; invalid share/example links returned honest 422 `unsupported_source`. Temporary downloaded files were removed after inspection; no final Photos/Files save was verified. For the 22 December dual-stack DNS fix, `PYTHONPYCACHEPREFIX=/private/tmp/sharesave-pycache sh deploy/release-check.sh` passed outside the sandbox (`30` Node tests, `205` Python tests, syntax checks and `git diff --check`); the sandbox blocks loopback socket binds used by extractor/ASGI tests. Commit `b87295e` was pushed and Railway deployment `0cddd7e7-a293-473d-b570-ccfedd8babf8` observed `SUCCESS`. Live `/api/resolve` and `/api/file` probes recorded above verified both supplied links; an async Shortcut job for the Facebook link reached `ready`, served the staged file once, and returned 410 on reuse. Temporary downloaded files were removed after header inspection. No production Shortcut was mutated and no final Photos/Files save was verified. Earlier docs commit `d6cfe25` deployed as `33cda582-44d3-4dae-b963-660b55192646` (`SUCCESS`); its non-quota live checks (`/healthz`, `/api/ios/config`, `/ios`, `/`, `/theme.js`, `/sw.js`, `/api/ops/metrics`) passed with the expected statuses, headers, theme assets and disabled metrics endpoint.
