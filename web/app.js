import {
  STATES, stateLabel, stateTone, isActiveState, isTerminalState, isSlotState,
  createJob, transition, applyFormat, pickFormat, formatBytes, formatSpeed, formatEta,
  progressFraction, speedBytesPerSecond, etaSeconds, recordSample, encodeFilenameHeader,
  findDuplicate, shouldAutoStart, shouldAutoRetry, RETRYABLE_CODES, LIMIT_BYTES,
  networkStatus, wifiBlocked, detectCapabilities, groupFormats,
} from './download-core.js';
import {
  DEFAULT_SETTINGS, loadSettings, saveSettings, normalizeSettings,
  loadHistory, saveHistory, addHistoryEntry,
} from './settings.js';

const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const main = $('#main');
const panel = $('#dl-panel');
const indicator = $('#dl-indicator');
const RING_CIRCUMFERENCE = 113.097;

let prefs = loadSettings();
let historyLog = loadHistory();
let jobs = [];
let controllers = new Map();
let thumbnailRequests = new Map();
let retryTimers = new Map();
let objectUrlTimers = new Map();
let panelOpen = false;
let toastTimer = null;
let installPrompt = null;
let draftLink = '';
let tickFrame = null;
let lastLiveTick = 0;
let caps = detectCapabilities();
let setup = /iPhone|iPad/.test(navigator.userAgent) ? 'iPhone' : /Android/.test(navigator.userAgent) ? 'Android' : 'Desktop';

const escape = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const formatDuration = s => {
  if (s == null || !isFinite(s) || s < 0) return '';
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = String(s % 60).padStart(2, '0');
  return h ? `${h}:${String(m).padStart(2, '0')}:${sec}` : `${m}:${sec}`;
};
const urlFrom = s => {
  const m = String(s).match(/https?:\/\/[^\s<>"']+/i);
  if (!m) throw Error('Enter a valid HTTPS link.');
  let candidate = m[0];
  while (/[).,;!?]+$/.test(candidate)) candidate = candidate.replace(/[).,;!?]+$/, '');
  const u = new URL(candidate);
  if (u.protocol !== 'https:') throw Error('Only HTTPS links are supported.');
  if (u.username || u.password) throw Error('Links containing credentials are not supported.');
  return u.href;
};
const detailOf = (d, fallback) => {
  const detail = d?.detail;
  if (typeof detail === 'string') return detail;
  if (detail && typeof detail.message === 'string') return detail.message;
  if (Array.isArray(detail) && detail[0]?.msg) return String(detail[0].msg);
  return fallback;
};
const codeOf = d => d?.detail && typeof d.detail === 'object' && !Array.isArray(d.detail) ? d.detail.code : null;
const makeError = (message, code, status = null) => {
  const e = Error(message);
  if (code) e.code = code;
  if (status != null) e.status = status;
  return e;
};
const codeForStatus = (status, supplied) => supplied || ({
  400: 'invalid_url', 409: 'metadata_changed', 413: 'file_too_large', 422: 'request_rejected',
  429: 'rate_limited', 500: 'server_error', 502: 'server_unavailable', 503: 'server_unavailable', 504: 'timeout',
}[status] || `http_${status}`);
// Extra honest guidance for media failures. The server message stays visible;
// this only explains what ShareSave will not do (no bypass, no invented format).
const ERROR_GUIDANCE = Object.freeze({
  platform_blocked: 'The platform is refusing requests from this server. ShareSave does not bypass bot checks, use cookies or impersonate sessions. Try again later or use a public source that permits downloads.',
  auth_required: 'Private, sign-in-only, age-restricted and cookie-gated media is not supported. ShareSave does not access accounts or browser sessions.',
  region_restricted: 'This source is not available from the server’s region. ShareSave does not use proxies or other circumvention.',
  playlist_unsupported: 'Paste one video or media link. Playlists, channels, profiles and search pages are not supported.',
  live_unsupported: 'Live and upcoming streams are not supported. Try a public uploaded video instead.',
  no_downloadable_formats: 'The source did not list any permitted non-DRM format within the 32 MiB limit. Nothing was downloaded or transcoded.',
  ffmpeg_required: 'This choice needs FFmpeg on the server. Pick a listed single-file format, or try again when merging is available.',
  extractor_unavailable: 'Media extraction is not available on this server right now. Direct files and public Mastodon links may still work.',
  unsupported_source: 'ShareSave only supports direct files, public Mastodon attachments and permitted extractable media pages.',
  unavailable: 'The media may be removed, private or otherwise unavailable. Check the link in a browser before retrying.',
  file_too_large: 'Only media up to 32 MiB is supported.',
});

const route = () => location.hash.slice(1) || 'home';
const go = p => { if (location.hash === `#${p}`) { renderPage(); window.scrollTo(0, 0); } else location.hash = p; };
function toast(t) {
  const node = $('#toast');
  if (!node) return;
  node.textContent = t;
  node.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => node.classList.remove('show'), 3800);
}
function announce(t) {
  const node = $('#sr-status');
  if (!node) return;
  node.textContent = '';
  setTimeout(() => { node.textContent = t; }, 20);
}
function page(tag, title, desc, content) {
  return `<section class="page"><div class="eyebrow">${tag}</div><h1>${title}</h1><p class="lede">${desc}</p>${content}</section>`;
}
const jobTitle = job => job?.name || job?.title || job?.host || 'Download';
const jobOrigin = job => job?.platform_label || job?.source || job?.host || '';
const jobType = job => job?.mime || (job?.ext ? String(job.ext).toUpperCase() : null);
const jobMeta = job => {
  const parts = [];
  if (jobType(job)) parts.push(jobType(job));
  if (Number.isFinite(job.size) && job.size >= 0) parts.push(formatBytes(job.size));
  if (jobOrigin(job)) parts.push(jobOrigin(job));
  if (job.kind === 'media' && job.format_label) parts.push(job.format_label);
  return parts.join(' · ') || 'File details appear after inspection.';
};
const findJob = id => jobs.find(job => job.id === id) || null;
const pickerTypes = job => {
  const mime = job.mime;
  const match = String(job.name || '').match(/(\.[A-Za-z0-9]{1,8})$/);
  if (!mime || !match) return null;
  try { return [{ description: 'Download', accept: { [mime]: [match[0]] } }]; } catch { return null; }
};

