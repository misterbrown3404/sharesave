import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../../web/theme.js', import.meta.url), 'utf8');

function setup({ systemDark = false, stored = null, readyState = 'complete', deferButton = false } = {}) {
  const root = { dataset: {} };
  const meta = { attrs: {}, setAttribute(name, value) { this.attrs[name] = value; } };
  const button = {
    attrs: {},
    dataset: {},
    handlers: {},
    setAttribute(name, value) { this.attrs[name] = value; },
    addEventListener(type, handler) { this.handlers[type] = handler; },
  };
  const documentHandlers = {};
  const windowHandlers = {};
  const values = stored == null ? {} : { 'ss-theme': stored };
  const localStorage = {
    getItem(key) { return Object.prototype.hasOwnProperty.call(values, key) ? values[key] : null; },
    setItem(key, value) { values[key] = String(value); },
  };
  const media = {
    matches: systemDark,
    listeners: [],
    addEventListener(type, handler) { if (type === 'change') this.listeners.push(handler); },
  };
  const window = {
    matchMedia() { return media; },
    localStorage,
    addEventListener(type, handler) { windowHandlers[type] = handler; },
  };
  const state = { buttonVisible: !deferButton };
  const document = {
    documentElement: root,
    readyState,
    querySelector(selector) { return selector === 'meta[name="theme-color"]' ? meta : null; },
    querySelectorAll(selector) { return selector === '[data-theme-toggle]' && state.buttonVisible ? [button] : []; },
    addEventListener(type, handler) { documentHandlers[type] = handler; },
  };
  vm.runInNewContext(source, { window, document, console });
  return { root, meta, button, media, state, documentHandlers, windowHandlers, values };
}

test('theme defaults to the system preference and reflects it in label and meta', () => {
  const dark = setup({ systemDark: true });
  assert.equal(dark.root.dataset.theme, 'dark');
  assert.equal(dark.meta.attrs.content, '#0f1713');
  assert.equal(dark.button.attrs['aria-label'], 'Switch to light theme');
  assert.equal(dark.button.attrs.title, 'Switch to light theme');

  const light = setup({ systemDark: false });
  assert.equal(light.root.dataset.theme, 'light');
  assert.equal(light.meta.attrs.content, '#f7f8f3');
  assert.equal(light.button.attrs['aria-label'], 'Switch to dark theme');
});

test('theme toggle persists an explicit choice across reloads', () => {
  const env = setup({ systemDark: false });
  env.button.handlers.click();
  assert.equal(env.root.dataset.theme, 'dark');
  assert.equal(env.values['ss-theme'], 'dark');
  assert.equal(env.button.attrs['aria-label'], 'Switch to light theme');
  assert.equal(env.meta.attrs.content, '#0f1713');

  const reload = setup({ systemDark: false, stored: 'dark' });
  assert.equal(reload.root.dataset.theme, 'dark');
  reload.button.handlers.click();
  assert.equal(reload.root.dataset.theme, 'light');
  assert.equal(reload.values['ss-theme'], 'light');
  assert.equal(reload.button.attrs['aria-label'], 'Switch to dark theme');
});

test('system changes apply only without a stored override', () => {
  const env = setup({ systemDark: false });
  env.media.matches = true;
  env.media.listeners.forEach(listener => listener({ matches: true }));
  assert.equal(env.root.dataset.theme, 'dark');

  const pinned = setup({ systemDark: false, stored: 'light' });
  pinned.media.matches = true;
  pinned.media.listeners.forEach(listener => listener({ matches: true }));
  assert.equal(pinned.root.dataset.theme, 'light');
});

test('storage events synchronize theme between tabs and reset to the system fallback', () => {
  const env = setup({ systemDark: true });
  env.windowHandlers.storage({ key: 'ss-theme', newValue: 'light' });
  assert.equal(env.root.dataset.theme, 'light');
  env.windowHandlers.storage({ key: 'ss-theme', newValue: null });
  assert.equal(env.root.dataset.theme, 'dark');
});

test('theme binds after DOMContentLoaded when the document is still loading', () => {
  const env = setup({ systemDark: true, readyState: 'loading', deferButton: true });
  assert.equal(env.root.dataset.theme, 'dark');
  assert.equal(env.button.attrs['aria-label'], undefined);
  env.state.buttonVisible = true;
  env.documentHandlers.DOMContentLoaded();
  assert.equal(env.button.attrs['aria-label'], 'Switch to light theme');
  env.button.handlers.click();
  assert.equal(env.root.dataset.theme, 'light');
});
