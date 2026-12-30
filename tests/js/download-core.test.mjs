import test from 'node:test';
import assert from 'node:assert/strict';
import {
  STATES, STATE_LABELS, LIMIT_BYTES, DUPLICATE_WINDOW_MS,
  canTransition, transition, createJob, isActiveState, isTerminalState, isSlotState,
  stateLabel, stateTone, applyFormat, pickFormat, groupFormats,
  formatBytes, formatSpeed, formatEta, progressFraction,
  recordSample, speedBytesPerSecond, etaSeconds, encodeFilenameHeader,
  findDuplicate, shouldAutoStart, shouldAutoRetry,
  networkStatus, wifiBlocked, detectCapabilities,
} from '../../web/download-core.js';

const videoList = [
  { id: 'a', kind: 'video', ext: 'mp4', height: 1080, width: 1920, filesize: 9_000_000, has_audio: true },
  { id: 'b', kind: 'video', ext: 'webm', height: 720, width: 1280, filesize: 4_000_000, has_audio: true },
  { id: 'c', kind: 'video', ext: 'mp4', height: 480, width: 854, filesize: 2_000_000, has_audio: true },
  { id: 'd', kind: 'audio', ext: 'm4a', height: null, width: null, filesize: 1_000_000, has_video: false, has_audio: true },
];

test('lifecycle labels and states are complete', () => {
  const all = Object.values(STATES);
  assert.equal(all.length, 11);
  for (const state of all) {
    assert.equal(typeof STATE_LABELS[state], 'string');
    assert.ok(STATE_LABELS[state].length > 0);
  }
  assert.equal(STATE_LABELS.not_a_state, undefined);
  assert.equal(stateLabel('queued'), 'Queued');
  assert.equal(stateLabel({ state: STATES.RESOLVING }), 'Resolving source');
  assert.equal(stateLabel({ state: STATES.QUEUED, waitingForWifi: true }), 'Waiting for Wi-Fi');
  assert.equal(stateLabel({ state: STATES.QUEUED, waitingForNetwork: true }), 'Waiting for network');
  assert.equal(stateLabel({ state: STATES.QUEUED, retrying: true }), 'Retrying');
  assert.equal(stateLabel('bogus'), 'Unknown');
});

test('state tones distinguish queued, processing, active, complete and failure', () => {
  assert.equal(stateTone({ state: STATES.DOWNLOADING }), 'active');
  assert.equal(stateTone({ state: STATES.QUEUED }), 'queued');
  for (const state of [STATES.RESOLVING, STATES.VALIDATING, STATES.PROCESSING, STATES.SAVING, STATES.READY]) {
    assert.equal(stateTone({ state }), 'processing');
  }
  assert.equal(stateTone({ state: STATES.TRANSFER_COMPLETE }), 'complete');
  assert.equal(stateTone({ state: STATES.SAVED }), 'complete');
  assert.equal(stateTone({ state: STATES.FAILED }), 'failed');
  assert.equal(stateTone({ state: STATES.CANCELLED }), 'cancelled');
  assert.equal(stateTone({ state: STATES.QUEUED, retrying: true }), 'processing');
  assert.equal(stateTone({ state: STATES.QUEUED, waitingForWifi: true }), 'processing');
});

test('state groups classify active, terminal and slot states', () => {
  assert.ok(isActiveState(STATES.QUEUED));
  assert.ok(isActiveState(STATES.DOWNLOADING));
  assert.ok(!isActiveState(STATES.SAVED));
  assert.ok(isTerminalState(STATES.TRANSFER_COMPLETE));
  assert.ok(isTerminalState(STATES.FAILED));
  assert.ok(!isTerminalState(STATES.READY));
  assert.ok(isSlotState(STATES.RESOLVING));
  assert.ok(isSlotState(STATES.DOWNLOADING));
  assert.ok(isSlotState(STATES.SAVING));
  assert.ok(!isSlotState(STATES.QUEUED));
  assert.ok(!isSlotState(STATES.READY));
});