/* ---------- Visual helpers ---------- */
const STATE_ICONS = {
  queued: '…', resolving: '↻', validating: '↻', processing: '↻', ready: '↓',
  downloading: '↓', saving: '↻', transfer_complete: '✓', saved: '✓', failed: '!', cancelled: '×',
};
function ringBadge(job, compact = false) {
  const state = job.state;
  const pf = progressFraction(job);
  let fraction = 0;
  let indeterminate = false;
  if (state === STATES.DOWNLOADING) {
    if (pf.determinate) fraction = pf.fraction;
    else indeterminate = true;
  } else if ([STATES.RESOLVING, STATES.VALIDATING, STATES.PROCESSING, STATES.SAVING].includes(state)) {
    indeterminate = true;
  } else if (state === STATES.TRANSFER_COMPLETE || state === STATES.SAVED) {
    fraction = 1;
  }
  const icon = STATE_ICONS[state] || '↓';
  const offset = RING_CIRCUMFERENCE * (1 - Math.max(0, Math.min(1, fraction)));
  const dash = indeterminate ? '28 85' : `${RING_CIRCUMFERENCE}`;
  return `<span class="job-marker ${compact ? 'small' : ''} ${indeterminate ? 'is-indeterminate' : ''}" data-tone="${stateTone(job)}" aria-hidden="true">
    <svg viewBox="0 0 44 44" focusable="false"><circle class="job-ring-track" cx="22" cy="22" r="18"></circle><circle class="job-ring-value" cx="22" cy="22" r="18" stroke-dasharray="${dash}" stroke-dashoffset="${offset.toFixed(3)}"></circle></svg>
    <span class="job-marker-icon">${icon}</span>
  </span>`;
}
function progressMarkup(job) {
  const pf = progressFraction(job);
  if (pf.determinate) {
    return `<progress class="bar" max="${Math.max(1, job.size || 1)}" value="${Math.min(job.received || 0, job.size || 0)}" aria-label="File transfer progress"></progress>`;
  }
  return `<div class="bar indeterminate" role="progressbar" aria-label="File transfer progress, total size unknown"><span></span></div>`;
}
function liveMarkup(job) {
  const state = job.state;
  if (state === STATES.QUEUED) {
    if (job.waitingForWifi) {
      return `<div class="job-progress">${progressMarkup(job)}<p class="job-progress-text">Waiting for Wi-Fi. Tap Download now to use mobile data instead.</p></div>`;
    }
    if (job.waitingForNetwork) {
      return `<div class="job-progress">${progressMarkup(job)}<p class="job-progress-text">Waiting for your connection to return. Retry is automatic when the device is back online, or tap Retry.</p></div>`;
    }
    if (job.retrying) {
      return `<div class="job-progress">${progressMarkup(job)}<p class="job-progress-text">Retrying automatically${job.retryAt ? ' shortly' : ''}. Interrupted transfers restart from the beginning; partial data is not resumed.</p></div>`;
    }
    return `<div class="job-progress">${progressMarkup(job)}<p class="job-progress-text">Queued${job.resolved ? ' — waiting for a free transfer slot.' : ' — waiting to inspect the link.'}</p></div>`;
  }
  if (state === STATES.RESOLVING) {
    return `<div class="job-progress">${progressMarkup(job)}<p class="job-progress-text">Resolving the source and checking it is a permitted public HTTPS link. No file data is transferring yet.</p></div>`;
  }
  if (state === STATES.VALIDATING) {
    return `<div class="job-progress">${progressMarkup(job)}<p class="job-progress-text">Validating the file type, size and listed formats. No file data is transferring yet.</p></div>`;
  }
  if (state === STATES.PROCESSING) {
    const text = job.kind === 'media'
      ? 'Processing on the server: extracting and validating the selected media format. File transfer has not started yet.'
      : 'Processing on the server: checking the file before transfer. File transfer has not started yet.';
    return `<div class="job-progress">${progressMarkup(job)}<p class="job-progress-text">${text}</p></div>`;
  }
  if (state === STATES.READY) {
    let text = 'Ready for download.';
    if (job.needsChoice) text = 'Choose which public attachment to download.';
    else if (job.waitingForWifi) text = 'Waiting for Wi-Fi. Tap Download now to use mobile data instead.';
    else if (!prefs.autoDownload && !job.forceAuto) text = 'Auto Download is off in Settings. Tap Download file when you are ready.';
    return `<div class="job-progress"><p class="job-progress-text">${escape(text)}</p></div>`;
  }
  if (state === STATES.DOWNLOADING) {
    const now = typeof performance !== 'undefined' ? performance.now() : 0;
    const pf = progressFraction(job);
    const speed = speedBytesPerSecond(job, now);
    const eta = etaSeconds(job, now);
    const speedText = formatSpeed(speed);
    const etaText = formatEta(eta);
    const extras = [speedText, etaText ? `~${etaText} left` : ''].filter(Boolean).join(' · ');
    const receivedText = formatBytes(job.received || 0);
    const sizeText = pf.determinate && Number.isFinite(job.size) ? ` of ${formatBytes(job.size)}` : '';
    const detail = extras || (job.received > 0 ? 'Real byte progress · measuring speed…' : 'Receiving file data…');
    return `<div class="job-progress">${progressMarkup(job)}
      <div class="job-progress-line"><strong>${escape(receivedText + sizeText)}</strong><span>${pf.determinate ? `${pf.percent}%` : ''}</span></div>
      <p class="job-progress-text">${escape(detail)}</p>
    </div>`;
  }
  if (state === STATES.SAVING) {
    const text = job.handoff === 'picker'
      ? 'Writing the validated file to the destination you chose. Save confirmation waits for the write to finish.'
      : 'Preparing the validated file to hand to your browser. The browser controls the final save location.';
    return `<div class="job-progress">${progressMarkup(job)}<p class="job-progress-text">${text}</p></div>`;
  }
  if (state === STATES.TRANSFER_COMPLETE) {
    if (job.handoff === 'picker') {
      return `<div class="job-progress"><p class="job-progress-text">Transfer complete. The browser reported that it finished writing the file to the destination you chose. ShareSave cannot independently verify the saved file or how another app later reads it.</p></div>`;
    }
    const extra = job.blobUrl
      ? ' If no download appeared, your browser may have blocked the automatic handoff — tap Save again.'
      : ' The temporary Save again link expired; download again if you still need the file.';
    return `<div class="job-progress"><p class="job-progress-text">Transfer complete. The file was handed to your browser; check your browser's downloads for the final save. ShareSave cannot confirm the browser wrote it to disk.${escape(extra)}</p></div>`;
  }
  if (state === STATES.SAVED) {
    return `<div class="job-progress"><p class="job-progress-text">Saved successfully to the file you chose. The browser confirmed the write completed.</p></div>`;
  }
  if (state === STATES.FAILED) {
    const guidance = job.errorCode && ERROR_GUIDANCE[job.errorCode]
      ? `<p class="job-guidance">${escape(ERROR_GUIDANCE[job.errorCode])}</p>` : '';
    return `<div class="job-progress"><p class="job-progress-text" role="alert">${escape(job.error || 'The download failed.')}</p>${guidance}</div>`;
  }
  if (state === STATES.CANCELLED) {
    return `<div class="job-progress"><p class="job-progress-text">${escape(job.error || 'Download cancelled. No file was handed to your browser.')}</p></div>`;
  }
  return '';
}
function mediaSummaryMarkup(job) {
  if (job.kind !== 'media' || (!job.title && !job.uploader && !job.duration && !job.thumbnail && !job.thumbnailSrc && !Array.isArray(job.formats))) return '';
  const title = job.title || jobTitle(job);
  const meta = [];
  if (job.uploader) meta.push(job.uploader);
  if (job.duration != null) { const duration = formatDuration(job.duration); if (duration) meta.push(duration); }
  if (job.platform_label || job.source) meta.push(job.platform_label || job.source);
  const ready = job.thumbnailSrc
    ? `<img src="${escape(job.thumbnailSrc)}" alt="" decoding="async">`
    : `<span class="media-thumb-placeholder" aria-hidden="true">${job.thumbnailState === 'loading' ? '…' : '▶'}</span>`;
  return `<div class="media-summary">
    <span class="media-thumb" data-thumb-slot="${escape(job.id)}">${ready}</span>
    <div class="media-copy">
      <strong class="media-title">${escape(title)}</strong>
      <span class="media-meta">${escape(meta.join(' · ') || 'Public media metadata')}</span>
    </div>
  </div>`;
}
function formatSelectorMarkup(job, compact = false) {
  if (job.state !== STATES.READY || job.needsChoice || job.kind !== 'media' || !Array.isArray(job.formats) || !job.formats.length) return '';
  const groups = groupFormats(job.formats);
  const option = f => `<option value="${escape(f.id)}" ${f.id === job.format_id ? 'selected' : ''}>${escape(f.label || f.id)}</option>`;
  const options = groups.length
    ? groups.map(group => `<optgroup label="${escape(group.label)}">${group.formats.map(option).join('')}</optgroup>`).join('')
    : job.formats.map(option).join('');
  const id = `fmt-${compact ? 'p' : 'w'}-${escape(job.id)}`;
  return `<div class="job-format"><label for="${id}">Listed format</label><select id="${id}" class="field" data-format-job="${escape(job.id)}">${options}</select><p class="job-note">${escape(formatMeta(job))}</p></div>`;
}
function formatMeta(job) {
  const parts = [];
  if (job.format_label) parts.push(job.format_label);
  if (job.name) parts.push(`saves as ${job.name}`);
  if (job.requires_merge) parts.push('merged on the server');
  if (job.kind === 'media' && job.ffmpeg === false) parts.push('merged video + audio formats are unavailable on this server');
  return parts.join(' · ') || 'Only formats actually listed by the source can be chosen.';
}
function choicesMarkup(job) {
  if (job.state !== STATES.READY || !job.needsChoice || !Array.isArray(job.options) || !job.options.length) return '';
  return `<div class="job-choices">${job.options.map((o, i) => `<button class="job-choice" type="button" data-choice-job="${escape(job.id)}" data-option="${i}"><strong>${escape(String(o.type || 'file').slice(0, 24))}</strong><span>${escape(o.description || `Attachment ${i + 1}`)}</span><span aria-hidden="true">↗</span></button>`).join('')}</div>`;
}
function actionsMarkup(job) {
  const id = escape(job.id);
  const buttons = [];
  if ((job.state === STATES.READY && !job.needsChoice) || (job.state === STATES.QUEUED && job.waitingForWifi)) {
    buttons.push(`<button class="primary" type="button" data-download="${id}">${job.state === STATES.QUEUED ? 'Download now' : 'Download file'}</button>`);
  }
  if ([STATES.QUEUED, STATES.RESOLVING, STATES.VALIDATING, STATES.PROCESSING, STATES.DOWNLOADING, STATES.READY].includes(job.state)) {
    buttons.push(`<button class="quiet" type="button" data-cancel="${id}">Cancel</button>`);
  }
  if (job.state === STATES.FAILED || job.state === STATES.CANCELLED) {
    buttons.push(`<button class="primary" type="button" data-retry="${id}">Retry</button>`);
  }
  if (job.state === STATES.TRANSFER_COMPLETE) {
    if (job.blobUrl) buttons.push(`<button class="primary" type="button" data-saveagain="${id}">Save again</button>`);
    else buttons.push(`<button class="quiet" type="button" data-retry="${id}">Download again</button>`);
  }
  return buttons.length ? `<div class="job-actions">${buttons.join('')}</div>` : '';
}
function jobCard(job, { compact = false } = {}) {
  const tone = stateTone(job);
  const label = stateLabel(job);
  const title = jobTitle(job);
  return `<article class="job-card ${compact ? 'compact' : ''} ${job.state === STATES.FAILED ? 'failed' : ''}" data-job="${escape(job.id)}">
    <div class="job-head">
      <div class="job-title">
        <span class="job-marker-slot" data-ring="${escape(job.id)}" data-compact="${compact ? '1' : '0'}">${ringBadge(job, compact)}</span>
        <div><strong>${escape(title)}</strong><small>${escape(jobMeta(job))}</small></div>
      </div>
      <span class="status" data-tone="${tone}">${escape(label)}</span>
    </div>
    ${mediaSummaryMarkup(job)}
    <div class="job-live" data-live="${escape(job.id)}">${liveMarkup(job)}</div>
    ${formatSelectorMarkup(job, compact)}
    ${choicesMarkup(job)}
    ${actionsMarkup(job)}
  </article>`;
}

