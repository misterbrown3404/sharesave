import test from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_SETTINGS, SETTINGS_KEY, HISTORY_KEY, HISTORY_LIMIT,
  RESOLUTIONS, FORMATS, normalizeSettings, loadSettings, saveSettings,
  normalizeHistory, loadHistory, saveHistory, addHistoryEntry,
} from '../../web/settings.js';

function fakeStorage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return {
    getItem: key => (data.has(key) ? data.get(key) : null),
    setItem: (key, value) => { data.set(key, String(value)); },
    removeItem: key => { data.delete(key); },
    dump: () => Object.fromEntries(data),
  };
}

test('default settings have auto download on and conservative limits', () => {
  assert.equal(DEFAULT_SETTINGS.autoDownload, true);
  assert.deepEqual(normalizeSettings(null), { ...DEFAULT_SETTINGS });
  assert.deepEqual(normalizeSettings(undefined), { ...DEFAULT_SETTINGS });
  assert.deepEqual(normalizeSettings([]), { ...DEFAULT_SETTINGS });
  assert.equal(RESOLUTIONS.includes('best'), true);
  assert.equal(RESOLUTIONS.includes('360'), true);
  assert.equal(normalizeSettings({ resolution: '360' }).resolution, '360');
  assert.equal(FORMATS.includes('auto'), true);
});

test('legacy prefs migrate resolution without keeping old auto default', () => {
  const migrated = normalizeSettings({ auto: false, remember: true, prefer: 'compact' });
  assert.equal(migrated.autoDownload, true);
  assert.equal(migrated.resolution, 'compact');
  assert.equal(migrated.remember, true);
  assert.equal(normalizeSettings({ prefer: 'audio' }).resolution, 'audio');
  assert.equal(normalizeSettings({ prefer: 'best' }).resolution, 'best');
  assert.equal(normalizeSettings({ prefer: 'weird' }).resolution, 'best');
  // Explicit new setting wins over legacy migration.
  assert.equal(normalizeSettings({ auto: true, autoDownload: false }).autoDownload, false);
  assert.equal(normalizeSettings({ prefer: 'audio', resolution: '720' }).resolution, '720');
});

test('invalid and out-of-range settings normalize safely', () => {
  const s = normalizeSettings({
    autoDownload: 'yes', notifications: 1, wifiOnly: null, remember: 0,
    resolution: '4k', format: 'AVI', duplicates: 'other',
    maxConcurrent: 99, retries: 9, saveDestination: 'somewhere',
  });
  assert.equal(s.autoDownload, true);
  assert.equal(s.notifications, false);
  assert.equal(s.wifiOnly, false);
  assert.equal(s.remember, true);
  assert.equal(s.resolution, 'best');
  assert.equal(s.format, 'auto');
  assert.equal(s.duplicates, 'skip');
  assert.equal(s.maxConcurrent, 4);
  assert.equal(s.retries, 2);
  assert.equal(s.saveDestination, 'browser');
  const low = normalizeSettings({ maxConcurrent: -3, retries: -2, resolution: '720', format: 'MP4', duplicates: 'allow', saveDestination: 'picker', autoDownload: false });
  assert.equal(low.maxConcurrent, 1);
  assert.equal(low.retries, 0);
  assert.equal(low.resolution, '720');
  assert.equal(low.format, 'mp4');
  assert.equal(low.duplicates, 'allow');
  assert.equal(low.saveDestination, 'picker');
  assert.equal(low.autoDownload, false);
  // Non-integer numbers are not silently rounded into acceptance.
  assert.equal(normalizeSettings({ maxConcurrent: '3', retries: 1.5 }).maxConcurrent, DEFAULT_SETTINGS.maxConcurrent);
  assert.equal(normalizeSettings({ maxConcurrent: '3', retries: 1.5 }).retries, DEFAULT_SETTINGS.retries);
  assert.equal(normalizeSettings({ format: 'audio' }).resolution, 'best');
  assert.equal(normalizeSettings({ format: 'mp3' }).format, 'mp3');
});

