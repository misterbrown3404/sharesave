# Native companion architecture (future work)

Updated 18 December 2026. **Status: design document only — no native iOS or Android app is implemented in this repository.** The web PWA and the Apple Shortcuts API remain the current clients. This document records the architecture and shared backend contract so a future native companion can add reliable background downloads, system Share Sheet integration, and platform notifications without changing the web app's honest transfer semantics.

## Product boundaries that carry over

- Authorized, public HTTPS files and media only. No login/cookie/browser-profile access, no DRM bypass, no private content, and no platform coverage claims beyond observed extraction results (`docs/PLATFORM_EVALUATION.md`).
- The server stages/validates files (32 MiB maximum) and serves short-lived, single-use links. Extracted media is still downloaded to a private temp directory, validated, streamed, and deleted. Do not add object storage, a queue, or a second database without a validated requirement and approval.
- The client distinguishes **server processing/staging**, **transferring bytes**, and **handing/saving on the device**. Server staging progress is not file-transfer progress. Unknown sizes use indeterminate progress, never invented percentages. Speed/ETA are shown only from real sampled bytes.
- "Saved to Photos" or "Saved to Files" may be shown by a native client only after the platform save API reports success on that device. The server keeps reporting `verification: "file_staged_unverified_save"` and must not claim an OS save. Browser handoff stays unconfirmed.
- Auto Download is on by default for explicitly shared links and user-pasted links, and can be disabled in Settings. Multiple attachments still require a choice; media format preferences only choose among listed formats and never transcode server-side (unless FFmpeg is actually available and a listed merged choice is selected).
- No clipboard polling, no overlay windows, no status-bar modification, no accessibility-service scraping, no collection of unrelated shared text, and no fake success states.
- Keep the forest/lime editorial identity and accessible labels/status language. Native screens may use platform navigation/components, but status colors map to the same semantic tones (queued neutral, active lime/brand, processing/retry amber, success green, failure red, cancelled muted gray).

## Shared lifecycle and state mapping

The web client's canonical states (`web/download-core.js`) are reused by native clients:

| Canonical state | Meaning | Native presentation |
| --- | --- | --- |
| `queued` | Waiting for a slot, Wi-Fi, network, or retry timer | Neutral queued row/notification; no progress percentage |
| `resolving` | Server/app resolving source URL | Indeterminate activity; "Checking source" |
| `validating` | Server/app validating media metadata/options | Indeterminate activity |
| `processing` | Server extracting/validating the file (staging) | Indeterminate, or real staging bytes when `/api/shortcut/job/{id}` supplies them; label "Processing on server" |
| `ready` | One file is ready for transfer; auto-start is off, waiting for Wi-Fi, or a choice is needed | Actionable `Download` button or attachment/format chooser |
| `downloading` | Receiving file bytes from server | Determinate progress from real received bytes when size is known; indeterminate otherwise; show speed/ETA only from samples |
| `saving` | Handing bytes to Photos/Files or another storage API | Indeterminate "Saving"; no duplicate download start |
| `transfer_complete` | Bytes handed to browser/OS or client write callback finished without independent verification | Honest handoff/unverified label; never "Saved successfully" for web browser handoff |
| `saved` | Platform save API confirmed the write (native client only) | Green confirmation; history can mark verified locally |
| `failed` | Structured or network failure | Red error with retry when allowed; automatic retry only for retryable network codes |
| `cancelled` | User cancelled before handoff/save | Muted state; partial bytes are not resumed unless the server later supports ranges |

Server staging progress (`phase`, `staged_bytes`, `total_bytes`) drives only the `processing` label. Once the ready payload is returned and the client starts its own GET, transfer progress comes only from bytes the client has received.

## Shared backend API contract

### Implemented today (usable by a future native client)