/* ---------- Pages ---------- */
function home() {
  const autoNote = prefs.autoDownload
    ? 'Auto Download is on. A shared or pasted link resolves, validates and starts automatically when one permitted file is ready.'
    : 'Auto Download is off. Links are inspected first and wait for you to tap Download file.';
  return `<section class="hero"><div><div class="eyebrow">A simpler way to save</div><h1>Keep what<br> <em>matters.</em></h1><p class="lede">From videos to documents, save permitted files and public media from the web. Less copying, fewer tabs, more time for everything else.</p><form id="resolve" class="formbox"><input id="link" aria-label="File or media link" placeholder="Paste a link or share URL" autocomplete="off" value="${escape(draftLink)}" required><button class="paste" type="button" id="paste">↳ Paste</button><button class="primary" type="submit">Get file ↗</button></form><div class="auto-note"><span>${escape(autoNote)}</span><button class="quiet" type="button" data-go="settings">Settings</button></div><p class="micro">No account required · Direct files, public Mastodon attachments, and public extractable media pages.<br>Protected, private, DRM and login-only sources are not supported. Only download material you have permission to save.</p></div><div class="visual" aria-hidden="true"><div class="orbit"></div><div class="orbit two"></div><div class="core">↓</div><div class="float f1"><span>▶</span> Video</div><div class="float f2"><span>♫</span> Audio</div><div class="float f3"><span>▤</span> Documents</div><div class="float f4"><span>▧</span> Images</div><div class="visual-label">ONE LINK · LESS FRICTION</div></div></section><div class="strip"><strong>Direct files &amp; permitted public media</strong>${['MP4', 'MP3', 'PDF', 'ZIP', 'JPG', 'PNG'].map(x => `<span class="pill">${x}</span>`).join('')}</div><section class="section"><div class="section-head"><div><div class="eyebrow">How it works</div><h2>Three steps. That's it.</h2></div><span class="micro">Designed for everyday use.</span></div><div class="cards">${[['01', 'Share or paste', 'Send a permitted link from a supported share menu or paste it here. Shared links start downloading automatically by default.'], ['02', 'Resolve and check', 'ShareSave identifies the source and validates public files, Mastodon attachments and extractable media formats.'], ['03', 'Transfer and hand off', 'Follow real progress in the indicator. Your browser controls the final save location, and ShareSave never claims a save it cannot confirm.']].map(([n, t, d]) => `<article class="card"><span class="num">${n}</span><h3>${t}</h3><p>${d}</p></article>`).join('')}</div></section><aside class="banner"><div><h2>Make saving second nature.</h2><p>Set up ShareSave for your device and skip the copy-paste routine.</p></div><a class="primary lime" href="#setup" data-go="setup">Set up my device ↗</a></aside>`;
}
function workspace() {
  const active = jobs.filter(job => isActiveState(job.state));
  if (!jobs.length) {
    return page('Download workspace', 'Ready when you are.', 'Add a link to start. Real status appears here for every download.', `<article class="card workspace-empty"><span class="num">↓</span><h3>No downloads yet</h3><p>Paste a permitted direct file or public media link, or share one from a supported device.</p><button class="primary" type="button" data-go="home">Add a link</button></article>`);
  }
  const note = active.length
    ? 'Transfers run in this tab so you can keep navigating without losing them. Keep ShareSave open; browsers do not reliably resume large transfers in the background.'
    : 'Recent downloads stay here for quick access. History is stored on this device only when enabled.';
  const list = jobs.map(job => jobCard(job)).join('');
  return page('Download workspace', 'Your downloads.', 'Real byte progress, clear server processing and honest browser handoff states.', `<p class="micro">${escape(note)}</p><div class="workspace-list">${list}</div>`);
}
function historyStatus(entry) {
  if (entry.state === STATES.SAVED) return { label: 'Saved successfully', tone: 'complete', note: 'Confirmed write by the client platform.' };
  if (entry.state === STATES.FAILED) return { label: 'Failed', tone: 'failed', note: 'Did not complete.' };
  if (entry.state === STATES.CANCELLED) return { label: 'Cancelled', tone: 'cancelled', note: 'Cancelled before handoff.' };
  if (entry.handoff === 'picker') return { label: 'Transfer complete', tone: 'complete', note: 'Browser reported the chosen-file write finished; not independently verified.' };
  return { label: 'Transfer complete', tone: 'complete', note: 'Handed to browser; final save unconfirmed.' };
}
function library() {
  const rows = historyLog.map(h => {
    const info = historyStatus(h);
    return `<div class="row history-row"><div class="fileline"><span class="num">${h.state === STATES.FAILED ? '!' : h.state === STATES.CANCELLED ? '×' : h.state === STATES.SAVED ? '✓' : '↓'}</span><div><strong>${escape(h.name)}</strong><small>${escape([h.mime, h.size != null ? formatBytes(h.size) : null, new Date(h.date).toLocaleString()].filter(Boolean).join(' · '))}</small><span class="history-state">${escape(info.note)}</span></div></div><span class="status" data-tone="${info.tone}">${info.label}</span></div>`;
  }).join('');
  return page('Your space', 'Download history.', 'History is stored on this device. It is not a guarantee that a file was saved.', `<article class="card">${historyLog.length ? `<div class="row"><strong>${historyLog.length} recent item${historyLog.length === 1 ? '' : 's'}</strong><button class="quiet" type="button" id="clear-history">Clear history</button></div>${rows}` : `<div class="empty"><span class="num">↓</span><h3>No downloads yet</h3><p>Completed handoffs, failed attempts and cancellations appear here if history is enabled.</p><button class="primary" type="button" data-go="home">Find your first file</button></div>`}</article>`);
}
function capsList() {
  const permission = caps.notifications ? caps.notificationPermission : 'unsupported';
  const rows = [
    ['Share target', 'Install the PWA on Android to receive shared links from the Share Sheet.'],
    ['Service worker / offline shell', caps.serviceWorker ? 'supported' : 'not available', !!caps.serviceWorker],
    ['Download notifications', permission === 'granted' ? 'permission granted' : permission === 'denied' ? 'blocked in browser settings' : permission === 'default' ? 'permission not requested' : 'not supported', permission === 'granted' || permission === 'default'],
    ['Save destination picker', caps.fileSystemAccess ? 'supported' : 'not available; browser controls save location', !!caps.fileSystemAccess],
    ['Reliable Wi-Fi type detection', caps.wifiOnly ? 'supported' : 'not available; Wi-Fi-only is disabled', !!caps.wifiOnly],
    ['Background Sync API', caps.backgroundSync ? 'detected, not used for large file transfers' : 'not detected', false],
    ['Background Fetch API', caps.backgroundFetch ? 'detected, not used for large file transfers' : 'not detected', false],
    ['Installed display mode', caps.installed ? 'standalone' : 'browser tab', !!caps.installed],
  ];
  return `<ul class="caps-list">${rows.map(([name, status, ok]) => `<li><span>${escape(name)}</span><strong class="${ok ? 'caps-yes' : 'caps-no'}">${escape(status)}</strong></li>`).join('')}</ul>`;
}
function setupPage() {
  const instructions = setup === 'Android'
    ? `<h3>Install the Android PWA</h3><ol class="steps"><li>Open this website in Chrome on Android over HTTPS.</li><li>Choose <strong>Install app</strong> or <strong>Add to Home screen</strong>.</li><li>Share a permitted link from another app and choose <strong>ShareSave</strong> in the Android Share Sheet.</li><li>ShareSave reads the shared URL or text, ignores unrelated text, resolves the source and starts automatically when Auto Download is on (the default).</li><li>Use the circular download button in the header to watch progress, cancel or retry, or open <a href="#library">Downloads</a> for history.</li></ol><button class="primary" type="button" id="install">Install app</button><p class="micro">Share Target availability depends on the browser, installation and Android Share Sheet. Automatic downloads may be blocked by browser settings; a manual Download file button and Save again fallback remain available. Service Workers and Background Sync cannot reliably keep large transfers alive when the app or tab is closed, so keep ShareSave open while transferring.</p>`
    : setup === 'iPhone'
      ? `<h3>Use the iPhone Shortcut</h3><ol class="steps"><li>Open the <a href="/ios" target="_blank" rel="noopener"><strong>iPhone Shortcut guide</strong></a> on your iPhone.</li><li>Install the server-configured Shortcut and review its actions in Shortcuts before adding it. The currently published link uses the asynchronous API recipe: it posts the shared link, polls the job and saves to Photos or Files.</li><li>Enable <strong>Show in Share Sheet</strong> for URLs and approve Photos/Files prompts on first use.</li><li>Sharing a permitted public link calls the backend, follows temporary download URLs and saves images/videos to Photos and other files to Files. ShareSave still cannot confirm the final OS save.</li></ol><p class="micro">ShareSave stages the file and reports <code>file_staged_unverified_save</code>; it cannot verify the final Photos or Files save. No iCloud link is invented by the app.</p>`
      : `<h3>Use ShareSave in your browser</h3><ol class="steps"><li>Bookmark this site or install it from a supported browser.</li><li>Paste a permitted direct file or public media link, or use <strong>Paste</strong> to start from your clipboard after you tap it.</li><li>Keep this tab open while a transfer runs; the circular download button stays in the header across pages.</li><li>If your browser is compatible, enable notifications in Settings and choose a save destination there.</li></ol><button class="primary" type="button" id="install">Install if supported</button><p class="micro">A desktop browser extension is not included yet; a future extension can call the same backend API.</p>`;
  return page('Device setup', 'One step closer.', 'Choose your device to see the available setup route and what this browser supports.', `<div class="tabs">${['Android', 'iPhone', 'Desktop'].map(x => `<button class="quiet ${setup === x ? 'selected' : ''}" type="button" data-device="${x}">${x}</button>`).join('')}</div><article class="card">${instructions}</article><article class="card"><h3>Capabilities detected here</h3><p>Feature detection only; physical-device behavior still requires testing.</p>${capsList()}</article>`);
}
function notificationStatusText() {
  if (!caps.notifications) return 'Notifications are not supported in this browser.';
  const permission = typeof Notification !== 'undefined' ? Notification.permission : 'unsupported';
  if (permission === 'granted') return prefs.notifications ? 'Notifications are enabled for transfer completion and failure.' : 'Permission is granted, but download notifications are off.';
  if (permission === 'denied') return 'Notifications are blocked in this browser. Allow them in site settings, then turn this on.';
  return prefs.notifications ? 'Notification permission has not been granted yet. Turn this off and on to request it again.' : 'Permission has not been requested. Turning this on asks the browser only when you toggle it.';
}
function settings() {
  const resolutionOptions = [
    ['best', 'Best available'], ['1080', '1080p or lower'], ['720', '720p or lower'],
    ['480', '480p or lower'], ['360', '360p or lower'], ['compact', 'Smallest listed file'], ['audio', 'Audio only when available'],
  ].map(([v, l]) => `<option value="${v}" ${prefs.resolution === v ? 'selected' : ''}>${l}</option>`).join('');
  const formatOptions = [['auto', 'Auto — use listed formats'], ['mp4', 'MP4 when listed'], ['webm', 'WebM when listed'], ['m4a', 'M4A when listed'], ['mp3', 'MP3 when listed'], ['ogg', 'OGG when listed']]
    .map(([v, l]) => `<option value="${v}" ${prefs.format === v ? 'selected' : ''}>${l}</option>`).join('');
  const saveOptions = `<option value="browser" ${prefs.saveDestination !== 'picker' ? 'selected' : ''}>Browser default downloads</option>${caps.fileSystemAccess ? `<option value="picker" ${prefs.saveDestination === 'picker' ? 'selected' : ''}>Choose a file when I tap Download</option>` : ''}`;
  const wifiNote = caps.wifiOnly
    ? 'Automatic downloads wait for Wi-Fi when the browser reports a non-Wi-Fi connection. You can still tap Download now to use the current connection.'
    : 'Not available in this browser because it does not expose a reliable Wi-Fi vs mobile connection type. The setting is disabled.';
  return page('Preferences', 'Make it yours.', 'Settings are kept locally on this browser.', `<article class="card settings-grid">
    <label class="row setting"><div><strong>Auto Download</strong><small>Start permitted downloads automatically once a link resolves to one file or media format. On by default, including explicitly shared links. Multi-attachment posts still ask you to choose an attachment.</small></div><input id="autoDownload" type="checkbox" ${prefs.autoDownload ? 'checked' : ''}></label>
    <div class="row setting"><div><strong>Default video resolution</strong><small>Only chooses among formats the source actually lists; ShareSave never transcodes or invents a format.</small></div><select id="resolution" class="field" aria-label="Default video resolution">${resolutionOptions}</select></div>
    <div class="row setting"><div><strong>Preferred output format</strong><small>Used when the source offers that format; otherwise the closest listed format is used honestly.</small></div><select id="formatPref" class="field" aria-label="Preferred output format">${formatOptions}</select></div>
    <label class="row setting"><div><strong>Download notifications</strong><small>Completion and failure notifications while permitted by the browser. ShareSave never claims an unconfirmed browser save.</small><span class="micro" id="notify-status">${escape(notificationStatusText())}</span></div><input id="notifications" type="checkbox" ${prefs.notifications ? 'checked' : ''} ${caps.notifications ? '' : 'disabled'}></label>
    <label class="row setting"><div><strong>Wi-Fi-only downloading</strong><small>${escape(wifiNote)}</small></div><input id="wifiOnly" type="checkbox" ${prefs.wifiOnly && caps.wifiOnly ? 'checked' : ''} ${caps.wifiOnly ? '' : 'disabled'}></label>
    <div class="row setting"><div><strong>Duplicate download handling</strong><small>Active duplicates are always reused instead of starting a second request. Recent completed links are skipped unless you allow duplicates.</small></div><select id="duplicates" class="field" aria-label="Duplicate download handling"><option value="skip" ${prefs.duplicates === 'skip' ? 'selected' : ''}>Skip recent duplicates</option><option value="allow" ${prefs.duplicates === 'allow' ? 'selected' : ''}>Allow duplicates</option></select></div>
    <div class="row setting"><div><strong>Maximum concurrent downloads</strong><small>Extra links wait in the queue. Keeping this low reduces memory use on mobile; each transfer can buffer up to 32 MiB before handoff.</small></div><select id="maxConcurrent" class="field" aria-label="Maximum concurrent downloads">${[1, 2, 3, 4].map(n => `<option value="${n}" ${prefs.maxConcurrent === n ? 'selected' : ''}>${n}</option>`).join('')}</select></div>
    <div class="row setting"><div><strong>Automatic retry</strong><small>Retries interrupted network transfers from the beginning after a short wait. Partial bytes are not resumed and HTTP 4xx responses are not retried.</small></div><select id="retries" class="field" aria-label="Automatic retry"><option value="0" ${prefs.retries === 0 ? 'selected' : ''}>Off</option><option value="1" ${prefs.retries === 1 ? 'selected' : ''}>Retry once</option><option value="2" ${prefs.retries === 2 ? 'selected' : ''}>Retry twice</option></select></div>
    <div class="row setting"><div><strong>Preferred save destination</strong><small>${caps.fileSystemAccess ? 'Choose a file for manual downloads where supported. Automatic downloads cannot open a save dialog without a tap, so they use the browser default.' : 'This browser controls where downloads are saved; a website cannot choose the destination here.'}</small></div><select id="saveDestination" class="field" aria-label="Preferred save destination">${saveOptions}</select></div>
    <label class="row setting"><div><strong>Remember downloads</strong><small>Keep filenames, sizes, dates and the honest transfer state on this device. Source URLs are not stored in history.</small></div><input id="remember" type="checkbox" ${prefs.remember ? 'checked' : ''}></label>
    <p class="micro">Browser permissions and save dialogs cannot be overridden by this site. Settings are stored locally only.</p>
  </article>`);
}
function privacy() {
  return page('Privacy & limits', 'Your files. Your choice.', 'This build processes permitted direct files, public Mastodon status attachments, and public media pages resolved through its extractor.', `<article class="card"><h3>What this build does</h3><p>Links are sent to the server for inspection. Direct files are streamed through the server (maximum 32 MiB) and validated before/while bytes transfer. Extractable public media pages are resolved with yt-dlp, downloaded to a temporary server file (maximum 32 MiB), validated, streamed to your browser, and deleted after the request. Available YouTube thumbnails are fetched through a bounded same-origin proxy from allowlisted image CDNs and are not persisted. If you choose a save destination with a supported browser picker, the file is written to that chosen file; otherwise the transfer is handed to your browser. History and settings stay on this device if enabled, and active download progress lives in memory in this tab; reloading or closing the tab interrupts active transfers. The circular download manager and notifications never send your data to another service.</p><h3>What it does not do</h3><p>No private or authenticated content, cookie or browser-profile access, DRM bypass, playlists, live streams, silent gallery access, background clipboard monitoring (Paste reads the clipboard only when you tap it), or executable/active files. Instagram, TikTok, Reddit and some other platforms currently require login or block server requests; the app reports that instead of offering a download. Platform coverage and its limits are documented in the project's platform evaluation. The production privacy notice and operational security review are still pending.</p></article>`);
}

