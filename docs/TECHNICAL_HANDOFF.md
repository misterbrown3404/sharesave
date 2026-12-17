# ShareSave technical architecture and handoff

Updated 17 December 2026. This document is for the next engineer or AI agent. **ShareSave is a working private-test prototype, not approved for public deployment.** Start by reading `AGENTS.md`, `README.md`, and `TASKS.md`. The project rules there take precedence over this handoff.

## Product boundary

ShareSave is a web-first downloader for files the user is allowed to save. It currently handles public direct HTTPS files and attachments returned by the public API for a `mastodon.social` status. It does not bypass authentication or DRM, download private posts, inspect the clipboard automatically, save silently to Photos, or claim that a browser handoff completed a device save. Do not add a platform name to the UI until its adapter, permission basis, and live test are documented.

## Stack and directory map

| Path | Responsibility |
| --- | --- |
| `server.py` | FastAPI routes, URL validation, pinned HTTPS client, deadlines, direct-file streaming, Mastodon lookup, response headers |
| `quotas.py` | Transactional SQLite request, active-operation, and hourly byte limits; one shared local DB per host |
| `content.py` | Explicit MIME list, blocked filename extensions, first-512-byte signature checks, incremental UTF-8/NUL and active-markup text-stream verification |
| `identity.py` | Quota identity from socket peer, or a single proxy-overwritten `X-Forwarded-For` IP from a configured trusted peer |
| `web/index.html`, `web/style.css`, `web/app.js` | Semantic single-page UI, forest/lime visual system, motion and reduced-motion behavior, fetch and browser handoff |
| `web/manifest.json`, `web/sw.js` | Installable PWA shell and Android GET share target |
| `deploy/` | Private Docker trial: Caddy 2.11 TLS proxy (`Caddyfile`), startup nftables egress rules, probe client (`probe_client.py`), Linux smoke test |
| `tests/` | Unit and ASGI tests; mocked upstream fixtures unless a Docker smoke test says otherwise |

There are no frontend build dependencies. Python dependencies are in `requirements.txt`. Keep this modular stack unless a source requirement justifies a change, and record that rationale.

## Runtime flow

```text
Paste or Android share / iOS Shortcut open
  -> web/app.js parses a URL (no background clipboard read)
  -> HTTPS terminates at Caddy (trial: sharesave.test:8443 inside, 127.0.0.1:18443 on host)
     Caddy overwrites X-Forwarded-For with the observed client IP
  -> app trusts only the proxy peer 172.28.0.3 and derives quota identity from that header
  -> POST /api/inspect {url} OR POST /api/mastodon {url}
  -> user sees real file metadata or selects a returned attachment
  -> POST /api/file {url}
  -> upstream bytes -> browser fetch buffer -> object URL -> anchor click
  -> UI says "Handed to browser"; browser/device decides final save
```

`/api/inspect` performs an upstream HEAD. `/api/file` performs a separate GET; source metadata can change between the calls. Both require a public HTTPS host, port 443, no credentials/redirects, global DNS answers, an allowed MIME, a known length at most 32 MiB, and identity transfer encoding. The selected IP is pinned for TLS with hostname verification. The 45-second request deadline starts before DNS; a bounded resolver thread may continue after caller timeout. GET reads and verifies up to 512 bytes **before** sending download headers, reserves the declared byte allowance, then streams the prefix and remaining bytes. For text types (`text/plain`, `text/csv`, `application/json`), UTF-8/NUL validation continues across every later chunk and active web markup markers (`<!doctype html`, `<html`, `<script`, `<svg`, `<?xml`, case-insensitive) are rejected anywhere in the stream; JSON additionally must parse as RFC 8259 syntax across the whole stream under a 256-level nesting cap and a 1,024-character number-token cap (a complete JSON document contained in the prefix is validated before headers; later syntax failures abort), and CSV must be comma-delimited with RFC 4180-style quoting, LF or CRLF endings, an optional leading UTF-8 BOM and consistent field counts (a complete CSV document in the prefix is finalized before headers; later structural failures abort). The verifier carries the final 13 bytes across chunk boundaries and the last four bytes are held until final UTF-8 validation so a truncated trailing sequence aborts before those bytes are sent. A validation failure or network failure after headers is a broken transfer, not a successful save.

`/api/file` also accepts optional `expected_name`, `expected_mime`, and `expected_size` from the prior inspection. If any provided value differs from the GET metadata, the server returns HTTP 409 before reading the prefix or streaming and closes the upstream connection. API callers may omit the fields, in which case the validated GET is authoritative. `web/app.js` always sends them, adopts accepted GET values (sent via `Content-Length`, `Content-Disposition`, `X-ShareSave-Name` (percent-encoded) and `X-ShareSave-Mime`) for display, determinate progress, its final length check, history and failure reporting, and offers an Inspect again action on errors. Matching metadata does not prove the GET body bytes are identical to what HEAD described; the GET stream is validated on its own.

