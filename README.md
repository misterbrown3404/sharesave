# ShareSave / 0.2

Web-first file downloader starter. No frontend build dependencies; semantic HTML, CSS motion and JavaScript modules. Python FastAPI for a first direct-file transfer path. Working title and forest/lime editorial visual direction.

## Run locally

```sh
python -m venv .venv
# macOS/Linux: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn server:app --host 127.0.0.1 --port 8000 --no-access-log
```
Open http://localhost:8000. Use a permitted direct HTTPS file link with a successful HEAD request and known size up to 32 MiB, or a public `mastodon.social/@user/status-id` post with media. No redirects. Use the same-origin app, not a file:// URL. A browser controls the final save destination. For device testing, deploy behind HTTPS on a private test environment; do not expose this development server publicly.

## What's implemented
- Responsive landing, animated media orbit, reduced-motion support, download inspection/progress/error/receipt, history, settings, privacy and device setup.
- Real direct-file HTTPS HEAD/GET, source DNS/IP validation, pinned TLS connection, blocked redirects, file type/size limits, no server file persistence. The GET path checks up to 512 leading bytes against an explicit signature allowlist before sending a download response.
- Public `mastodon.social` status attachment selection through the documented public API. Each selected attachment is inspected by the direct-file engine before transfer. Private statuses and other instances are unsupported.
- SQLite-backed, process-shared request limits (12 per client identity and 120 global per minute), active limits (2 per identity and 4 global), and hourly file-byte reservations (128 MiB per identity and 1 GiB global). Forwarded client IPs are accepted only from explicitly configured trusted proxy peers. Request-scoped 45-second deadline with bounded DNS workers and a connection watchdog, tighter response headers and upstream length/transfer checks.
- PWA shell, service worker, manifest share target and `/share?url=` ingestion; optional auto-download of shared links.
- iPhone Shortcut manual setup instructions for URL Encode → Text → Open URLs (not a distributed shortcut).

## What is not implemented
Extraction from other social platforms, authenticated/private posts, background transfers, desktop extension, a published iCloud Shortcut, deployment, production observability. The Android share sheet and iOS shortcut still require physical-device tests. The Mastodon adapter uses deterministic API fixtures in tests; live availability and federation behavior have not been validated. No promise of saving silently to Photos. The browser buffers files in memory. Upstream HEAD must be supported. No redirects, private addresses or custom ports. The deadline now spans DNS through the body; a timed-out DNS system call can continue in a bounded background worker until the OS resolver returns. Quotas use `/tmp/sharesave-quota.sqlite3` by default (override with `SHARESAVE_QUOTA_DB`) and are shared only by workers that use the same local file. They fail closed when the store is unavailable. File bytes are reserved from the GET response's declared size before streaming; failed or cancelled downloads still consume that hourly allowance. A lease expires after 120 seconds if a worker dies. Without trusted proxy configuration, quota identity is the socket peer; a reverse proxy can collapse all clients into one bucket. The signature check examines only the first 512 bytes. It verifies common container headers, not the complete format, archive contents, malware status, or every later byte of text. HEAD inspection cannot verify bytes and a mismatch can still fail at GET. An ASGI send-failure test verifies connection and lease cleanup, but mobile browser disconnects still require device validation. The Linux container egress policy and a real permitted-file transfer passed a Docker Desktop smoke test on this Mac; the policy still needs independent review on the target deployment environment. For public hosting, verify network isolation in the target environment, configure and test the trusted proxy, use an appropriate shared store for multiple hosts, add isolated worker pools, full content safety verification, and independent security review. Disable logging of shared URLs at reverse proxies. Do not expose arbitrary URL fetching publicly until these gates are satisfied.

## Proxy client identity

`SHARESAVE_TRUSTED_PROXY_IPS` is empty by default. When a deployment uses a reverse proxy, set it to the proxy's exact socket IP address or a narrowly scoped CIDR. ShareSave accepts exactly one `X-Forwarded-For` IP only when the connecting peer matches that setting; a missing, repeated, chained, or invalid value is rejected. Headers from other peers are ignored. The proxy must **overwrite** any client-supplied `X-Forwarded-For` header with the actual client IP, and direct clients must not be able to connect from the trusted proxy network. Uvicorn proxy-header handling remains disabled. The private Docker trial has no reverse proxy and leaves this setting empty. This behavior is unit-tested, but no production proxy configuration has been validated.

## Private container trial

`docker compose -f deploy/compose.private.yml up --build` builds a Linux container and binds ShareSave to `127.0.0.1:8001` by default, leaving the Python development server on port 8000 free. Set `SHARESAVE_HOST_PORT` to use a different local port. Startup applies `deploy/egress.nft` inside the container network namespace and fails closed if the rules cannot load; the app then runs as an unprivileged user without `NET_ADMIN`. The output rules preserve Docker's own networking rules and allow established replies, Docker's embedded DNS resolver, and new HTTPS connections to public addresses. The `.dockerignore` allowlist limits the build context to runtime inputs.

With Docker Engine or Docker Desktop and Compose, run `./deploy/verify-docker.sh`. It finds Docker Desktop's bundled CLI when `docker` is absent from `PATH`, builds an isolated trial on host port 18080, checks the loaded rules and dropped app capabilities, probes blocked local/private destinations and public HTTPS from the app UID, checks the homepage, downloads the public Python license file through `/api/inspect` and `/api/file`, and tears the trial down. This test passed on Docker Desktop 4.96.0 with Linux/arm64 on 17 December 2026 (13,804 file bytes). It depends on external network access and the current Python repository response. Independent firewall review on the target environment is still needed. This setup does not satisfy the remaining public-release security gates.

## Tests
`python -m unittest discover -s tests -v` (test dependency: `pip install httpx`). Tests use deterministic mocked upstream responses, not live platform claims. `node --check web/app.js` and `node --check web/sw.js` check syntax.

## API and source limits

`POST /api/inspect` and `POST /api/file` accept a direct public HTTPS URL. `POST /api/mastodon` accepts only a public `mastodon.social/@user/id` status URL and returns real attachment URLs from the public status API. The user selects an attachment and the app calls `/api/inspect` on it. Automatic download of a shared social post is intentionally disabled because a post can contain multiple attachments. The user must have permission to save the media.

Allowed file headers are listed in `content.py`: common JPEG, PNG, GIF, WebP, BMP, TIFF, AVIF, HEIC, MP3, MP4/M4A, WebM, WAV, Ogg, FLAC, PDF, ZIP, GZIP, RAR and TAR containers, plus UTF-8 plain text, CSV and JSON. Unknown media MIME values are rejected. `application/octet-stream` is accepted only when a known signature is found. Executable and active-web filename extensions are rejected. ZIP-based Office MIME values receive only a ZIP header check; their internal document structure is not validated. These restrictions can reject unusual but legitimate files.

Reference: [Mastodon status API](https://docs.joinmastodon.org/methods/statuses/), [Chrome Web Share Target](https://developer.chrome.com/docs/capabilities/web-apis/web-share-target/), [Apple Shortcuts share actions](https://support.apple.com/en-gb/guide/shortcuts/apdaf74d75a5/9.0/ios/26).

## Codex handoff
Open this folder in Codex, read AGENTS.md, and continue from TASKS.md and CONTINUATION.md. Preserve the visual system and honest feature labels; no mock downloads in production.
