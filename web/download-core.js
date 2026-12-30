// Pure download lifecycle, format preference, progress and capability helpers.
// No DOM access here so the logic can be tested with Node's test runner.

export const STATES = Object.freeze({
  QUEUED: 'queued',
  RESOLVING: 'resolving',
  VALIDATING: 'validating',
  PROCESSING: 'processing',
  READY: 'ready',
  DOWNLOADING: 'downloading',
  SAVING: 'saving',
  TRANSFER_COMPLETE: 'transfer_complete',
  SAVED: 'saved',
  FAILED: 'failed',
  CANCELLED: 'cancelled',
});

export const STATE_LABELS = Object.freeze({
  queued: 'Queued',
  resolving: 'Resolving source',
  validating: 'Validating media',
  processing: 'Processing',
  ready: 'Ready for download',
  downloading: 'Downloading',
  saving: 'Saving',
  transfer_complete: 'Transfer complete',
  saved: 'Saved successfully',
  failed: 'Failed',
  cancelled: 'Cancelled',
});

export const ACTIVE_STATES = Object.freeze(new Set([
  STATES.QUEUED, STATES.RESOLVING, STATES.VALIDATING, STATES.PROCESSING,
  STATES.READY, STATES.DOWNLOADING, STATES.SAVING,
]));

export const TERMINAL_STATES = Object.freeze(new Set([
  STATES.TRANSFER_COMPLETE, STATES.SAVED, STATES.FAILED, STATES.CANCELLED,
]));

// States that occupy one of the finite concurrent transfer slots.
export const SLOT_STATES = Object.freeze(new Set([
  STATES.RESOLVING, STATES.VALIDATING, STATES.PROCESSING,
  STATES.DOWNLOADING, STATES.SAVING,
]));

export const RETRYABLE_CODES = Object.freeze(new Set([
  'network_interrupted', 'offline', 'incomplete_transfer', 'server_unavailable', 'timeout',
]));

export const LIMIT_BYTES = 32 * 1024 * 1024;
export const DUPLICATE_WINDOW_MS = 5 * 60 * 1000;

const TRANSITIONS = Object.freeze({
  queued: ['resolving', 'processing', 'failed', 'cancelled'],
  resolving: ['validating', 'ready', 'failed', 'cancelled'],
  validating: ['ready', 'processing', 'failed', 'cancelled'],
  processing: ['downloading', 'failed', 'cancelled'],
  ready: ['processing', 'queued', 'resolving', 'failed', 'cancelled'],
  downloading: ['saving', 'failed', 'cancelled'],
  saving: ['transfer_complete', 'saved', 'failed', 'cancelled'],
  transfer_complete: ['queued', 'saved'],
  saved: ['queued'],
  failed: ['queued', 'cancelled'],
  cancelled: ['queued'],
});

export function canTransition(from, to) {
  return Array.isArray(TRANSITIONS[from]) && TRANSITIONS[from].includes(to);
}

export function isActiveState(state) {
  return ACTIVE_STATES.has(state);
}

export function isTerminalState(state) {
  return TERMINAL_STATES.has(state);
}

export function isSlotState(state) {
  return SLOT_STATES.has(state);
}

export function stateLabel(jobOrState) {
  const state = typeof jobOrState === 'string' ? jobOrState : jobOrState?.state;
  if (typeof jobOrState === 'object' && jobOrState) {
    if (jobOrState.waitingForNetwork) return 'Waiting for network';
    if (jobOrState.waitingForWifi) return 'Waiting for Wi-Fi';
    if (jobOrState.retrying) return 'Retrying';
  }
  return STATE_LABELS[state] || 'Unknown';
}

// Semantic tone names are mapped to brand-palette colours in CSS.
export function stateTone(jobOrState) {
  const state = typeof jobOrState === 'string' ? jobOrState : jobOrState?.state;
  if (typeof jobOrState === 'object' && jobOrState && (jobOrState.retrying || jobOrState.waitingForNetwork || jobOrState.waitingForWifi)) return 'processing';
  switch (state) {
    case STATES.DOWNLOADING: return 'active';
    case STATES.QUEUED: return 'queued';
    case STATES.RESOLVING:
    case STATES.VALIDATING:
    case STATES.PROCESSING:
    case STATES.SAVING:
    case STATES.READY:
      return 'processing';
    case STATES.TRANSFER_COMPLETE:
    case STATES.SAVED:
      return 'complete';
    case STATES.FAILED: return 'failed';
    case STATES.CANCELLED: return 'cancelled';
    default: return 'queued';
  }
}