| Endpoint | Contract |
| --- | --- |
| `POST /api/resolve` | `{url}` → `{kind:"file",...}`, `{kind:"choices",source,options:[...]}`, or `{kind:"media",platform,platform_label,title,uploader,duration,formats:[...],selected,ffmpeg,limit_bytes}`. Same SSRF/TLS/content/redirect validation as the web app. |
| `POST /api/file` | `{url, format_id?, expected_name?, expected_mime?, expected_size?}` → validated file stream with `Content-Length`, `X-ShareSave-Name`, `X-ShareSave-Mime`, `no-store`, `nosniff`. No Range/resume support. 32 MiB limit. |
| `POST /api/shortcut/download` | `{url, format_id?, prefer?, resolution?, format?, async?, idempotency_key?}`. Sync returns ready JSON; `async:true` returns HTTP 202 with `status_url` and `poll_after_ms`. See fields below. Existing KMP/Shortcuts clients remain compatible because all new request fields are optional. |
| `GET /api/shortcut/job/{job_id}` | Peer-bound status: `pending`/`processing` with `progress:{phase,staged_bytes,total_bytes}`, `ready` (full ready JSON), `failed` (original error status + structured error), or `410` when expired/delivered. |
| `GET /api/shortcut/file/{token}/{filename}` | Single-use, peer-bound, expiring download link; serves bytes with attachment headers and deletes staging after response. A second request returns `410 link_expired`. |
| `GET /api/ios/config` | Operator config and capabilities: `configured`, `shortcut_url`, `recommended_mode` (`async`), `poll_after_ms`, `max_poll_attempts`, `prefer_options`, `resolution_options`, `format_options`, `format_id_supported`, `idempotency_key_supported`, `staging_progress_supported`, `response_fields`, TTL and size limits. |

Ready payload fields: `ok`, `status` (`ready`), `job_id`, `filename`, `mime_type`, `size`, `download_url`, `expires_at`, `expires_in`, `save_to` (`photos` for validated image/video MIME, otherwise `files`), `kind`, `source`, `platform_label`, `title`, `format_id`, `status_url`, `limit_bytes`, `verification: "file_staged_unverified_save"`, and `note`. Error shape: `{ok:false,status,error:{code,message},job_id?}` with `Retry-After` where applicable. Pending progress shape: `{phase:"waiting"|"staging", staged_bytes, total_bytes}` where bytes are integers or `null` when total is unknown.

Options:

- `resolution`: `best` (default), `1080`, `720`, `480` (caps selecting the best listed video at or below the cap, falling back honestly to the smallest listed video), `compact` (smallest listed file/video), `audio` (listed audio-only format when present; otherwise falls back honestly).
- `format`: `auto` (default), `mp4`, `webm`, `m4a`, `mp3`, `ogg`, `oga`, `mov`, `wav`, `flac`. Prefers a listed format with that container; falls back to a listed choice when unavailable. No transcoding is implied.
- `format_id` remains supported for a previously inspected media choice (exact valid `format_id` wins when listed).
- `idempotency_key` (1–64 URL-safe characters) makes repeated submissions for the same client identity return the same active job: polling for `processing`, ready reuse after staging completes, and reuse of a ready job's `download_url` until delivered/expired/failed. A failed job clears the key so retry can create a new job. Keys are scoped to the client identity and stored only as an active-job lookup (not exposed in responses). Retry with a new key or after failure is allowed; no idempotency key means duplicate submissions can create separate jobs (client should still suppress duplicates locally).
- `async: true` is recommended for native clients; `poll_after_ms` is 2000 and `poll_after_ms * max_poll_attempts` bounds the polling window. Timeout/network loss without a ready response should be retried with the same `idempotency_key`, not restarted blindly.
- Links expire after `SHARESAVE_SHORTCUT_TTL` (60–3600 s, default 600). Native clients should treat expiry as a re-request condition, not transfer failure after bytes started. Staged bytes count against the existing hourly quotas (128 MiB per identity / 1 GiB global) and are deleted on download, failure, expiry, or startup recovery.

### Proposed native extensions (not implemented; require approval and tests)

Keep the same job/link model and storage limits; do not add paid infrastructure.