test('settings load and save round-trip through storage', () => {
  const storage = fakeStorage();
  assert.deepEqual(loadSettings(storage), { ...DEFAULT_SETTINGS });
  const saved = saveSettings({ ...DEFAULT_SETTINGS, autoDownload: false, resolution: '720', format: 'mp4', notifications: true, wifiOnly: true, duplicates: 'allow', maxConcurrent: 3, retries: 2, saveDestination: 'picker' }, storage);
  assert.equal(saved.resolution, '720');
  assert.deepEqual(loadSettings(storage), saved);
  const raw = JSON.parse(storage.getItem(SETTINGS_KEY));
  assert.equal(raw.autoDownload, false);
  assert.equal(raw.maxConcurrent, 3);
  // Corrupt storage falls back to defaults.
  const corrupt = fakeStorage({ [SETTINGS_KEY]: '{nope' });
  assert.deepEqual(loadSettings(corrupt), { ...DEFAULT_SETTINGS });
  // Storage errors are swallowed.
  const broken = { getItem() { throw new Error('blocked'); }, setItem() { throw new Error('blocked'); } };
  assert.deepEqual(loadSettings(broken), { ...DEFAULT_SETTINGS });
  assert.doesNotThrow(() => saveSettings(DEFAULT_SETTINGS, broken));
});

test('history normalization limits entries and drops untrusted fields', () => {
  assert.deepEqual(normalizeHistory(null), []);
  assert.deepEqual(normalizeHistory({}), []);
  const raw = Array.from({ length: HISTORY_LIMIT + 5 }, (_, i) => ({
    id: `job-${i}`, name: `file-${i}.mp4`, size: 1000 + i, mime: 'video/mp4',
    date: 1700000000000 + i, state: 'transfer_complete', trigger: 'share',
    handoff: 'browser', verified: false, url: 'https://private.example/x',
  }));
  const normalized = normalizeHistory(raw);
  assert.equal(normalized.length, HISTORY_LIMIT);
  assert.equal(normalized[0].name, 'file-0.mp4');
  assert.equal(normalized[0].url, undefined);
  assert.deepEqual(Object.keys(normalized[0]).sort(), ['date', 'handoff', 'id', 'mime', 'name', 'size', 'state', 'trigger', 'verified']);
  const odd = normalizeHistory([
    null, 'x', 3,
    { name: 123, size: -5, date: 'now', state: 'downloading', trigger: 99, handoff: 'weird', verified: 'yes' },
    { name: 'ok.txt', size: 5.6, state: 'saved', handoff: 'picker', verified: true },
  ]);
  assert.equal(odd.length, 2);
  assert.equal(odd[0].name, '123');
  assert.equal(odd[0].size, null);
  assert.equal(odd[0].state, 'transfer_complete');
  assert.equal(odd[0].trigger, 'input');
  assert.equal(odd[0].handoff, null);
  assert.equal(odd[0].verified, false);
  assert.equal(typeof odd[0].date, 'number');
  assert.equal(odd[1].size, 6);
  assert.equal(odd[1].state, 'saved');
  assert.equal(odd[1].handoff, 'picker');
  assert.equal(odd[1].verified, true);
});

test('history persistence and addHistoryEntry honor remember=false and limits', () => {
  const storage = fakeStorage();
  assert.deepEqual(loadHistory(storage), []);
  const entry = { id: 'a', name: 'a.mp4', size: 10, mime: 'video/mp4', date: 1, state: 'transfer_complete', trigger: 'paste', handoff: 'browser', verified: false };
  let log = addHistoryEntry([], entry, true);
  assert.equal(log.length, 1);
  assert.equal(addHistoryEntry(log, entry, false), log);
  log = addHistoryEntry(log, { ...entry, id: 'b', name: 'b.mp4' }, true);
  assert.equal(log[0].id, 'b');
  assert.equal(log[1].id, 'a');
  saveHistory(log, storage);
  const reloaded = loadHistory(storage);
  assert.equal(reloaded.length, 2);
  assert.equal(reloaded[0].name, 'b.mp4');
  // Corrupt history falls back to empty list.
  assert.deepEqual(loadHistory(fakeStorage({ [HISTORY_KEY]: 'not-json' })), []);
  // Missing storage is safe.
  assert.deepEqual(loadSettings(null), { ...DEFAULT_SETTINGS });
  assert.deepEqual(loadHistory(null), []);
});