`/api/mastodon` accepts only `https://mastodon.social/@user/<numeric-id>` (an optional trailing slash is accepted). It requests the fixed public status API path; the status response must be `application/json`, identity-encoded, have no `Transfer-Encoding`, carry a single numeric `Content-Length` no larger than 262,144 bytes, and parse as a JSON object with `visibility=public`. It returns up to four unique direct media URLs, rejecting attachments whose destination fails URL/IP validation. The user chooses one; it then uses the same direct-file flow. Other Mastodon instances and social platforms are unsupported.

The UI state sequence is **inspecting → ready/choose attachment → receiving → handed to browser**, or **failed**. History is local browser metadata; it is not proof of a saved file. Settings are local. The service worker caches the shell, not API responses or downloaded files. Shared URLs are read from `/share` query parameters; optional auto-download applies only to a direct file after inspection, not to a multi-attachment social post.

## Security boundaries already in code

- `destination()` rejects non-HTTPS, credentials, custom ports, redirects, non-global DNS answers, and malformed hostnames. `PinnedHTTPS` connects to the validated IP with the original hostname for TLS. Docker's `deploy/egress.nft` adds a network boundary: new outbound connections are limited to public HTTPS plus Docker DNS; the process starts only after rules load and drops to UID 10001. The rules were smoke-tested on Docker Desktop Linux/arm64, not independently reviewed for a target host.
- The Compose trial runs Caddy 2.11.9 as a TLS reverse proxy with an internal CA on container port 8443, published only on `127.0.0.1:18443`. It disables HTTP/3 and the admin API, caps request bodies at 64 KB, discards access logs, strips the upstream `Server` header, and overwrites `X-Forwarded-For` with `{remote_host}`. The app publishes no port. The network is `172.28.0.0/24`: app `172.28.0.2`, proxy `172.28.0.3` (alias `sharesave.test`). Probe containers confirmed spoofed/chained headers create no new quota buckets, distinct clients get distinct buckets, an untrusted direct peer cannot spoof identity, and a container on a separate bridge network cannot reach the app. The trial still uses a local CA; the proxy has default bridge egress, no resource limits and no healthcheck; no real external client path has been validated.
- `quotas.py` uses SQLite `BEGIN IMMEDIATE` transactions. Limits: 12 requests per identity and 120 global per minute; 2 active per identity and 4 global; 128 MiB per identity and 1 GiB global per hour. GET reserves its declared full size before streaming. Failed/cancelled transfers consume that reservation. A 120-second lease cleans up after a dead worker. DB failure stops new operations. Default file: `/tmp/sharesave-quota.sqlite3`; override with `SHARESAVE_QUOTA_DB`. Workers must use the same **local** DB; this is not a multi-host quota service. Docker `/tmp` is ephemeral.
- `identity.py` ignores forwarded headers by default. `SHARESAVE_TRUSTED_PROXY_IPS` accepts narrowly scoped peer IP/CIDR values; the Compose trial sets it to the static proxy peer `172.28.0.3`. Only a matching socket peer may supply one valid `X-Forwarded-For` address. Caddy overwrites that header in the trial, and probe tests confirm it; a production proxy must also overwrite, never append, and prevent direct access to the trusted proxy network. Uvicorn proxy-header parsing is disabled. A production proxy and external client path have not been validated.
- `content.py` explicitly accepts common image/audio/video/document headers and UTF-8 text, rejects dangerous filename extensions, and compares the GET prefix with the reported MIME. Text types are validated for UTF-8 and NUL across the full stream and reject active web markup markers (`<!doctype html`, `<html`, `<script`, `<svg`, `<?xml`, case-insensitive) anywhere, carrying overlap across chunk boundaries; a failure after headers aborts the transfer. JSON is also parsed incrementally for RFC 8259 syntax with a 256-level nesting cap and a 1,024-character number-token cap; CSV is checked incrementally for comma-delimited RFC 4180-style quoting, balanced quotes, LF or CRLF endings, an optional leading UTF-8 BOM and consistent field counts. Complete invalid JSON/CSV in the prefix returns 422 and later failures abort. This can reject legitimate text/code samples that mention those markers or CSV files using other dialects, spaces after closing quotes, ragged rows or blank lines in multi-column data. ZIP-based Office types receive a ZIP container check only. JSON schema and CSV dialect/header/type semantics, archive/OOXML contents, binary-format completeness, non-marker active content and malware are **not** validated. HEAD can show a file that later fails GET verification. GET metadata headers are authoritative for the browser's displayed name, size and MIME; the browser sends inspected expected metadata and `/api/file` rejects any GET mismatch with HTTP 409 before reading or streaming. API callers omitting the expected fields accept the validated GET as authoritative. Matching metadata does not prove identical body bytes; the GET stream is validated independently.
- Server responses include no-store download caching, no-referrer, nosniff, frame denial, restrictive CSP, and permissions policy. The development server disables access logs; a future reverse proxy must also avoid logging shared URLs and query strings.