test('transition enforces valid edges and patches fields', () => {
  const job = createJob({ url: 'https://example.com/a.bin', id: 'job-1', now: 10 });
  assert.equal(job.state, STATES.QUEUED);
  assert.equal(job.host, 'example.com');
  assert.equal(job.resolved, false);
  assert.equal(job.received, 0);
  transition(job, STATES.RESOLVING, { attempt: 1 }, 20);
  assert.equal(job.state, STATES.RESOLVING);
  assert.equal(job.attempt, 1);
  assert.equal(job.updatedAt, 20);
  assert.throws(() => transition(job, STATES.DOWNLOADING), /Invalid download state/);
  assert.equal(canTransition(STATES.READY, STATES.QUEUED), true);
  assert.equal(canTransition(STATES.SAVED, STATES.QUEUED), true);
  assert.equal(canTransition(STATES.CANCELLED, STATES.DOWNLOADING), false);
});

test('a complete lifecycle path is valid', () => {
  const job = createJob({ url: 'https://example.com/a.mp4' });
  for (const next of [STATES.RESOLVING, STATES.VALIDATING, STATES.READY, STATES.PROCESSING, STATES.DOWNLOADING, STATES.SAVING, STATES.TRANSFER_COMPLETE]) {
    assert.doesNotThrow(() => transition(job, next));
  }
  assert.equal(job.state, STATES.TRANSFER_COMPLETE);
  assert.doesNotThrow(() => transition(job, STATES.QUEUED));
  for (const next of [STATES.RESOLVING, STATES.VALIDATING, STATES.READY, STATES.QUEUED, STATES.RESOLVING, STATES.VALIDATING, STATES.READY, STATES.PROCESSING, STATES.DOWNLOADING, STATES.FAILED, STATES.QUEUED]) {
    assert.doesNotThrow(() => transition(job, next));
  }
});

test('pickFormat chooses best, capped resolutions, compact and audio honestly', () => {
  assert.equal(pickFormat(videoList, { resolution: 'best' }).id, 'a');
  assert.equal(pickFormat(videoList, { resolution: '1080' }).id, 'a');
  assert.equal(pickFormat(videoList, { resolution: '720' }).id, 'b');
  assert.equal(pickFormat(videoList, { resolution: '480' }).id, 'c');
  const lowList = [...videoList, { id: 'e', kind: 'video', ext: 'mp4', height: 360, width: 640, filesize: 3_000_000, has_audio: true }];
  assert.equal(pickFormat(lowList, { resolution: '360' }).id, 'e');
  assert.equal(pickFormat(videoList, { resolution: '360' }).id, 'c');
  assert.equal(pickFormat(videoList, { resolution: 'compact' }).id, 'd');
  assert.equal(pickFormat(videoList, { resolution: 'audio' }).id, 'd');
  assert.equal(pickFormat(videoList, { prefer: 'audio' }).id, 'd');
  assert.equal(pickFormat(videoList, { resolution: 'best', format: 'webm' }).id, 'b');
  assert.equal(pickFormat(videoList, { resolution: 'best', format: 'mov' }).id, 'a');
});

test('pickFormat falls back without inventing unavailable preferences', () => {
  // 240p request with only 1080/720/480 listed: chooses the smallest listed.
  assert.equal(pickFormat(videoList, { resolution: '240' }).id, 'c');
  // No audio-only listed: audio preference falls back to the listed pool.
  const noAudio = videoList.filter(f => f.kind !== 'audio');
  assert.equal(pickFormat(noAudio, { resolution: 'audio' }).id, 'a');
  // Unavailable format falls back to resolution pool.
  assert.equal(pickFormat(videoList, { resolution: '720', format: 'mp3' }).id, 'b');
  // Selected format honored for best.
  assert.equal(pickFormat(videoList, { resolution: 'best' }, 'c').id, 'c');
  // No formats -> null.
  assert.equal(pickFormat([], { resolution: 'best' }), null);
  assert.equal(pickFormat([{ foo: 'bar' }], {}), null);
});

test('pickFormat compact without sizes picks smallest dimensions', () => {
  const unknown = [
    { id: 'x', kind: 'video', height: 1080, width: 1920, filesize: null },
    { id: 'y', kind: 'video', height: 480, width: 854, filesize: null },
    { id: 'z', kind: 'video', height: 720, width: 1280, filesize: null },
  ];
  assert.equal(pickFormat(unknown, { resolution: 'compact' }).id, 'y');
});