function randomId() {
  try {
    if (globalThis.crypto && typeof globalThis.crypto.randomUUID === 'function') {
      return globalThis.crypto.randomUUID();
    }
  } catch {}
  return 'job-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
}

export function createJob({ url, trigger = 'input', shared = false, id = null, now = Date.now() } = {}) {
  let host = '';
  try { host = new URL(url).hostname; } catch {}
  return {
    id: id || randomId(),
    url,
    host,
    trigger,
    shared: !!shared,
    state: STATES.QUEUED,
    kind: null,
    title: null,
    source: null,
    platform_label: null,
    uploader: null,
    duration: null,
    thumbnail: null,
    thumbnailSrc: null,
    thumbnailState: 'idle',
    formats: null,
    options: null,
    needsChoice: false,
    format_id: null,
    format_label: null,
    ext: null,
    requires_merge: false,
    mime: null,
    name: null,
    size: null,
    received: 0,
    approved: false,
    resolved: false,
    forceAuto: false,
    waitingForWifi: false,
    waitingForNetwork: false,
    retrying: false,
    retryAt: null,
    autoRetries: 0,
    attempt: 0,
    error: null,
    errorCode: null,
    errorStatus: null,
    samples: [],
    downloadStartedMs: null,
    completedAt: null,
    createdAt: now,
    updatedAt: now,
    handoff: null,
    verification: null,
    blobUrl: null,
    saveAgainUntil: null,
  };
}

export function transition(job, next, patch = {}, now = Date.now()) {
  if (!canTransition(job.state, next)) {
    throw new Error(`Invalid download state transition: ${job.state} -> ${next}`);
  }
  Object.assign(job, patch);
  job.state = next;
  job.updatedAt = now;
  return job;
}

export const FORMAT_GROUPS = Object.freeze([
  Object.freeze({ kind: 'video', label: 'Video with audio · single file' }),
  Object.freeze({ kind: 'merged', label: 'Video + audio · merged on server' }),
  Object.freeze({ kind: 'audio', label: 'Audio only' }),
  Object.freeze({ kind: 'other', label: 'Other listed formats' }),
]);

// Keep the server's listed formats verbatim but group them for a clearer
// selector. Empty groups are omitted; unknown kinds still appear honestly.
export function groupFormats(formats = []) {
  const list = Array.isArray(formats) ? formats.filter(f => f && typeof f === 'object' && f.id) : [];
  const known = new Set(['video', 'merged', 'audio']);
  const groups = [];
  for (const group of FORMAT_GROUPS) {
    const items = group.kind === 'other'
      ? list.filter(f => !known.has(f.kind))
      : list.filter(f => f.kind === group.kind);
    if (items.length) groups.push({ kind: group.kind, label: group.label, formats: items });
  }
  return groups;
}

export function applyFormat(job, format) {
  if (!format || typeof format !== 'object') return;
  job.format_id = format.id;
  job.format_label = format.label || format.id;
  job.ext = format.ext || null;
  job.name = format.name || job.name || null;
  job.mime = format.mime || job.mime || null;
  job.size = Number.isFinite(format.filesize) && format.filesize > 0 ? format.filesize : null;
  job.requires_merge = !!format.requires_merge;
}

function finitePositive(value) {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : null;
}