## Known limitations and decisions to preserve

1. Browser fetch buffers the whole file (maximum 32 MiB) before handoff. There are no real background jobs, object storage, queue, server persistence, or gallery-save verification.
2. Upstream HEAD and known Content-Length are required. Redirects, private addresses, custom ports, unknown media MIME values, active web content, and unsupported signatures fail honestly. Do not replace these failures with mock metadata or fake progress.
3. A separate GET may differ from HEAD in name, MIME, size, or content. The browser sends the inspected expected metadata and a differing GET is rejected with HTTP 409 before streaming; API callers that omit the fields accept the validated GET as authoritative. The browser adopts the GET response's percent-encoded name, MIME and length for display, progress and its completeness check. Matching metadata does not prove the body bytes are unchanged; there is no byte-identity check beyond metadata matching.
4. An ASGI client-send failure test shows upstream close and lease release. Real Android/iPhone cancellation and disconnect behavior is untested.
5. The private Docker trial publishes only the Caddy proxy on localhost (default host port 18443, HTTPS with an internal CA); the app has no published port. It is not a public deployment design. The proxy still has default bridge egress and no resource limits or healthcheck. Docker smoke tests use a public Python license text file and depend on live network access.
6. No physical Android share-target or iOS Shortcut test has been recorded. The iOS page is manual instructions, not a distributed Shortcut.
7. No source-specific legal/terms review or live Mastodon integration result has been recorded beyond deterministic fixtures. Avoid invented coverage.

## Next implementation phases

### 1. Private HTTPS reverse proxy and security review

Build a private test deployment with a TLS-terminating reverse proxy in front of one ShareSave container. Keep the app unreachable directly from outside that proxy. Configure the proxy to replace `X-Forwarded-For` with its observed client IP, disable URL/query logging, bound request-body size, and set sensible connection timeouts. Set `SHARESAVE_TRUSTED_PROXY_IPS` to the proxy's actual socket peer address, not a broad Docker subnet if avoidable. Keep Uvicorn `--no-proxy-headers`.

**Local trial completed 17 December 2026:** `deploy/compose.private.yml` now runs Caddy 2.11.9 in front of the app on `127.0.0.1:18443`, with the app unpublished, trusted proxy `172.28.0.3`, internal-CA TLS, 64 KB body cap, discarded access logs, stripped `Server` header, and HTTP/3 disabled. `./deploy/verify-docker.sh` passed certificate/header checks, cross-network direct-access denial, egress/capability probes, URL-free log check, 413 body-limit check, a 13,804-byte transfer through TLS, and three identity probes (spoofed/chained header exhaustion, distinct second client, untrusted direct peer). Still open for production: public TLS certificate, proxy egress restriction, healthcheck/resource limits, host-level isolation, validation with real external clients, and independent security review.

**Verify:** a direct client cannot reach the app; spoofed or chained forwarding headers do not change quota identity; two distinct real clients get distinct buckets; malformed proxy headers fail closed; TLS and rate-limit behavior work through the proxy. Repeat the nftables public/private/metadata egress probes on the target Linux environment. Have someone independent review SSRF, egress rules, quota identity, credentials/logging, container capabilities, proxy hardening, and request limits. Record the reviewed deployment configuration. Do not publish arbitrary URL fetching before sign-off.

### 2. Full content and transfer policy