test('groupFormats groups video, merged, audio and unknown kinds honestly', () => {
  const formats = [
    { id: 'v', kind: 'video', label: 'Video' },
    { id: 'm', kind: 'merged', label: 'Merged' },
    { id: 'a', kind: 'audio', label: 'Audio' },
    { id: 'o', kind: 'weird', label: 'Other' },
  ];
  const groups = groupFormats(formats);
  assert.deepEqual(groups.map(g => g.kind), ['video', 'merged', 'audio', 'other']);
  assert.deepEqual(groups.map(g => g.formats.map(f => f.id)), [['v'], ['m'], ['a'], ['o']]);
  assert.deepEqual(groupFormats([{ id: 'a', kind: 'audio' }]).map(g => g.kind), ['audio']);
  assert.deepEqual(groupFormats([]), []);
  assert.deepEqual(groupFormats(null), []);
});

test('createJob includes honest thumbnail state fields', () => {
  const job = createJob({ url: 'https://youtu.be/mFNnA20hBc4' });
  assert.equal(job.thumbnail, null);
  assert.equal(job.thumbnailSrc, null);
  assert.equal(job.thumbnailState, 'idle');
});

test('applyFormat copies format metadata onto a job', () => {
  const job = createJob({ url: 'https://example.com/v' });
  applyFormat(job, { id: 'b', label: '720p WebM', ext: 'webm', name: 'video.webm', mime: 'video/webm', filesize: 4000, requires_merge: true });
  assert.equal(job.format_id, 'b');
  assert.equal(job.format_label, '720p WebM');
  assert.equal(job.ext, 'webm');
  assert.equal(job.name, 'video.webm');
  assert.equal(job.mime, 'video/webm');
  assert.equal(job.size, 4000);
  assert.equal(job.requires_merge, true);
  applyFormat(job, { id: 'c', filesize: null });
  assert.equal(job.size, null);
  assert.equal(job.format_label, 'c');
  assert.equal(job.name, 'video.webm');
  assert.equal(job.mime, 'video/webm');
  applyFormat(job, null);
  assert.equal(job.format_id, 'c');
});

test('byte, speed and ETA formatters are honest for unknown or stale values', () => {
  assert.equal(formatBytes(null), 'Unknown size');
  assert.equal(formatBytes(-1), 'Unknown size');
  assert.equal(formatBytes(0), '0 B');
  assert.equal(formatBytes(1023), '1023 B');
  assert.equal(formatBytes(1024), '1.0 KB');
  assert.equal(formatBytes(1024 * 1024), '1.0 MB');
  assert.equal(formatBytes(5 * 1024 * 1024), '5.0 MB');
  assert.equal(formatBytes(1024 ** 3), '1.00 GB');
  assert.equal(formatSpeed(null), '');
  assert.equal(formatSpeed(0), '');
  assert.equal(formatSpeed(1024), '1.0 KB/s');
  assert.equal(formatEta(null), '');
  assert.equal(formatEta(-1), '');
  assert.equal(formatEta(0.4), '<1s');
  assert.equal(formatEta(12), '12s');
  assert.equal(formatEta(60), '1m');
  assert.equal(formatEta(65), '1m 5s');
  assert.equal(formatEta(3600), '1h 0m');
  assert.equal(formatEta(86401), '');
  assert.equal(encodeFilenameHeader('caf%C3%A9.txt'), 'café.txt');
  assert.equal(encodeFilenameHeader('bad%E0%A4%A.txt'), 'bad%E0%A4%A.txt');
});

test('progress is determinate only with real size and received bytes', () => {
  const unknown = { state: STATES.DOWNLOADING, size: null, received: 100 };
  assert.deepEqual(progressFraction(unknown), { determinate: false, fraction: null, percent: null });
  const partial = { state: STATES.DOWNLOADING, size: 1000, received: 250 };
  assert.deepEqual(progressFraction(partial), { determinate: true, fraction: 0.25, percent: 25 });
  const over = { state: STATES.DOWNLOADING, size: 1000, received: 1200 };
  assert.equal(progressFraction(over).percent, 100);
  const complete = { state: STATES.TRANSFER_COMPLETE, size: 1000, received: 1000 };
  assert.deepEqual(progressFraction(complete), { determinate: true, fraction: 1, percent: 100 });
  const noSize = { state: STATES.TRANSFER_COMPLETE, size: null, received: 1000 };
  assert.equal(progressFraction(noSize).determinate, false);
  const processing = { state: STATES.PROCESSING, size: 1000, received: 0 };
  assert.equal(progressFraction(processing).determinate, false);
  assert.equal(progressFraction(null).determinate, false);
});