/* ---------- Chrome: persistent indicator and manager ---------- */
function activeJobs() { return jobs.filter(job => isActiveState(job.state)); }
function summaryText() {
  const active = activeJobs();
  if (!active.length) return 'No active downloads.';
  const downloading = active.filter(job => job.state === STATES.DOWNLOADING).length;
  const parts = [`${active.length} active`];
  if (downloading) parts.push(`${downloading} transferring`);
  return `${parts.join(' · ')}.`;
}
function aggregateIndicator() {
  const active = activeJobs();
  const downloading = active.filter(job => job.state === STATES.DOWNLOADING);
  const latest = jobs.find(job => isTerminalState(job.state));
  let tone = 'idle', icon = '↓', indeterminate = false, fraction = 0, readout = '';
  let label = 'Downloads: no active downloads';
  if (active.length) {
    const processing = active.some(job => [STATES.RESOLVING, STATES.VALIDATING, STATES.PROCESSING, STATES.SAVING].includes(job.state)
      || job.retrying || job.waitingForNetwork || job.waitingForWifi);
    const waiting = active.some(job => job.state === STATES.READY || job.state === STATES.QUEUED);
    if (downloading.length) tone = 'active';
    else if (processing) tone = 'processing';
    else if (waiting) tone = 'queued';
    else tone = 'queued';
    if (active.length === 1 && downloading.length === 1) {
      const job = downloading[0];
      const pf = progressFraction(job);
      if (pf.determinate) {
        fraction = pf.fraction;
        readout = `${pf.percent}%`;
        label = `Downloads: downloading ${pf.percent} percent`;
      } else {
        indeterminate = true;
        readout = '1';
        label = 'Downloads: downloading, total size unknown';
      }
    } else if (downloading.length) {
      const allKnown = active.every(job => job.state === STATES.DOWNLOADING && progressFraction(job).determinate && job.size > 0);
      if (allKnown) {
        const received = active.reduce((sum, job) => sum + (job.received || 0), 0);
        const size = active.reduce((sum, job) => sum + job.size, 0);
        fraction = size > 0 ? Math.min(1, received / size) : 0;
        indeterminate = false;
        readout = `${Math.floor(fraction * 100)}%`;
      } else {
        indeterminate = true;
        readout = String(active.length);
      }
      label = `Downloads: ${active.length} active, ${downloading.length} transferring`;
    } else {
      readout = String(active.length);
      indeterminate = tone === 'processing';
      label = `Downloads: ${active.length} active, ${stateLabel(active[0])}`;
    }
  } else if (latest) {
    tone = stateTone(latest);
    icon = latest.state === STATES.FAILED ? '!' : latest.state === STATES.CANCELLED ? '×' : '✓';
    fraction = (latest.state === STATES.TRANSFER_COMPLETE || latest.state === STATES.SAVED) ? 1 : 0;
    label = `Downloads: ${stateLabel(latest)}`;
  }
  return { tone, icon, indeterminate, fraction, readout, label, activeCount: active.length };
}
function updateIndicator() {
  if (!indicator) return;
  const agg = aggregateIndicator();
  indicator.dataset.tone = agg.tone;
  indicator.dataset.indeterminate = String(agg.indeterminate);
  indicator.setAttribute('aria-label', agg.label);
  indicator.setAttribute('aria-expanded', panelOpen ? 'true' : 'false');
  const icon = $('#dl-icon');
  if (icon) icon.textContent = agg.icon;
  const ring = $('#dl-ring-value');
  if (ring) {
    ring.setAttribute('stroke-dashoffset', (RING_CIRCUMFERENCE * (1 - Math.max(0, Math.min(1, agg.fraction)))).toFixed(3));
    ring.setAttribute('stroke-dasharray', agg.indeterminate ? '28 85' : String(RING_CIRCUMFERENCE));
  }
  const readout = $('#dl-readout');
  if (readout) {
    readout.textContent = agg.readout;
    readout.hidden = !agg.readout;
  }
}
function renderPanel() {
  if (!panel) return;
  panel.hidden = !panelOpen;
  if (!panelOpen) { panel.innerHTML = ''; return; }
  const active = activeJobs().slice(0, 8);
  const recent = jobs.filter(job => isTerminalState(job.state)).slice(0, 3);
  const shown = [...active, ...recent];
  panel.innerHTML = `<div class="dl-panel-head"><h2>Downloads</h2><button class="quiet" type="button" id="close-panel" aria-label="Close download manager">Close</button></div>
    <p class="dl-panel-note" id="dl-panel-summary">${escape(summaryText())}</p>
    ${shown.length
      ? `<div class="dl-panel-list">${shown.map(job => jobCard(job, { compact: true })).join('')}</div>`
      : '<p class="dl-empty">No active or recent downloads. Paste a permitted public link to start.</p>'}
    ${active.length ? '<p class="dl-panel-note">Transfers run in this tab. Keep ShareSave open; browsers do not reliably resume large transfers in the background.</p>' : ''}
    <div class="dl-panel-foot"><button class="quiet" type="button" data-go="download">Open workspace</button><button class="quiet" type="button" data-go="library">History</button><button class="quiet" type="button" data-go="settings">Settings</button></div>`;
}
function renderChrome() {
  updateIndicator();
  renderPanel();
}
function updateLiveOnly() {
  for (const el of $$('[data-live]')) {
    const job = findJob(el.dataset.live);
    if (job) el.innerHTML = liveMarkup(job);
  }
  for (const el of $$('[data-ring]')) {
    const job = findJob(el.dataset.ring);
    if (job) el.innerHTML = ringBadge(job, el.dataset.compact === '1');
  }
  const summary = $('#dl-panel-summary');
  if (summary) summary.textContent = summaryText();
  updateIndicator();
}
function scheduleTick() {
  if (tickFrame !== null) return;
  const now = typeof performance !== 'undefined' ? performance.now() : Date.now();
  const wait = Math.max(0, 200 - (now - lastLiveTick));
  tickFrame = setTimeout(() => {
    tickFrame = null;
    lastLiveTick = typeof performance !== 'undefined' ? performance.now() : Date.now();
    if (jobs.some(job => job.state === STATES.DOWNLOADING)) updateLiveOnly();
  }, wait);
}
function renderPage() {
  const routes = { home, download: workspace, library, setup: setupPage, settings, privacy };
  const pageFn = routes[route()] || home;
  const focusId = document.activeElement && main.contains(document.activeElement) ? document.activeElement.id : '';
  main.innerHTML = pageFn();
  if (focusId) {
    const node = document.getElementById(focusId);
    if (node && typeof node.focus === 'function') { try { node.focus({ preventScroll: true }); } catch { node.focus(); } }
  }
  $$('[data-nav]').forEach(a => a.classList.toggle('active', a.dataset.nav === route()));
  document.title = `${route() === 'home' ? 'Keep what matters' : route() === 'library' ? 'Downloads' : route() === 'settings' ? 'Settings' : route() === 'download' ? 'Downloads' : route() === 'setup' ? 'Set up' : route() === 'privacy' ? 'Privacy' : 'ShareSave'} — ShareSave`;
}
function syncAll({ forcePage = false, announceJob = null } = {}) {
  if (forcePage || ['download', 'library'].includes(route())) renderPage();
  renderChrome();
  if (announceJob) {
    const title = jobTitle(announceJob);
    announce(`${stateLabel(announceJob)}: ${title}`);
  }
}

