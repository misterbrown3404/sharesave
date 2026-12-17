# ShareSave continuation plan

Updated 17 December 2026. This is the working plan for the existing FastAPI and plain JavaScript app. Read `AGENTS.md`, `README.md`, and `TASKS.md` before implementing a phase. Keep the forest/lime visual system, mobile layout, accessible controls, purposeful motion, and reduced-motion behavior.

## Current baseline

- Real direct public HTTPS file inspection and transfer, up to 32 MiB, with no server file persistence.
- Public `mastodon.social` status attachment selection through its public API. The selected attachment goes through direct-file inspection and transfer.
- PWA shell and Android share-target route, plus manual iOS Shortcut setup instructions. Neither device path has been verified on physical hardware.
- Clear inspecting, receiving, handed-to-browser, and failed states. Browser save completion and Photos/gallery placement are **not** verified.
- Text downloads pass whole-stream UTF-8/NUL and active-web markup validation (prefix gate before headers; later failures abort the transfer), and JSON downloads must parse as RFC 8259 syntax across the whole stream under a 256-level nesting cap and a 1,024-character number-token cap (complete-prefix invalid JSON returns 422; later failures abort), and CSV downloads must be comma-delimited with RFC 4180-style quoting, LF or CRLF endings and consistent field counts (complete-prefix structural errors return 422; later failures abort). `/api/file` returns `X-ShareSave-Name`/`X-ShareSave-Mime` plus `Content-Length`, and the browser treats these GET values as authoritative for display, determinate progress, completeness checks and history. The browser sends inspected name/MIME/size to `/api/file`; a changed GET returns HTTP 409 before streaming and the UI offers to inspect again, while API callers omitting those fields accept the validated GET. Mastodon status responses require identity encoding, JSON content type, no transfer encoding and a single numeric `Content-Length` up to 256 KiB.
- Private Docker trial with a Caddy 2.11.9 TLS reverse proxy: app port unpublished, static trusted-proxy peer `172.28.0.3`, internal-CA HTTPS verified, 64 KB request-body cap, discarded access logs, stripped upstream `Server` header, and probe containers confirming spoofed/chained forwarding headers cannot create buckets and distinct clients get distinct buckets. The proxy runs unprivileged under its own nftables egress drop policy (only the app's port 8000); Compose healthchecks and CPU/memory/PID limits are verified for the app and proxy, with 1 MiB × 1 log limits configured for all services. This is a local trial, not a production edge.
- Initial per-process limits exist; the app is **not cleared for public deployment**.

## Priority 1 — Make the engine safe and dependable

1. **Finish production network controls.** Run the fetcher in an isolated worker or network namespace with an egress policy that blocks private, loopback, link-local, metadata, and other internal destinations. Apply the policy to DNS and every connection. Add full wall-clock deadlines covering resolution, connection, headers, and body. Verify redirect rejection and DNS rebinding defenses with tests. The local Caddy trial now exercises the TLS proxy, overwritten header path, proxy egress restriction, healthchecks, and resource/log limits; production still needs public TLS, host-level isolation, real external-client validation, and independent review.
2. **Add shared abuse limits.** Enforce per-client and global request, concurrent transfer, and byte quotas across all workers. Configure trusted proxy/client identity explicitly. Keep shared URLs and credentials out of access logs. Return useful retry errors.
3. **Verify file content.** Check file signatures and actual streamed bytes against allowed media/document types; reject active content and mismatches. Define a clear policy for unknown content types, oversized files, missing `HEAD`, and content that changes between inspection and transfer. Text types now validate UTF-8/NUL and reject active web markup markers (`<!doctype html`, `<html`, `<script`, `<svg`, `<?xml`, case-insensitive) across the whole stream (prefix gate before headers, later failures abort), and JSON must parse as RFC 8259 syntax across the whole stream under 256-level nesting and 1,024-character number-token caps (complete-prefix invalid JSON returns 422; later failures abort), and CSV must use comma-delimited RFC 4180-style quoting with LF or CRLF endings, an optional leading UTF-8 BOM and consistent field counts (complete-prefix structural errors return 422; later failures abort). The browser sends inspected metadata to `/api/file`, so a changed GET is rejected with HTTP 409 before streaming; matching metadata does not prove identical body bytes and the GET stream is validated independently. Still open: JSON schema and CSV dialect/header/type semantics, archive/OOXML structure and malware scanning, binary-format completeness, non-marker active content, and byte-identity checks beyond metadata matching.
4. **Harden transfer lifecycle.** Test cancellation, disconnect cleanup, incomplete bodies, upstream stalls, and memory usage on mobile. Keep truthful progress based on received bytes. Determinate progress from GET length and incomplete-stream failure reporting are implemented; still open: physical-device cancellation, disconnect and memory testing. Add async jobs or object storage only if a real supported source requires them.
5. **Independent security review.** Review SSRF, resource exhaustion, content handling, privacy, deployment configuration, and abuse controls before any public URL-fetching deployment.

**Done when:** security tests cover each boundary, limits work across workers, failure responses are accurate, and a reviewer signs off on the public deployment configuration.

## Priority 2 — Validate device handoff

1. **Android PWA:** on a physical Android device over HTTPS, install the app, share a permitted direct file from another app, and verify the shared text/URL reaches ShareSave. Test manual and opt-in auto-download, offline shell behavior, cancellation, and browser save handoff. Record browser/OS versions and results.
2. **iOS Shortcut:** create a Shortcut that accepts URLs/text from the share sheet, URL-encodes the input, and opens ShareSave's `/share?url=` link. On a physical iPhone, verify permission prompts, malformed input behavior, and the browser's actual save destination. Publish an iCloud Shortcut only after review and device verification.
3. **Polish the mobile journey:** test at narrow widths with keyboard open, large text, VoiceOver/TalkBack, reduced motion, slow networks, and interrupted transfers. Keep loading animation tied to real states.

**Done when:** device test notes and reproducible setup steps exist; UI copy claims only outcomes observed on those devices.

## Priority 3 — Expand authorized sources carefully

1. Live-test the current `mastodon.social` adapter with public statuses containing one and multiple attachments, missing media, unavailable statuses, and media URLs that fail inspection. Document instance and federation limits.
2. Evaluate each proposed source separately: official API, terms, permissions, allowed media, authentication, rate limits, output URL behavior, and fixture/live test strategy. Build an adapter only when those conditions support authorized downloads.
3. Keep private/authenticated media, DRM, and bypass techniques out of scope. Do not advertise a platform before its adapter works and has been tested.

**Done when:** each supported source has a written permission/technical decision, deterministic tests, and live integration evidence. Unsupported links receive honest errors.

## Priority 4 — Release operations and later features

1. Add structured operational metrics and privacy-aware error reporting; set retention and log-redaction rules.
2. Deploy a private HTTPS test environment, run the full security and device gates, then plan public release.
3. Consider background jobs, format selection, storage expiry, and a browser extension only against validated user needs and source requirements. Avoid adding a queue or object storage by default.

## Routine checks after each implementation phase

- Run `.venv/bin/python -m unittest discover -s tests -v`.
- Run `node --check web/app.js` and `node --check web/sw.js` when JavaScript changes.
- Test the affected flow manually with a permitted source, and document any step that cannot be verified locally.
- Update `TASKS.md` and `README.md` when support, limits, or setup instructions change.

## Immediate next work item

The transfer/content hardening phase completed on 17 December 2026: text downloads validate UTF-8 and NUL bytes across the whole stream and reject active web markup markers (`<!doctype html`, `<html`, `<script`, `<svg`, `<?xml`) anywhere; JSON downloads must parse as RFC 8259 syntax across the whole stream under a 256-level nesting cap and a 1,024-character number-token cap, with complete-prefix invalid JSON rejected by HTTP 422 before headers and later failures aborting the transfer; CSV downloads must use comma-delimited RFC 4180-style quoting with balanced quotes, LF or CRLF endings and consistent field counts, with complete-prefix structural errors rejected by HTTP 422 before headers and later failures aborting the transfer; `/api/file` returns `X-ShareSave-Name`/`X-ShareSave-Mime` and the browser uses GET metadata for display, determinate progress, completeness checks and history; the browser sends inspected expected name/MIME/size and a changed GET returns HTTP 409 before streaming, with an Inspect again action; Mastodon status responses are bounded and encoding-checked. The private Caddy trial was hardened: the proxy runs as UID 10002 with no effective capabilities under its own nftables egress drop policy (only the app's port 8000), and Compose healthchecks, CPU/memory/PID limits and 1 MiB × 1 json-file logs are verified. `./deploy/verify-docker.sh` passed with assertions for app and proxy egress/capability isolation, proxy external-egress denial, health and resource/log limits, stale-metadata 409 rejection, GET metadata headers, URL-free logs, 413 body limits, identity probes and the stripped upstream `Server` header (Caddy 2.11.9, Docker Desktop 29.9.1 / Compose v5.6.0, Linux/arm64; 13,804 bytes through TLS). 48 unit/ASGI tests pass.

Remaining Priority 1 gates: full content contract (JSON schema and CSV dialect/header/type semantics, archive/OOXML structure and malware policy, binary-format completeness, non-marker active content, byte-identity checks beyond metadata matching); validate a production-like proxy/TLS setup with a public certificate, real external clients, host-level isolation and production observability; test real mobile disconnects/memory; and obtain independent review of egress rules, proxy, quota identity, content handling and deployment. Public deployment remains blocked until all Priority 1 gates are complete. The local proxy trial uses an internal CA and shares a Docker bridge with the app, so it is not a public deployment design.