1. **Dedicated native job facade or documented reuse:** optionally add `/api/native/jobs` as a versioned alias over the same SQLite store and staging engine, or keep `/api/shortcut/download` as the stable contract. If a new path is added, `/api/shortcut/*` must remain compatible for existing Shortcuts and tests.
2. **Cancellation endpoint:** `DELETE /api/native/jobs/{job_id}` (peer-bound, no-store) would cancel only queued/processing jobs: remove staged temp dir, mark `cancelled`, release any unreported worker resources, and return idempotent success for already-terminal jobs. It must never cancel `delivering` after the file response has started. Today only client-side `AbortController` cancellation exists in the browser; the Shortcut jobs have no remote cancel endpoint.
3. **Transfer progress accounting:** staging progress already exists in status responses. Byte-transfer progress for native clients should come from URLSession/OkHttp callbacks on the single-use link, not from the server status endpoint; do not poll job status during byte download.
4. **Native identity/auth (design gate):** `/api/shortcut/*` currently relies on IP-based quota identity (trusted proxy/edge header). Mobile carrier NAT and shared networks make per-IP identity coarse. A future native contract may introduce an app-scoped opaque install token/device registration with rotation/revocation, but only after abuse/threat review. Do not add accounts, third-party auth services, or new storage casually.
5. **Range/resume:** not supported. Adding `Range`/partial-resume support would require byte-range validation, quota accounting changes, and staged-file semantics; until then native clients restart from the beginning and must say partial data is not resumed.

## iOS companion (future)

### Components and flow

1. **Share Extension** (`NSExtensionPointIdentifier` `com.apple.share-services`): activation rule accepts URLs and optionally plain text containing a URL; enable only URL/text types. In `NSExtensionItem.attachments`, load `public.url` first, then fall back to `public.plain-text`/`public.text` and extract the first `https://` URL. Never read the general pasteboard; never upload unrelated text. Validate the URL scheme server-side and client-side.
2. **Handoff to main app / background transfer:** the Share Extension should hand off URL plus trigger metadata (shared timestamp, optional resolution/format preferences, idempotency key) via an App Group container or custom URL scheme and finish quickly. Do not run long downloads inside the Share Extension. The main app creates the job and owns `URLSession` background tasks (`URLSessionConfiguration.background(withIdentifier:)`) with `isDiscretionary = false` when the user explicitly starts/auto-starts a download. Reconnect/relaunch from `handleEventsForBackgroundURLSession`; reconcile pending jobs on launch.
3. **Server preflight:** call `POST /api/shortcut/download` with `async: true`, `url`, optional `resolution`/`format`/`format_id`, and `idempotency_key` generated before the POST and persisted with the job. Poll `status_url` at `poll_after_ms` (allow config fetch cache), showing server staging progress separately. On ready, schedule a background `URLSessionDownloadTask` for `download_url`. Persist the job before starting any network task so crashes/relaunches can reconcile.
4. **Foreground UI:** reuse the same lifecycle labels/tones. If Auto Download is enabled and a single ready file exists, start automatically; if disabled, show a `Download` action; for `choices`, require attachment selection; for media, show the listed format picker with the configured default and optional change for manual runs. Keep duplicate detection local and send the same idempotency key on retries.
5. **ActivityKit / WidgetKit / Live Activity:** Live Activities (iOS 16.1+) and Dynamic Island presentations (iPhone 14 Pro and later; unsupported on older devices and iPad) are available **only from the native app via ActivityKit**, never from Shortcuts. A future native app can present the job using ActivityKit:
   - **Compact leading/trailing:** real state icon + real percentage only when knowable; otherwise indeterminate symbol (no fabricated number).
   - **Minimal:** state glyph (active/processing/complete/failed).
   - **Expanded:** filename, "Processing on server" or "Downloading", true byte-based progress bar, speed/ETA only from samples, and cancel/retry deep link where supported.
   - **Lock screen / Dynamic Island expanded:** same state, plus source label; end with success only after Photos/Files save callback, or failed/cancelled with honest copy.
   - **WidgetKit:** optional home/lock-screen widgets showing active count or recent unverified/confirmed local history; refresh through timelines/app intents, not continuous polling.
   - ActivityKit content state updates must be driven by real `URLSession` progress/completion/error callbacks and must not animate fake progress. Respect Reduce Motion/Low Power Mode and end activities promptly.
