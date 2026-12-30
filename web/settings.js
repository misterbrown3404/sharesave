// Local-only settings and download history persistence.

export const SETTINGS_KEY = 'ss-prefs';
export const HISTORY_KEY = 'ss-history';
export const HISTORY_LIMIT = 100;

export const DEFAULT_SETTINGS = Object.freeze({
  autoDownload: true,
  resolution: 'best',
  format: 'auto',
  notifications: false,
  wifiOnly: false,
  duplicates: 'skip',
  remember: true,
  maxConcurrent: 2,
  retries: 1,
  saveDestination: 'browser',
});

export const RESOLUTIONS = Object.freeze(['best', '1080', '720', '480', '360', 'compact', 'audio']);
export const FORMATS = Object.freeze(['auto', 'mp4', 'webm', 'm4a', 'mp3', 'ogg']);

function bool(value, fallback) {
  return typeof value === 'boolean' ? value : fallback;
}

export function normalizeSettings(raw) {
  const source = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {};
  // Migrate the previous ss-prefs shape ({auto, prefer}). The old `auto`
  // preference defaulted off; Smart Auto Download now defaults on for shared
  // links and can be disabled explicitly with `autoDownload`.
  let resolution = source.resolution;
  if (resolution === undefined) {
    if (source.prefer === 'audio') resolution = 'audio';
    else if (source.prefer === 'compact') resolution = 'compact';
    else resolution = DEFAULT_SETTINGS.resolution;
  }
  if (!RESOLUTIONS.includes(resolution)) resolution = DEFAULT_SETTINGS.resolution;
  const format = FORMATS.includes(String(source.format || '').toLowerCase())
    ? String(source.format).toLowerCase()
    : (source.prefer === 'audio' ? 'auto' : DEFAULT_SETTINGS.format);
  const maxConcurrent = Number.isInteger(source.maxConcurrent)
    ? Math.min(4, Math.max(1, source.maxConcurrent))
    : DEFAULT_SETTINGS.maxConcurrent;
  const retries = Number.isInteger(source.retries)
    ? Math.min(2, Math.max(0, source.retries))
    : DEFAULT_SETTINGS.retries;
  return {
    autoDownload: bool(source.autoDownload, DEFAULT_SETTINGS.autoDownload),
    resolution,
    format,
    notifications: bool(source.notifications, DEFAULT_SETTINGS.notifications),
    wifiOnly: bool(source.wifiOnly, DEFAULT_SETTINGS.wifiOnly),
    duplicates: source.duplicates === 'allow' ? 'allow' : 'skip',
    remember: bool(source.remember, DEFAULT_SETTINGS.remember),
    maxConcurrent,
    retries,
    saveDestination: source.saveDestination === 'picker' ? 'picker' : 'browser',
  };
}

export function loadSettings(storage = globalThis.localStorage) {
  try {
    const text = storage?.getItem(SETTINGS_KEY);
    if (!text) return { ...DEFAULT_SETTINGS };
    return normalizeSettings(JSON.parse(text));
  } catch {
    return { ...DEFAULT_SETTINGS };
  }
}

export function saveSettings(settings, storage = globalThis.localStorage) {
  const normalized = normalizeSettings(settings);
  try { storage?.setItem(SETTINGS_KEY, JSON.stringify(normalized)); } catch {}
  return normalized;
}

export function normalizeHistory(raw) {
  if (!Array.isArray(raw)) return [];
  const allowedStates = new Set(['transfer_complete', 'saved', 'failed', 'cancelled']);
  const entries = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const state = allowedStates.has(item.state) ? item.state : 'transfer_complete';
    const size = Number.isFinite(item.size) && item.size >= 0 ? Math.round(item.size) : null;
    entries.push({
      id: typeof item.id === 'string' ? item.id.slice(0, 80) : null,
      name: String(item.name || 'download').slice(0, 200),
      size,
      mime: typeof item.mime === 'string' ? item.mime.slice(0, 100) : null,
      date: Number.isFinite(item.date) ? item.date : Date.now(),
      state,
      trigger: typeof item.trigger === 'string' ? item.trigger.slice(0, 24) : 'input',
      handoff: item.handoff === 'picker' ? 'picker' : (item.handoff === 'browser' ? 'browser' : null),
      verified: item.verified === true,
    });
    if (entries.length >= HISTORY_LIMIT) break;
  }
  return entries;
}

export function loadHistory(storage = globalThis.localStorage) {
  try {
    const text = storage?.getItem(HISTORY_KEY);
    if (!text) return [];
    return normalizeHistory(JSON.parse(text));
  } catch {
    return [];
  }
}

export function saveHistory(history, storage = globalThis.localStorage) {
  const normalized = normalizeHistory(history);
  try { storage?.setItem(HISTORY_KEY, JSON.stringify(normalized)); } catch {}
  return normalized;
}

export function addHistoryEntry(history, entry, remember = true) {
  if (!remember) return history;
  const normalized = normalizeHistory([entry, ...(Array.isArray(history) ? history : [])]);
  return normalized;
}