/* ---------- Notifications ---------- */
function notifyJob(job, success) {
  if (!prefs.notifications || !caps.notifications || typeof Notification === 'undefined' || Notification.permission !== 'granted') return;
  let title = success ? 'Transfer complete' : 'Download failed';
  let body;
  if (job.state === STATES.SAVED) {
    title = 'Saved successfully';
    body = `${jobTitle(job)} was saved to the file you chose.`;
  } else if (job.state === STATES.TRANSFER_COMPLETE) {
    body = job.handoff === 'picker'
      ? `${jobTitle(job)} was written to the file you chose. Check the destination app to confirm it appears.`
      : `${jobTitle(job)} was handed to your browser. Check your browser's downloads for the final save.`;
  } else {
    body = `${jobTitle(job)} failed: ${job.error || 'The download could not be completed.'}`;
  }
  const options = { body, tag: `sharesave-${job.id}`, icon: '/icon-192.png', badge: '/icon-192.png', data: { url: '/#download' } };
  (async () => {
    try {
      const registration = navigator.serviceWorker ? await navigator.serviceWorker.getRegistration() : null;
      if (registration && typeof registration.showNotification === 'function') await registration.showNotification(title, options);
      else new Notification(title, options);
    } catch {}
  })();
}
async function requestNotifications() {
  if (!caps.notifications) { toast('Notifications are not supported in this browser.'); return false; }
  if (Notification.permission === 'granted') return true;
  if (Notification.permission === 'denied') { toast('Notifications are blocked in this browser. Allow them in site settings.'); return false; }
  try {
    const result = await Notification.requestPermission();
    caps = detectCapabilities();
    return result === 'granted';
  } catch {
    return false;
  }
}

/* ---------- Settings persistence ---------- */
function applySetting(id, value) {
  const next = { ...prefs };
  if (id === 'autoDownload' || id === 'notifications' || id === 'wifiOnly' || id === 'remember') next[id] = !!value;
  else if (id === 'resolution') next.resolution = value;
  else if (id === 'formatPref') next.format = value;
  else if (id === 'duplicates') next.duplicates = value;
  else if (id === 'maxConcurrent') next.maxConcurrent = Number(value);
  else if (id === 'retries') next.retries = Number(value);
  else if (id === 'saveDestination') next.saveDestination = value;
  else return false;
  prefs = normalizeSettings(next);
  return saveSettings(prefs);
}