6. **Saving:** inspect `save_to` and validated MIME. For photos, use PhotoKit `PHPhotoLibrary.performChanges` with `PHAssetCreationRequest` (add-only authorization is enough where available; request the narrowest authorization that works). For files, present `UIDocumentPickerViewController(forExporting:)` or save into the app's Documents/ShareSave folder exposed via Files (`UIFileSharingEnabled`/`LSSupportsOpeningDocumentsInPlace` only if intended). Show "Saved to Photos/Files" only after the completion handler succeeds; a `transfer_complete` without callback remains unverified. History stores filename/size/MIME/date/state/trigger/handoff/verified locally (SwiftData/Core Data/UserDefaults as appropriate); source URLs are not stored by default, and history is local evidence, not a server record.
7. **Notifications:** use `UNUserNotificationCenter`; request authorization only when the user enables notifications in Settings (never on launch). Use provisional authorization only if product decides it is acceptable; otherwise standard alert/sound permission. Notify on user-visible completion/failure only after the local transfer/save callback (or honest failure), include filename and state, and do not spam for each retry. Deep-link to the job detail.
8. **Permissions, signing and distribution:** entitlements include App Group (shared job queue/config/history), Background Modes `fetch`/`processing` only as needed for `URLSession` background completion, and PhotoKit usage strings (`NSPhotoLibraryAddUsageDescription`; read usage only if needed). Keychain for any future install token; never embed secrets. Local development with a personal team, TestFlight for private testers, App Store review for public distribution; privacy manifest/nutrition label matching local-only history, no tracking, no URL retention. ATS defaults (HTTPS only); no arbitrary cleartext exceptions.

### iOS user-visible states and copy

- Share accepted → "Checking source" (`resolving`/`validating`), then "Processing on server" (`processing`, staging bytes if supplied).
- Ready + Auto Download on → "Downloading [filename]" from real received bytes; if size unknown, indeterminate.
- Ready + Auto Download off → file/format row with manual Download button; no notification claiming download started.
- Saving → "Saving to Photos/Files"; success only after PhotoKit/UIDocumentPicker completion.
- Network interruption → honest failure/queued-with-waiting-for-network behavior; auto-retry only retryable network/staging errors; restart from zero; notify only after final outcome.
- Expired/reused link → request a new job; copy explains that temporary links expire and cannot be reused.
- Background URLSession completion while app is suspended → install finished file to a temporary location, then save/notify; if app cannot complete save until user opens it (e.g. picker required), show a local notification "Tap to finish saving" rather than claiming saved.

## Android companion (future)

### Components and flow

1. **Share Intent receiver:** Activity with `ACTION_SEND` `text/plain` receiving `Intent.EXTRA_TEXT` and optional `EXTRA_SUBJECT`/`EXTRA_TITLE`; also `ACTION_SEND_MULTIPLE` only if later designed. Extract the first `https://` URL from shared text (ignore unrelated text), validate scheme/userinfo/port client-side, and start the job. Add App Links only if web handoff to the app is needed, with `android:autoVerify` and hosted asset links. Do not use an AccessibilityService or overlay.
2. **Session/job engine:** local Room (or DataStore) job store with lifecycle states matching the shared model; foreground UI (Compose/View-based) with persistent status row/notification; local duplicate detection and idempotency key persisted before POST.
3. **Background transfers:** choose deliberately:
   - **System `DownloadManager`:** simple system-managed queue and completion notification; limited custom progress/retry/cancel UX, no custom headers beyond request, no UIDocumentPicker semantics; good fallback for manual direct-file saves to `MediaStore`/`Downloads`.
   - **Foreground service + OkHttp (or WorkManager with foreground expedited work where appropriate):** supports app-owned progress, cancel, retry, notification actions, and saving via MediaStore/SAF. Requires `POST_NOTIFICATIONS` (Android 13+), `FOREGROUND_SERVICE` and a declared foreground service type (e.g. `dataSync`) with its Play policy and Android version constraints. On Android 14+ start foreground service from an allowed user-visible context/share flow and show the required notification. Do not assume background execution is unrestricted; explain OS battery optimizations honestly.
   - No server Range support today: pause/resume cannot resume partial bytes. A "pause" control may only stop scheduling new jobs; an active transfer can be cancelled (discard partial bytes) and retried from zero, or omitted rather than faked. If Range is added later, validate ETag/length/range semantics server-side.