Decide whether to keep the present 32 MiB, HEAD-required direct-file scope or introduce a narrowly justified fallback. **Completed 17 December 2026:** text downloads validate UTF-8/NUL across the whole stream and reject active web markup markers (`<!doctype html`, `<html`, `<script`, `<svg`, `<?xml`, case-insensitive) anywhere with chunk-boundary overlap (prefix gate before headers, held final tail, mid-stream abort); JSON downloads are parsed incrementally for RFC 8259 syntax with 256-level nesting and 1,024-character number-token caps (complete-prefix invalid JSON returns 422; later failures abort); CSV downloads validate comma-delimited RFC 4180-style quoting, balanced quotes, LF or CRLF record endings, optional leading UTF-8 BOM and consistent field counts (complete-prefix structural errors return 422; later failures abort); `/api/file` sends `X-ShareSave-Name`/`X-ShareSave-Mime`/`Content-Length` and the browser adopts GET values for display, determinate progress, completeness checks and history; the browser sends inspected expected name/MIME/size and a mismatch with GET metadata returns HTTP 409 before streaming, with an Inspect again action; Mastodon status responses require JSON content type, identity encoding, no transfer encoding and a single numeric `Content-Length` up to 256 KiB. Tests cover split UTF-8 sequences, invalid trailing bytes, incomplete text prefixes, split/case-variant/benign `<` markup cases, valid JSON split across tokens/chunks, malformed/trailing/truncated JSON, invalid escapes/control characters, depth limits, valid CSV split/byte-wise documents, malformed CSV quoting/ragged rows and mid-stream CSV failure, changed/matching/omitted expected metadata with lease cleanup, byte-quota failure lease release and malformed status responses. Still open: document structure for OOXML/ZIP and other binary formats, JSON schema and CSV dialect/header/type semantic checks, a malware/non-marker active-content policy, byte-identity checks beyond metadata matching, and real mobile memory/disconnect testing. Do not imply that a header signature or text check proves a safe document. Keep the result type and UI copy aligned with what is actually checked.

**Verify:** deterministic tests for MIME/signature mismatch, truncated and overlong upstream bodies, stalled reads, changed HEAD/GET metadata, oversized files, malicious archive cases, and cancellation. Confirm every failure releases sockets/leases and does not report a completed browser handoff. Test memory on small mobile devices before increasing size limits.

### 3. Physical mobile handoff

Use a private HTTPS environment. On Android, install the PWA and share a permitted direct URL from another app. Test the `url` and `text` share fields, manual versus opt-in auto mode, offline shell, interrupted transfer, browser download result, narrow layouts, large text, TalkBack, and reduced motion. Record device, OS/browser version, steps, and observed outcome. On iPhone, construct the described URL Encode → Text (`<site>/share?url=<encoded input>`) → Open URLs Shortcut, enable Share Sheet for URLs/text, and test permission prompts, malformed input, download handoff, Files/Photos behavior, VoiceOver, and reduced motion. Publish an iCloud Shortcut only after an actual tested artifact exists. Never claim silent Photos saving.

### 4. Authorized source expansion

First live-test the existing `mastodon.social` adapter: one/multiple attachments, removed/nonpublic statuses, remote/federated media URLs, content warnings, file size, media URL failure, and rate limits. For each new source, write a short decision record covering official API, terms/permissions, user authorization, authentication, allowed media, redirect/CDN behavior, limits, and tests. Implement only validated sources through an adapter returning actual media choices; each chosen URL must still pass the direct-file security path. Do not bypass private media, DRM, or authentication. Do not advertise a platform until its adapter has fixture and live integration evidence.

### 5. Operations and optional expansion

Add privacy-aware operational metrics (counts and error categories, no shared URL contents), retention rules, health checks, incident response, and release checks. Revisit a distributed quota store only if deploying across hosts. Add async jobs, cancellation endpoint, storage expiry, format selection, or a browser extension only when supported source behavior or validated user needs require them. Preserve the existing visual system and accessible status language while improving mobile polish.

## How to verify the current baseline

```sh
.venv/bin/python -m unittest discover -s tests -v
node --check web/app.js
node --check web/sw.js
sh -n deploy/start.sh deploy/verify-docker.sh
./deploy/verify-docker.sh
```

The first four checks are local. The Docker script builds the app image and a Caddy TLS proxy, publishes only the proxy on `127.0.0.1:18443`, reads the proxy's internal CA, verifies TLS and hardened headers, checks the app has no published port and is unreachable from a separate bridge network, checks the app's loaded firewall rules and dropped capabilities, probes denied private/public HTTPS destinations, confirms request URLs are absent from proxy logs, checks a 128 KiB body receives HTTP 413, rejects stale inspected metadata with HTTP 409, transfers the Python license file through the proxy with matching expected metadata and asserted `X-ShareSave-Name`/`X-ShareSave-Mime` headers, runs the three identity probes (spoofed/chained headers, distinct client, untrusted direct peer), and tears the trial down with its volumes. It requires Docker Desktop's CLI (which may live at `/Applications/Docker.app/Contents/Resources/bin/docker` when `docker` is absent from `PATH`; the script detects it) and external network access. A local app can be started with `.venv/bin/uvicorn server:app --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers` and opened at `http://127.0.0.1:8000`.

After **each** implementation phase, run relevant tests, manually check the affected permitted-source flow, update `README.md` and `TASKS.md`, and record unverified limits. Keep public deployment blocked until the README security gates and independent review are complete.