/* ---------- Download engine ---------- */
function trimJobs() {
  const active = jobs.filter(job => isActiveState(job.state));
  const terminal = jobs.filter(job => isTerminalState(job.state));
  const kept = new Set(active.map(job => job.id));
  for (const job of terminal.slice(0, 20)) kept.add(job.id);
  for (const job of jobs) if (!kept.has(job.id)) abortThumbnail(job);
  jobs = jobs.filter(job => kept.has(job.id));
}
function clearRetryTimer(job) {
  const timer = retryTimers.get(job.id);
  if (timer) { clearTimeout(timer); retryTimers.delete(job.id); }
}
function scheduleRetryTimer(job) {
  if (retryTimers.has(job.id)) return;
  const delay = Math.max(50, (job.retryAt || Date.now()) - Date.now() + 30);
  const timer = setTimeout(() => {
    retryTimers.delete(job.id);
    if (job.state === STATES.QUEUED) {
      job.retryAt = null;
      processQueue();
    }
  }, Math.min(delay, 10000));
  retryTimers.set(job.id, timer);
}
function revokeObjectUrl(job) {
  const timer = objectUrlTimers.get(job.id);
  if (timer) { clearTimeout(timer); objectUrlTimers.delete(job.id); }
  if (job.blobUrl) {
    try { URL.revokeObjectURL(job.blobUrl); } catch {}
    job.blobUrl = null;
    job.saveAgainUntil = null;
  }
}
function saveHistoryEntry(job) {
  if (!prefs.remember) return;
  const entry = {
    id: job.id,
    name: jobTitle(job),
    size: Number.isFinite(job.size) ? job.size : (Number.isFinite(job.received) ? job.received : null),
    mime: job.mime || null,
    date: job.completedAt || Date.now(),
    state: job.state,
    trigger: job.trigger,
    handoff: job.handoff || null,
    verified: job.state === STATES.SAVED,
  };
  historyLog = addHistoryEntry(historyLog, entry, true);
  saveHistory(historyLog, localStorage);
}
function triggerAnchorDownload(url, name) {
  const a = document.createElement('a');
  a.href = url;
  a.download = name || 'download';
  a.rel = 'noopener';
  a.hidden = true;
  document.body.append(a);
  a.click();
  a.remove();
}
function enqueue(text, { trigger = 'input', shared = false, url = null } = {}) {
  let target;
  try { target = url || urlFrom(text); } catch (e) { toast(e.message); return null; }
  const existing = findDuplicate(jobs, target, prefs, Date.now());
  if (existing) {
    if (isActiveState(existing.state)) {
      toast('That link is already in your downloads.');
    } else {
      toast('That file was already handed to your browser recently. Change duplicate handling in Settings to allow another copy.');
    }
    if (route() !== 'download') go('download'); else syncAll({ forcePage: true });
    return existing;
  }
  const job = createJob({ url: target, trigger, shared });
  jobs.unshift(job);
  trimJobs();
  if (route() !== 'download') go('download'); else syncAll({ forcePage: true });
  renderChrome();
  processQueue();
  return job;
}
function abortThumbnail(job) {
  if (!job) return;
  const own = thumbnailRequests.get(job.id);
  if (own) { thumbnailRequests.delete(job.id); own.abort(); }
  if (job.thumbnailState === 'loading') job.thumbnailState = job.thumbnailSrc ? 'loaded' : (job.thumbnail ? 'idle' : 'failed');
}
async function loadThumbnail(job) {
  if (!job || !job.thumbnail || job.thumbnailState !== 'idle') return;
  if (thumbnailRequests.has(job.id)) return;
  job.thumbnailState = 'loading';
  const own = new AbortController();
  thumbnailRequests.set(job.id, own);
  try {
    const res = await fetch('/api/thumbnail', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: job.thumbnail }), signal: own.signal, credentials: 'same-origin',
    });
    if (!res.ok) throw new Error('thumbnail unavailable');
    const blob = await res.blob();
    if (!blob.size || !String(blob.type || '').startsWith('image/')) throw new Error('thumbnail invalid');
    const dataUrl = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ''));
      reader.onerror = () => reject(reader.error || new Error('thumbnail read failed'));
      reader.readAsDataURL(blob);
    });
    if (!dataUrl.startsWith('data:image/')) throw new Error('thumbnail invalid');
    if (!jobs.includes(job)) return;
    job.thumbnailSrc = dataUrl;
    job.thumbnailState = 'loaded';
    for (const slot of $$('[data-thumb-slot]')) {
      if (slot.dataset.thumbSlot === job.id) slot.innerHTML = `<img src="${escape(dataUrl)}" alt="" decoding="async">`;
    }
  } catch {
    if (jobs.includes(job) && job.thumbnailState === 'loading') {
      job.thumbnailState = own.signal.aborted ? (job.thumbnailSrc ? 'loaded' : 'idle') : 'failed';
    }
  } finally {
    if (thumbnailRequests.get(job.id) === own) thumbnailRequests.delete(job.id);
  }
}
function processQueue() {
  const candidates = [...jobs].reverse().filter(job => job.state === STATES.QUEUED);
  let changed = false;
  for (const job of candidates) {
    if (jobs.filter(item => isSlotState(item.state)).length >= prefs.maxConcurrent) break;
    if (job.state !== STATES.QUEUED) continue;
    if (job.waitingForNetwork) {
      if (typeof navigator !== 'undefined' && navigator.onLine !== false) {
        job.waitingForNetwork = false;
        job.retrying = false;
      } else {
        continue;
      }
    }
    if (job.retryAt && job.retryAt > Date.now()) { scheduleRetryTimer(job); continue; }
    if (job.resolved && job.approved && !job.manualOverride && wifiBlocked(prefs, globalThis, job)) {
      job.waitingForWifi = true;
      job.retrying = false;
      changed = true;
      continue;
    }
    if (job.waitingForWifi && wifiBlocked(prefs, globalThis, job)) continue;
    job.waitingForWifi = false;
    startQueuedJob(job);
  }
  if (changed) syncAll();
}
function resumeWaitingWifiJobs() {
  if (typeof navigator !== 'undefined' && navigator.onLine === false) return;
  for (const job of jobs) {
    if (job.waitingForWifi && (job.manualOverride || !wifiBlocked(prefs, globalThis, job))) {
      job.waitingForWifi = false;
      if (job.state === STATES.READY && job.approved && !job.needsChoice) {
        if (jobs.filter(item => isSlotState(item.state)).length < prefs.maxConcurrent) startFetch(job);
        else { transition(job, STATES.QUEUED, { retryAt: null }); processQueue(); }
      }
    }
  }
}
function startQueuedJob(job) {
  clearRetryTimer(job);
  job.retrying = false;
  job.retryAt = null;
  job.waitingForNetwork = false;
  job.attempt = (job.attempt || 0) + 1;
  if (job.resolved && job.approved) startFetch(job);
  else runResolve(job);
}
async function runResolve(job) {
  if (controllers.has(job.id)) return;
  const own = new AbortController();
  controllers.set(job.id, own);
  job.error = null; job.errorCode = null; job.errorStatus = null;
  job.retrying = false; job.retryAt = null; job.waitingForWifi = false;
  transition(job, STATES.RESOLVING);
  syncAll({ announceJob: job });
  try {
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      throw makeError('You appear to be offline. Reconnect and retry.', 'offline');
    }
    const res = await fetch('/api/resolve', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: job.url }), signal: own.signal, credentials: 'same-origin',
    });
    if (controllers.get(job.id) !== own) return;
    let data = {};
    try { data = await res.json(); } catch {}
    if (!res.ok) {
      throw makeError(detailOf(data, `Source unavailable (HTTP ${res.status}).`), codeForStatus(res.status, codeOf(data)), res.status);
    }
    if (controllers.get(job.id) !== own) return;
    if (data.kind === 'choices') {
      if (!Array.isArray(data.options) || !data.options.length) throw makeError('No supported public attachments found on this status.', 'no_downloadable_formats', 422);
      Object.assign(job, data, { kind: 'choices', options: data.options, needsChoice: true, resolved: false, approved: false });
      transition(job, STATES.VALIDATING);
      syncAll();
      transition(job, STATES.READY);
      controllers.delete(job.id);
      syncAll({ announceJob: job });
      processQueue();
      return;
    }
    if (data.kind === 'media') {
      const formats = Array.isArray(data.formats) ? data.formats : [];
      const choice = pickFormat(formats, prefs, data.selected);
      if (!choice) throw makeError('No downloadable formats were returned.', 'no_downloadable_formats', 422);
      const previousThumb = job.thumbnail;
      Object.assign(job, data, { kind: 'media', formats, resolved: true, needsChoice: false, approved: false });
      applyFormat(job, choice);
      if (job.thumbnail) {
        if (!(job.thumbnailState === 'loaded' && previousThumb === job.thumbnail && job.thumbnailSrc)) {
          job.thumbnailSrc = null;
          job.thumbnailState = 'idle';
          loadThumbnail(job);
        }
      } else {
        job.thumbnailSrc = null;
        job.thumbnailState = 'failed';
      }
      transition(job, STATES.VALIDATING);
      syncAll();
      transition(job, STATES.READY);
      controllers.delete(job.id);
      finishResolution(job);
      return;
    }
    Object.assign(job, data, { kind: 'file', resolved: true, needsChoice: false, approved: false });
    if (!job.name && data.name) job.name = data.name;
    transition(job, STATES.VALIDATING);
    syncAll();
    transition(job, STATES.READY);
    controllers.delete(job.id);
    finishResolution(job);
  } catch (e) {
    handleJobError(job, e, 'resolve', own);
  } finally {
    if (controllers.get(job.id) === own) controllers.delete(job.id);
  }
}
function finishResolution(job) {
  if (shouldAutoStart(job, prefs) || job.manualOverride === true) {
    job.approved = true;
    if (wifiBlocked(prefs, globalThis, job)) {
      job.waitingForWifi = true;
      syncAll({ announceJob: job });
      processQueue();
      return;
    }
    if (jobs.filter(item => item !== job && isSlotState(item.state)).length >= prefs.maxConcurrent) {
      transition(job, STATES.QUEUED, { retryAt: null });
      syncAll({ announceJob: job });
      processQueue();
      return;
    }
    startFetch(job);
    return;
  }
  syncAll({ announceJob: job });
  processQueue();
}
async function startFetch(job, { userGesture = false } = {}) {
  if (controllers.has(job.id)) return;
  const own = new AbortController();
  controllers.set(job.id, own);
  clearRetryTimer(job);
  job.error = null; job.errorCode = null; job.errorStatus = null;
  job.retrying = false; job.retryAt = null; job.waitingForNetwork = false; job.waitingForWifi = false;
  job.received = 0; job.samples = []; job.downloadStartedMs = null;
  const wantsPicker = userGesture && prefs.saveDestination === 'picker' && caps.fileSystemAccess;
  job.handoff = wantsPicker ? 'picker' : 'browser';
  transition(job, STATES.PROCESSING);
  syncAll({ announceJob: job });
  let writable = null;
  try {
    if (wantsPicker) {
      try {
        const types = pickerTypes(job);
        const handle = await globalThis.showSaveFilePicker({
          suggestedName: job.name || jobTitle(job) || 'download',
          ...(types ? { types } : {}),
        });
        writable = await handle.createWritable();
      } catch (err) {
        if (err && err.name === 'AbortError') {
          if (controllers.get(job.id) === own) controllers.delete(job.id);
          transition(job, STATES.CANCELLED, { error: 'Save location was cancelled.', errorCode: 'cancelled', completedAt: Date.now() });
          saveHistoryEntry(job);
          syncAll({ forcePage: ['download', 'library'].includes(route()), announceJob: job });
          processQueue();
          return;
        }
        toast('The save dialog was unavailable; using your browser’s default download instead.');
        job.handoff = 'browser';
        writable = null;
      }
      if (own.signal.aborted) {
        if (writable) { try { await writable.abort(); } catch {} }
        if (controllers.get(job.id) === own) controllers.delete(job.id);
        if (job.state !== STATES.CANCELLED) {
          transition(job, STATES.CANCELLED, { error: null, errorCode: 'cancelled', completedAt: Date.now() });
          saveHistoryEntry(job);
          syncAll({ forcePage: ['download', 'library'].includes(route()), announceJob: job });
          processQueue();
        }
        return;
      }
    }
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      throw makeError('You appear to be offline. Reconnect and retry.', 'offline');
    }
    const payload = { url: job.url };
    if (job.kind === 'media' && job.format_id) payload.format_id = job.format_id;
    if (job.name != null) payload.expected_name = job.name;
    if (job.mime != null) payload.expected_mime = job.mime;
    if (job.size != null) payload.expected_size = job.size;
    const res = await fetch('/api/file', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload), signal: own.signal, credentials: 'same-origin',
    });
    if (controllers.get(job.id) !== own) return;
    if (!res.ok) {
      let data = {};
      try { data = await res.json(); } catch {}
      throw makeError(detailOf(data, `Download failed (HTTP ${res.status}).`), codeForStatus(res.status, codeOf(data)), res.status);
    }
    if (!res.body) throw makeError('The server returned no file stream.', 'incomplete_transfer', 502);
    const nameHeader = res.headers.get('x-sharesave-name');
    const mimeHeader = res.headers.get('x-sharesave-mime');
    const lengthHeader = res.headers.get('content-length');
    const expected = lengthHeader !== null && /^\d+$/.test(lengthHeader) ? Number(lengthHeader) : null;
    if (expected !== null && expected > LIMIT_BYTES) throw makeError('File exceeds the 32 MiB limit.', 'file_too_large', 422);
    let changed = false;
    if (nameHeader) {
      const servedName = encodeFilenameHeader(nameHeader);
      if (servedName && servedName !== job.name) { job.name = servedName; changed = true; }
    }
    if (expected !== null && expected !== job.size) { job.size = expected; changed = true; }
    if (mimeHeader && mimeHeader !== job.mime) { job.mime = mimeHeader; changed = true; }
    if (changed) syncAll();
    const startNow = typeof performance !== 'undefined' ? performance.now() : Date.now();
    transition(job, STATES.DOWNLOADING, {
      received: 0, samples: [{ t: startNow, bytes: 0 }], downloadStartedMs: startNow,
    });
    syncAll({ announceJob: job });
    const reader = res.body.getReader();
    const chunks = [];
    let total = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!value || !value.length) continue;
      total += value.length;
      if (total > LIMIT_BYTES) {
        try { await reader.cancel(); } catch {}
        throw makeError('File exceeds the 32 MiB limit.', 'file_too_large', 422);
      }
      chunks.push(value);
      job.received = total;
      recordSample(job, typeof performance !== 'undefined' ? performance.now() : Date.now());
      scheduleTick();
    }
    if (controllers.get(job.id) !== own || job.state !== STATES.DOWNLOADING) return;
    if (expected !== null && total !== expected) {
      throw makeError('Incomplete transfer. Retry from the beginning; partial data is not resumed.', 'incomplete_transfer', 502);
    }
    transition(job, STATES.SAVING, { received: total, size: expected ?? total });
    syncAll({ announceJob: job });
    const blob = new Blob(chunks, { type: 'application/octet-stream' });
    let confirmed = false;
    if (writable) {
      try {
        await writable.write(blob);
        await writable.close();
        writable = null;
        confirmed = true;
      } catch {
        try { await writable.abort(); } catch {}
        writable = null;
        throw makeError('The browser could not finish writing the chosen file. Retry or use the browser default.', 'save_failed', 500);
      }
    } else {
      const objectUrl = URL.createObjectURL(blob);
      job.blobUrl = objectUrl;
      job.saveAgainUntil = Date.now() + 120000;
      const timer = setTimeout(() => {
        objectUrlTimers.delete(job.id);
        revokeObjectUrl(job);
        syncAll();
      }, 120000);
      objectUrlTimers.set(job.id, timer);
      triggerAnchorDownload(objectUrl, job.name || jobTitle(job));
    }
    if (controllers.get(job.id) === own) controllers.delete(job.id);
    const now = Date.now();
    if (confirmed) {
      transition(job, STATES.TRANSFER_COMPLETE, {
        received: total, size: total, handoff: 'picker',
        verification: 'browser_reported_file_write_complete', completedAt: now,
      });
    } else {
      transition(job, STATES.TRANSFER_COMPLETE, {
        received: total, size: total, handoff: 'browser',
        verification: 'handed_to_browser', completedAt: now,
      });
    }
    saveHistoryEntry(job);
    syncAll({ forcePage: ['download', 'library'].includes(route()), announceJob: job });
    notifyJob(job, true);
    processQueue();
  } catch (e) {
    if (writable) { try { await writable.abort(); } catch {} }
    handleJobError(job, e, 'download', own);
  } finally {
    if (controllers.get(job.id) === own) controllers.delete(job.id);
  }
}
function normalizeJobError(e, phase) {
  if (e && e.name === 'AbortError') return { code: 'cancelled', message: 'Download cancelled.', status: null, aborted: true };
  if (e && typeof e.code === 'string' && e.code) {
    return { code: e.code, message: e.message || 'The download failed.', status: e.status ?? null, aborted: false };
  }
  if (e instanceof TypeError || /network|fetch|load failed|connection/i.test(String(e?.message || ''))) {
    const offline = typeof navigator !== 'undefined' && navigator.onLine === false;
    return {
      code: offline ? 'offline' : 'network_interrupted',
      message: offline
        ? 'You are offline. Reconnect and retry.'
        : phase === 'download'
          ? 'Transfer interrupted before completion. Check your connection and retry; partial data is not resumed.'
          : 'Could not reach ShareSave. Check your connection and retry.',
      status: null,
      aborted: false,
    };
  }
  return {
    code: phase === 'download' ? 'download_failed' : 'resolve_failed',
    message: e?.message || 'The download could not be completed.',
    status: e?.status ?? null,
    aborted: false,
  };
}
function handleJobError(job, e, phase, own) {
  if (controllers.get(job.id) === own) controllers.delete(job.id);
  if (isTerminalState(job.state) || !isActiveState(job.state)) return;
  const info = normalizeJobError(e, phase);
  if (info.aborted || info.code === 'cancelled') {
    clearRetryTimer(job);
    if (job.state !== STATES.CANCELLED) {
      transition(job, STATES.CANCELLED, { error: null, errorCode: 'cancelled', errorStatus: null, completedAt: Date.now(), retrying: false, retryAt: null });
    }
    saveHistoryEntry(job);
    syncAll({ forcePage: ['download', 'library'].includes(route()), announceJob: job });
    processQueue();
    return;
  }
  Object.assign(job, { error: info.message, errorCode: info.code, errorStatus: info.status, completedAt: Date.now() });
  transition(job, STATES.FAILED);
  if (shouldAutoRetry(job, prefs)) {
    job.autoRetries = (job.autoRetries || 0) + 1;
    job.retrying = true;
    job.completedAt = null;
    job.approved = job.resolved ? true : job.approved;
    const offline = typeof navigator !== 'undefined' && navigator.onLine === false;
    job.waitingForNetwork = offline || info.code === 'offline';
    job.retryAt = job.waitingForNetwork ? null : Date.now() + 1500;
    transition(job, STATES.QUEUED, { completedAt: null });
    syncAll({ announceJob: job });
    processQueue();
    return;
  }
  saveHistoryEntry(job);
  syncAll({ forcePage: ['download', 'library'].includes(route()), announceJob: job });
  notifyJob(job, false);
  processQueue();
}
function cancelJob(job) {
  if (!job || isTerminalState(job.state)) return;
  clearRetryTimer(job);
  abortThumbnail(job);
  const own = controllers.get(job.id);
  if (own) {
    own.abort();
    return;
  }
  if (job.state !== STATES.CANCELLED) {
    transition(job, STATES.CANCELLED, { error: null, errorCode: 'cancelled', completedAt: Date.now(), retrying: false, retryAt: null });
  }
  saveHistoryEntry(job);
  syncAll({ forcePage: ['download', 'library'].includes(route()), announceJob: job });
  processQueue();
}
function retryJob(job) {
  if (!job) return;
  if (![STATES.FAILED, STATES.CANCELLED, STATES.TRANSFER_COMPLETE].includes(job.state)) return;
  clearRetryTimer(job);
  if (job.blobUrl) revokeObjectUrl(job);
  const needsResolve = ['metadata_changed', 'invalid_format', 'source_changed'].includes(job.errorCode);
  Object.assign(job, {
    error: null, errorCode: null, errorStatus: null, retrying: false, retryAt: null,
    waitingForNetwork: false, waitingForWifi: false, autoRetries: 0, completedAt: null,
    manualOverride: true, approved: !needsResolve,
    resolved: needsResolve ? false : job.resolved,
  });
  transition(job, STATES.QUEUED);
  if (job.thumbnail && ['idle', 'failed'].includes(job.thumbnailState)) loadThumbnail(job);
  syncAll({ announceJob: job });
  processQueue();
}
function requestManualDownload(job, { userGesture = true } = {}) {
  if (!job || !((job.state === STATES.READY && !job.needsChoice) || (job.state === STATES.QUEUED && job.waitingForWifi))) return;
  job.manualOverride = true;
  job.approved = true;
  job.waitingForWifi = false;
  if (jobs.filter(item => isSlotState(item.state)).length >= prefs.maxConcurrent) {
    if (job.state === STATES.READY) transition(job, STATES.QUEUED, { retryAt: null });
    else { job.retryAt = null; job.retrying = false; }
    if (userGesture && prefs.saveDestination === 'picker') toast('All transfer slots are busy; queued. Your browser’s default download will be used.');
    syncAll({ announceJob: job });
    processQueue();
    return;
  }
  startFetch(job, { userGesture });
}
function chooseOption(job, index) {
  if (!job || job.state !== STATES.READY || !job.needsChoice) return;
  const option = Array.isArray(job.options) ? job.options[index] : null;
  if (!option || !option.url) return;
  let target;
  try { target = urlFrom(option.url); } catch (e) { toast(e.message); return; }
  job.url = target;
  job.host = new URL(target).hostname;
  job.options = null;
  job.needsChoice = false;
  job.kind = null;
  job.resolved = false;
  job.approved = false;
  job.forceAuto = true;
  job.error = null;
  job.errorCode = null;
  transition(job, STATES.QUEUED);
  syncAll({ announceJob: job });
  processQueue();
}
function saveAgain(job) {
  if (!job?.blobUrl) { toast('That temporary save link expired. Use Download again to fetch the file.'); return; }
  triggerAnchorDownload(job.blobUrl, job.name || jobTitle(job));
  toast('Asked your browser to save the file again.');
}