test('speed and ETA use a rolling sample window and avoid fabricated values', () => {
  const job = { state: STATES.DOWNLOADING, size: 10_000, received: 0, samples: [] };
  recordSample(job, 0);
  job.received = 1000; recordSample(job, 1000);
  job.received = 2000; recordSample(job, 2000);
  job.received = 3000; recordSample(job, 3000);
  const speed = speedBytesPerSecond(job, 3000);
  assert.ok(speed > 900 && speed < 1100, `unexpected speed ${speed}`);
  const eta = etaSeconds(job, 3000);
  assert.ok(eta > 6 && eta < 8, `unexpected eta ${eta}`);
  // Stale samples stop reporting speed.
  assert.equal(speedBytesPerSecond(job, 8000), null);
  // Unknown size has no ETA even with speed.
  const unknownSize = { ...job, size: null };
  assert.equal(etaSeconds(unknownSize, 3000), null);
  // No samples or negative delta -> no speed.
  assert.equal(speedBytesPerSecond({ state: STATES.DOWNLOADING, samples: [] }, 0), null);
  assert.equal(speedBytesPerSecond({ state: STATES.DOWNLOADING, samples: [{ t: 0, bytes: 100 }, { t: 1000, bytes: 100 }] }, 1000), null);
  assert.equal(speedBytesPerSecond({ state: STATES.READY, samples: job.samples }, 3000), null);
});

test('recordSample throttles and prunes old samples', () => {
  const job = { received: 0, samples: [] };
  recordSample(job, 0);
  job.received = 1; recordSample(job, 100);
  assert.equal(job.samples.length, 1);
  job.received = 2; recordSample(job, 300);
  assert.equal(job.samples.length, 2);
  job.received = 3; recordSample(job, 12000);
  assert.ok(job.samples.length <= 2);
  assert.equal(job.samples.at(-1).bytes, 3);
  recordSample(job, NaN);
  assert.equal(job.samples.at(-1).bytes, 3);
});

test('duplicate detection reuses active jobs and honors window/preferences', () => {
  const now = 1_000_000;
  const active = { id: 'a', url: 'https://example.com/file.txt', state: STATES.DOWNLOADING };
  assert.equal(findDuplicate([active], 'https://example.com/file.txt', { duplicates: 'skip' }, now), active);
  // Active duplicates always reused even when allow is set.
  assert.equal(findDuplicate([active], 'https://example.com/file.txt', { duplicates: 'allow' }, now), active);
  const recent = { id: 'b', url: 'https://example.com/file.txt', state: STATES.TRANSFER_COMPLETE, completedAt: now - 1000 };
  assert.equal(findDuplicate([recent], 'https://example.com/file.txt', { duplicates: 'skip' }, now), recent);
  assert.equal(findDuplicate([recent], 'https://example.com/file.txt', { duplicates: 'allow' }, now), null);
  assert.equal(findDuplicate([recent], 'https://example.com/file.txt', { duplicates: 'skip' }, now + DUPLICATE_WINDOW_MS + 1), null);
  assert.equal(findDuplicate([recent], 'https://example.com/other.txt', { duplicates: 'skip' }, now), null);
  // Normalizes trivial URL differences.
  assert.equal(findDuplicate([active], 'https://example.com/file.txt', { duplicates: 'skip' }, now), active);
  assert.equal(findDuplicate([], 'https://example.com/', {}, now), null);
});