4. **Progress notifications:** use NotificationManager with a low-importance progress channel and a separate completion/failure channel; set progress only from actual received bytes/size; use `setProgress(0, 0, true)` for indeterminate; show speed/ETA only from samples; update throttled; cancel/retry notifications use PendingIntent broadcasts trampolines or WorkManager actions. Never modify the status bar or draw overlays; notifications are the OS-approved surface. Keep foreground service notification visible while a transfer runs and stop it on terminal states. Respect notification permission denial by keeping in-app progress usable and not claiming notifications were delivered.
5. **Saving and storage:** scoped storage only. For images/video into shared collections use `MediaStore` with `IS_PENDING` while writing and clear on success; for arbitrary documents use Storage Access Framework (`ACTION_CREATE_DOCUMENT`) or app-specific external storage/Files-like location. Do not request `MANAGE_EXTERNAL_STORAGE` or legacy storage permissions for this use case. Save callback/`ContentResolver` completion defines `saved`; if using `DownloadManager`/system picker, treat handoff honestly. Store local history metadata (filename/size/MIME/date/state/trigger/handoff/verified) only; no URL history by default.
6. **Permissions/signing/distribution:** `INTERNET`, `POST_NOTIFICATIONS` (Android 13+), foreground-service permissions/types as required by target SDK; request notification permission when user enables notifications, not at app start. Sign release builds with an operator-held keystore, use Play App Signing for Play distribution or direct APK for private testing; keep target SDK current; privacy policy/data safety declaring local history and no tracking. No VPN service, accessibility service, overlay permission, or background clipboard reading.
7. **Web/PWA share target relationship:** the Android PWA share target stays `GET /share?url=&text=&title=` for browser-installed users; the native companion receives the native Share Intent. Both feed the same URL extraction and lifecycle behavior; neither creates a second backend architecture.

## Test strategy for future native work

- Unit tests for URL/text extraction, first-URL selection, duplicate keys, lifecycle transitions, retry classification, notification/permission state mapping, and persistence migrations.
- Contract tests against a fixture-backed local server (same deterministic harness style as the web E2E): idempotenty replay, ready reuse, progress phases, failure/expiry, single-use download, no fake percentages, no success claim before save callbacks.
- Instrumentation/UI tests for Share Sheet/Share Intent, permissions denial/grant, notifications, cancellation/retry, process death/relaunch, background URLSession/download service behavior, Photos/Files and MediaStore/SAF outcomes, reduced motion/dark mode, screen reader labels, and narrow/large-text layouts.
- Physical-device manual tests with real OS versions and networks; network interruption (airplane mode/Wi-Fi↔cellular), large files near 32 MiB, expired links, memory pressure, and battery restrictions. Record results in `TASKS.md` and `CONTINUATION.md`; do not mark a native feature complete until the actual device path is verified.

## Recommended sequence

1. Keep the web/PWA + Shortcuts contract stable and physically validate those paths first.
2. Add `DELETE` cancellation and install-token identity only if native testing demonstrates need; document security review first.
3. Build a thin iOS Share Extension + main-app background URLSession client against the existing API, then add PhotoKit/Files save and local notifications; add ActivityKit/Live Activity after foreground downloads are reliable, using only real state/progress.
4. Build an Android Share Intent + foreground-service client with MediaStore/SAF saving and system notifications; evaluate DownloadManager as a fallback.
5. Extract shared client state/copy rules (possibly from `web/download-core.js` as a spec) so web, iOS, Android and future desktop extensions keep identical lifecycle labels and honesty guarantees.