/* ---------- Events ---------- */
function togglePanel() {
  panelOpen = !panelOpen;
  renderChrome();
}
document.addEventListener('click', e => {
  const target = e.target;
  const b = target.closest('button, a');
  if (panelOpen && !target.closest('#dl-panel') && !target.closest('#dl-indicator')) {
    panelOpen = false;
    renderChrome();
  }
  if (!b) return;
  if (b.id === 'dl-indicator') { e.preventDefault(); togglePanel(); return; }
  if (b.dataset.go) { e.preventDefault(); panelOpen = false; renderChrome(); go(b.dataset.go); return; }
  if (b.dataset.device) { setup = b.dataset.device; renderPage(); renderChrome(); return; }
  if (b.id === 'close-panel') { panelOpen = false; renderChrome(); if (indicator) indicator.focus(); return; }
  if (b.id === 'paste') {
    e.preventDefault();
    (async () => {
      try {
        const text = await navigator.clipboard.readText();
        const input = $('#link');
        if (input) input.value = text;
        draftLink = text;
        if (String(text).match(/https?:\/\//i)) enqueue(text, { trigger: 'paste' });
        else toast('No link found in the clipboard. Paste manually using your keyboard.');
      } catch {
        toast('Paste manually using your browser or keyboard.');
      }
    })();
    return;
  }
  if (b.id === 'install') {
    (async () => {
      if (installPrompt) { await installPrompt.prompt(); installPrompt = null; }
      else toast('Use your browser’s install or Add to Home screen menu, if supported.');
    })();
    return;
  }
  if (b.id === 'clear-history' || b.id === 'clear') {
    if (confirm('Clear local download history?')) {
      historyLog = [];
      saveHistory(historyLog, localStorage);
      syncAll({ forcePage: true });
    }
    return;
  }
  if (b.dataset.cancel) { const job = findJob(b.dataset.cancel); if (job) cancelJob(job); return; }
  if (b.dataset.retry) { const job = findJob(b.dataset.retry); if (job) retryJob(job); return; }
  if (b.dataset.download) { const job = findJob(b.dataset.download); if (job) requestManualDownload(job, { userGesture: true }); return; }
  if (b.dataset.saveagain) { const job = findJob(b.dataset.saveagain); if (job) saveAgain(job); return; }
  if (b.dataset.choiceJob !== undefined) {
    const job = findJob(b.dataset.choiceJob);
    if (job) chooseOption(job, Number(b.dataset.option));
  }
});
document.addEventListener('change', e => {
  const el = e.target;
  if (!el || !el.id && !el.dataset.formatJob) return;
  if (el.dataset && el.dataset.formatJob) {
    const job = findJob(el.dataset.formatJob);
    if (job && job.state === STATES.READY && job.kind === 'media') {
      const format = (job.formats || []).find(f => f.id === el.value);
      if (format) { applyFormat(job, format); syncAll(); }
    }
    return;
  }
  if (el.id === 'notifications') {
    if (!el.checked) {
      applySetting('notifications', false);
      toast('Download notifications turned off.');
      if (route() === 'settings') renderPage();
      return;
    }
    (async () => {
      const granted = await requestNotifications();
      applySetting('notifications', granted);
      if (granted) toast('Download notifications enabled.');
      else toast('Notification permission was not granted.');
      if (route() === 'settings') renderPage();
      renderChrome();
    })();
    return;
  }
  if (el.id === 'autoDownload') { applySetting('autoDownload', el.checked); toast('Preference saved.'); if (route() === 'settings') renderPage(); return; }
  if (el.id === 'remember') { applySetting('remember', el.checked); toast('Preference saved.'); return; }
  if (el.id === 'wifiOnly') {
    if (!caps.wifiOnly) { el.checked = false; toast('Wi-Fi-only is not available in this browser.'); return; }
    applySetting('wifiOnly', el.checked);
    toast(el.checked ? 'Automatic downloads wait for Wi-Fi.' : 'Wi-Fi-only turned off.');
    if (route() === 'settings') renderPage();
    resumeWaitingWifiJobs();
    processQueue();
    return;
  }
  if (el.id === 'resolution') { applySetting('resolution', el.value); toast('Preference saved.'); return; }
  if (el.id === 'formatPref') { applySetting('formatPref', el.value); toast('Preference saved.'); return; }
  if (el.id === 'duplicates') { applySetting('duplicates', el.value); toast('Preference saved.'); return; }
  if (el.id === 'maxConcurrent') { applySetting('maxConcurrent', el.value); toast('Preference saved.'); processQueue(); return; }
  if (el.id === 'retries') { applySetting('retries', el.value); toast('Preference saved.'); return; }
  if (el.id === 'saveDestination') { applySetting('saveDestination', el.value); toast('Preference saved.'); return; }
});
document.addEventListener('input', e => {
  if (e.target && e.target.id === 'link') draftLink = e.target.value;
});
main.addEventListener('submit', e => {
  if (e.target.id === 'resolve') {
    e.preventDefault();
    const input = $('#link');
    const text = input ? input.value : '';
    draftLink = '';
    enqueue(text, { trigger: 'input' });
  }
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && panelOpen) {
    panelOpen = false;
    renderChrome();
    if (indicator) indicator.focus();
  }
});
window.addEventListener('hashchange', () => {
  panelOpen = false;
  renderPage();
  renderChrome();
  window.scrollTo(0, 0);
});
window.addEventListener('beforeinstallprompt', e => { e.preventDefault(); installPrompt = e; });
window.addEventListener('appinstalled', () => { caps = detectCapabilities(); toast('ShareSave installed.'); renderChrome(); });
window.addEventListener('beforeunload', e => {
  if (jobs.some(job => isSlotState(job.state) || job.state === STATES.QUEUED)) {
    e.preventDefault();
    e.returnValue = '';
  }
});
window.addEventListener('online', () => {
  refreshOnNetworkChange(true);
});
window.addEventListener('offline', () => {
  toast('You are offline. Active transfers will fail honestly and can be retried.');
  refreshOnNetworkChange(false);
});
function refreshOnNetworkChange(online) {
  caps = detectCapabilities();
  for (const job of jobs) {
    if (job.state === STATES.QUEUED && job.waitingForNetwork) {
      if (online) {
        job.waitingForNetwork = false;
        job.retrying = false;
        job.retryAt = null;
      }
    }
    if (online && job.state === STATES.FAILED && shouldAutoRetry(job, prefs) && RETRYABLE_CODES.has(job.errorCode)) {
      job.autoRetries = (job.autoRetries || 0) + 1;
      job.error = null; job.errorCode = null; job.errorStatus = null;
      job.retrying = true; job.retryAt = null; job.waitingForNetwork = false;
      job.approved = job.resolved ? true : job.approved;
      transition(job, STATES.QUEUED, { completedAt: null });
    }
  }
  if (online) resumeWaitingWifiJobs();
  processQueue();
  if (['settings', 'setup'].includes(route())) renderPage();
  renderChrome();
}
const connection = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
if (connection && typeof connection.addEventListener === 'function') {
  connection.addEventListener('change', () => {
    if (route() === 'settings' || route() === 'setup') renderPage();
    if (navigator.onLine !== false) resumeWaitingWifiJobs();
    if (navigator.onLine !== false) processQueue();
    renderChrome();
  });
}
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});

/* ---------- Launch / share target ingestion ---------- */
function ingestLaunch() {
  const params = new URLSearchParams(location.search);
  const shared = [params.get('url'), params.get('text'), params.get('title')].filter(Boolean).join(' ');
  if (location.pathname === '/share' || ((params.has('url') || params.has('text')) && String(location.search).length > 1)) {
    window.history.replaceState(null, '', '/#home');
    if (shared) {
      if (/https?:\/\//i.test(shared)) enqueue(shared, { trigger: 'share', shared: true });
      else toast('No HTTPS link found in the shared content.');
    }
  }
}
renderPage();
renderChrome();
ingestLaunch();