test('auto start respects preference, shared force, choices and Wi-Fi wait', () => {
  const base = { state: STATES.READY, kind: 'file', needsChoice: false, waitingForWifi: false, forceAuto: false };
  assert.equal(shouldAutoStart(base, { autoDownload: true }), true);
  assert.equal(shouldAutoStart(base, { autoDownload: false }), false);
  assert.equal(shouldAutoStart({ ...base, forceAuto: true }, { autoDownload: false }), true);
  assert.equal(shouldAutoStart({ ...base, needsChoice: true }, { autoDownload: true }), false);
  assert.equal(shouldAutoStart({ ...base, waitingForWifi: true }, { autoDownload: true }), false);
  assert.equal(shouldAutoStart({ ...base, kind: 'choices' }, { autoDownload: true }), false);
  assert.equal(shouldAutoStart({ ...base, state: STATES.QUEUED }, { autoDownload: true }), false);
  assert.equal(shouldAutoStart(null, {}), false);
});

test('auto retry only covers retryable codes and respects limit', () => {
  const job = { autoRetries: 0, errorCode: 'network_interrupted' };
  assert.equal(shouldAutoRetry(job, { retries: 1 }), true);
  assert.equal(shouldAutoRetry(job, { retries: 0 }), false);
  assert.equal(shouldAutoRetry({ ...job, autoRetries: 1 }, { retries: 1 }), false);
  assert.equal(shouldAutoRetry({ ...job, autoRetries: 1 }, { retries: 2 }), true);
  assert.equal(shouldAutoRetry({ ...job, errorCode: 'file_too_large' }, { retries: 2 }), false);
  assert.equal(shouldAutoRetry({ ...job, errorCode: 'offline' }, { retries: 2 }), true);
  assert.equal(shouldAutoRetry(null, { retries: 2 }), false);
});

test('Wi-Fi gating requires reliable browser connection detection', () => {
  const wifiEnv = { navigator: { connection: { type: 'wifi', addEventListener() {} } } };
  const cellEnv = { navigator: { connection: { type: 'cellular', addEventListener() {} } } };
  const unsupportedEnv = { navigator: {} };
  assert.deepEqual(networkStatus(wifiEnv), { supported: true, type: 'wifi' });
  assert.deepEqual(networkStatus(unsupportedEnv), { supported: false, type: null });
  assert.equal(wifiBlocked({ wifiOnly: true }, wifiEnv), false);
  assert.equal(wifiBlocked({ wifiOnly: true }, cellEnv), true);
  assert.equal(wifiBlocked({ wifiOnly: true }, cellEnv, { manualOverride: true }), false);
  // Unsupported connection APIs never block a download.
  assert.equal(wifiBlocked({ wifiOnly: true }, unsupportedEnv), false);
  assert.equal(wifiBlocked({ wifiOnly: false }, cellEnv), false);
  assert.equal(wifiBlocked({ wifiOnly: true }, { navigator: { connection: { type: 'ethernet', addEventListener() {} } } }), false);
});

test('capability detection reports only real APIs', () => {
  const none = detectCapabilities({ navigator: { onLine: true } });
  assert.equal(none.serviceWorker, false);
  assert.equal(none.notifications, false);
  assert.equal(none.fileSystemAccess, false);
  assert.equal(none.wifiOnly, false);
  assert.equal(none.online, true);
  assert.equal(none.notificationPermission, 'unsupported');

  const rich = detectCapabilities({
    navigator: {
      onLine: false,
      serviceWorker: {},
      share() {},
      standalone: true,
      connection: { type: 'wifi', addEventListener() {} },
    },
    Notification: { permission: 'granted' },
    showSaveFilePicker() {},
    SyncManager: function SyncManager() {},
    BackgroundFetchManager: function BackgroundFetchManager() {},
  });
  assert.equal(rich.serviceWorker, true);
  assert.equal(rich.notifications, true);
  assert.equal(rich.notificationPermission, 'granted');
  assert.equal(rich.fileSystemAccess, true);
  assert.equal(rich.backgroundSync, true);
  assert.equal(rich.backgroundFetch, true);
  assert.equal(rich.networkType, true);
  assert.equal(rich.wifiOnly, true);
  assert.equal(rich.online, false);
  assert.equal(rich.installed, true);
  assert.equal(rich.webShare, true);
});

test('limit and duplicate window constants match the server contract', () => {
  assert.equal(LIMIT_BYTES, 32 * 1024 * 1024);
  assert.equal(DUPLICATE_WINDOW_MS, 5 * 60 * 1000);
});