export function pickFormat(formats = [], settings = {}, selected = null) {
  const list = Array.isArray(formats) ? formats.filter(f => f && typeof f === 'object' && f.id) : [];
  if (!list.length) return null;
  const preferAudio = settings.resolution === 'audio' || settings.prefer === 'audio' || settings.format === 'audio';
  let pool = preferAudio
    ? list.filter(f => f.kind === 'audio'
      || (f.kind !== 'video' && f.kind !== 'merged' && f.has_video === false && f.has_audio === true))
    : list.slice();
  if (!pool.length) pool = list.slice();

  if (preferAudio) {
    const wanted = String(settings.format || 'auto').toLowerCase();
    if (wanted && wanted !== 'auto' && wanted !== 'audio') {
      const matching = pool.filter(f => String(f.ext || '').toLowerCase() === wanted);
      if (matching.length) pool = matching;
    }
    return pool.find(f => f.id === selected) || pool[0];
  }

  const resolution = String(settings.resolution ?? '');
  const numeric = /^[0-9]+$/.test(resolution) ? Number(resolution) : null;
  let aboveCap = false;
  if (numeric) {
    const videoPool = pool.filter(f => f.kind === 'video' || f.kind === 'merged' || finitePositive(f.height));
    if (videoPool.length) pool = videoPool;
    const capped = pool.filter(f => Number.isFinite(f.height) && f.height > 0 && f.height <= numeric);
    if (capped.length) pool = capped;
    else {
      aboveCap = true;
      pool = pool.slice().sort((a, b) => (a.height || 0) - (b.height || 0)
        || (a.width || 0) - (b.width || 0)
        || (a.filesize ?? Infinity) - (b.filesize ?? Infinity)
        || String(a.id).localeCompare(String(b.id)));
    }
  }

  const wantedFormat = String(settings.format || 'auto').toLowerCase();
  if (['mp4', 'webm', 'm4a', 'mp3', 'ogg', 'oga', 'mov', 'wav', 'flac'].includes(wantedFormat)) {
    const matching = pool.filter(f => {
      const ext = String(f.ext || '').toLowerCase();
      if (wantedFormat === 'mp4') return ['mp4', 'm4v', 'mov'].includes(ext);
      return ext === wantedFormat;
    });
    if (matching.length) pool = matching;
  }
  if (aboveCap) return pool[0];

  if (settings.prefer === 'compact' || resolution === 'compact') {
    const known = pool
      .filter(f => finitePositive(f.filesize))
      .sort((a, b) => a.filesize - b.filesize
        || (a.requires_merge ? 1 : 0) - (b.requires_merge ? 1 : 0)
        || (a.height || 0) - (b.height || 0));
    if (known.length) return known[0];
    return pool.slice().sort((a, b) => (a.height || 0) - (b.height || 0)
      || (a.width || 0) - (b.width || 0)
      || (a.filesize ?? Infinity) - (b.filesize ?? Infinity))[0];
  }

  if (resolution === 'best' || !resolution) {
    if (selected) {
      const match = pool.find(f => f.id === selected);
      if (match) return match;
    }
  }

  const kindRank = { video: 3, merged: 2, audio: 1 };
  return pool.slice().sort((a, b) => (kindRank[b.kind] || 0) - (kindRank[a.kind] || 0)
    || (b.height || 0) - (a.height || 0)
    || (b.width || 0) - (a.width || 0)
    || (a.requires_merge ? 1 : 0) - (b.requires_merge ? 1 : 0))[0];
}

export function formatBytes(n) {
  if (n == null || !Number.isFinite(n) || n < 0) return 'Unknown size';
  if (n < 1024) return `${Math.round(n)} B`;
  if (n < 1048576) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1073741824) return `${(n / 1048576).toFixed(1)} MB`;
  return `${(n / 1073741824).toFixed(2)} GB`;
}

export function formatSpeed(bytesPerSecond) {
  if (bytesPerSecond == null || !Number.isFinite(bytesPerSecond) || bytesPerSecond <= 0) return '';
  return `${formatBytes(bytesPerSecond)}/s`;
}

export function formatEta(seconds) {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0 || seconds > 86400) return '';
  if (seconds < 1) return '<1s';
  const total = Math.ceil(seconds);
  if (total < 60) return `${total}s`;
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h) return `${h}h ${m}m`;
  return `${m}m ${s ? s + 's' : ''}`.trim();
}

export function progressFraction(job) {
  if (!job || typeof job !== 'object') return { determinate: false, fraction: null, percent: null };
  if (job.state === STATES.DOWNLOADING && finitePositive(job.size)) {
    const received = Number.isFinite(job.received) && job.received > 0 ? job.received : 0;
    const fraction = Math.max(0, Math.min(1, received / job.size));
    return { determinate: true, fraction, percent: Math.min(100, Math.floor(fraction * 100)) };
  }
  if ((job.state === STATES.TRANSFER_COMPLETE || job.state === STATES.SAVED) && finitePositive(job.size)) {
    return { determinate: true, fraction: 1, percent: 100 };
  }
  return { determinate: false, fraction: null, percent: null };
}

export function recordSample(job, nowMs) {
  if (!job || typeof job !== 'object' || !Number.isFinite(nowMs)) return;
  if (!Array.isArray(job.samples)) job.samples = [];
  const bytes = Number.isFinite(job.received) && job.received > 0 ? job.received : 0;
  const samples = job.samples;
  const last = samples[samples.length - 1];
  if (!last || nowMs - last.t >= 200) samples.push({ t: nowMs, bytes });
  while (samples.length > 2 && nowMs - samples[0].t > 10000) samples.shift();
}

export function speedBytesPerSecond(job, nowMs) {
  if (!job || job.state !== STATES.DOWNLOADING || !Array.isArray(job.samples)) return null;
  const samples = job.samples;
  if (samples.length < 2) return null;
  const last = samples[samples.length - 1];
  if (!Number.isFinite(nowMs) || nowMs - last.t > 4000) return null;
  const windowStart = nowMs - 5000;
  let first = samples[0];
  for (const sample of samples) {
    if (sample.t >= windowStart) { first = sample; break; }
  }
  const elapsed = (last.t - first.t) / 1000;
  if (elapsed < 0.5) return null;
  const delta = last.bytes - first.bytes;
  if (!(delta > 0)) return null;
  const speed = delta / elapsed;
  return Number.isFinite(speed) && speed > 0 ? speed : null;
}

export function etaSeconds(job, nowMs) {
  if (!job || job.state !== STATES.DOWNLOADING || !finitePositive(job.size)) return null;
  const speed = speedBytesPerSecond(job, nowMs);
  if (!speed) return null;
  const remaining = Math.max(0, job.size - (Number.isFinite(job.received) ? job.received : 0));
  if (remaining === 0) return 0;
  const seconds = remaining / speed;
  return Number.isFinite(seconds) && seconds >= 0 ? seconds : null;
}

export function encodeFilenameHeader(name) {
  try { return decodeURIComponent(String(name || '')); } catch { return String(name || ''); }
}

export function normalizeUrl(value) {
  try { return new URL(String(value || '')).href; } catch { return String(value || ''); }
}

export function findDuplicate(jobs, url, prefs, now = Date.now(), windowMs = DUPLICATE_WINDOW_MS) {
  if (!Array.isArray(jobs)) return null;
  const target = normalizeUrl(url);
  const active = jobs.find(job => normalizeUrl(job.url) === target && isActiveState(job.state));
  if (active) return active;
  if ((prefs && prefs.duplicates) === 'allow') return null;
  return jobs.find(job => normalizeUrl(job.url) === target
    && (job.state === STATES.TRANSFER_COMPLETE || job.state === STATES.SAVED)
    && Number.isFinite(job.completedAt)
    && now - job.completedAt < windowMs) || null;
}

export function shouldAutoStart(job, prefs) {
  if (!job || job.state !== STATES.READY || job.needsChoice) return false;
  if (!['file', 'media'].includes(job.kind)) return false;
  if (job.waitingForWifi) return false;
  return prefs?.autoDownload !== false || job.forceAuto === true;
}

export function shouldAutoRetry(job, prefs) {
  if (!job) return false;
  const limit = Number.isInteger(prefs?.retries) ? Math.min(2, Math.max(0, prefs.retries)) : 1;
  return (job.autoRetries || 0) < limit && RETRYABLE_CODES.has(job.errorCode);
}

export function networkStatus(env = globalThis) {
  const nav = env?.navigator || {};
  const conn = nav.connection || nav.mozConnection || nav.webkitConnection || null;
  if (!conn || typeof conn.type !== 'string' || typeof conn.addEventListener !== 'function') {
    return { supported: false, type: null };
  }
  return { supported: true, type: conn.type || null };
}

// True only when the browser exposes a reliable connection type and reports non-Wi-Fi.
export function wifiBlocked(prefs, env = globalThis, job = null) {
  if (!prefs?.wifiOnly) return false;
  if (job?.manualOverride) return false;
  const status = networkStatus(env);
  if (!status.supported || !status.type) return false;
  return !['wifi', 'ethernet'].includes(String(status.type).toLowerCase());
}

export function detectCapabilities(env = globalThis) {
  const nav = env?.navigator || {};
  const connStatus = networkStatus(env);
  const permission = env?.Notification && typeof env.Notification.permission === 'string'
    ? env.Notification.permission
    : 'unsupported';
  let installed = false;
  try {
    installed = !!(nav.standalone === true || (typeof env.matchMedia === 'function'
      && env.matchMedia('(display-mode: standalone)').matches));
  } catch {}
  return {
    serviceWorker: !!nav.serviceWorker,
    notifications: typeof env?.Notification !== 'undefined',
    notificationPermission: permission,
    fileSystemAccess: typeof env?.showSaveFilePicker === 'function',
    backgroundSync: typeof env?.SyncManager !== 'undefined',
    backgroundFetch: !!(nav.serviceWorker && typeof env?.BackgroundFetchManager !== 'undefined'),
    networkType: connStatus.supported,
    wifiOnly: connStatus.supported,
    online: nav.onLine !== false,
    installed,
    webShare: typeof nav.share === 'function',
  };
}
