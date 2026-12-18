const $ = s => document.querySelector(s), main = $('#main');
const read = (key, fallback) => { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } };
const write = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} };
const storedPrefs = read('ss-prefs', {});
let prefs = { auto: false, remember: true, prefer: 'best', ...(storedPrefs && typeof storedPrefs === 'object' ? storedPrefs : {}) };
if (!['best', 'compact', 'audio'].includes(prefs.prefer)) prefs.prefer = 'best';
let history = read('ss-history', []), job = null, controller, installPrompt, toastTimer;
let setup = /iPhone|iPad/.test(navigator.userAgent) ? 'iPhone' : /Android/.test(navigator.userAgent) ? 'Android' : 'Desktop';
const escape = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const bytes = n => n == null ? 'Unknown size' : n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`;
const urlFrom = s => {
  const m = String(s).match(/https?:\/\/[^\s<>"']+/i);
  if (!m) throw Error('Enter a valid HTTPS link.');
  const u = new URL(m[0]);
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
const makeError = (message, code) => { const e = Error(message); if (code) e.code = code; return e; };
const formatDuration = s => {
  if (s == null || !isFinite(s) || s < 0) return '';
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = String(s % 60).padStart(2, '0');
  return h ? `${h}:${String(m).padStart(2, '0')}:${sec}` : `${m}:${sec}`;
};
const go = p => { if (location.hash === `#${p}`) render(); else location.hash = p; };
function toast(t) {
  $('#toast').textContent = t;
  $('#toast').classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $('#toast').classList.remove('show'), 3500);
}
function page(tag, title, desc, content) {
  return `<section class="page"><div class="eyebrow">${tag}</div><h1>${title}</h1><p class="lede">${desc}</p>${content}</section>`;
}
function pickFormat(formats = [], prefer = 'best', selected = null) {
  if (!formats.length) return null;
  if (prefer === 'audio') {
    const audio = formats.filter(f => f.kind === 'audio' || (!f.has_video && f.has_audio));
    if (audio.length) return audio[0];
  }
  if (prefer === 'compact') {
    const known = formats.filter(f => Number.isFinite(f.filesize) && f.filesize > 0)
      .sort((a, b) => a.filesize - b.filesize || (a.requires_merge ? 1 : 0) - (b.requires_merge ? 1 : 0) || (a.height || 0) - (b.height || 0));
    if (known.length) return known[0];
    return formats.slice().sort((a, b) => (a.height || 0) - (b.height || 0) || (a.width || 0) - (b.width || 0) || (a.filesize ?? Infinity) - (b.filesize ?? Infinity))[0];
  }
  return formats.find(f => f.id === selected) || formats[0];
}
function applyFormat(format) {
  if (!format || !job) return;
  job.format_id = format.id;
  job.selected = format.id;
  job.format_label = format.label;
  job.name = format.name || job.name;
  job.mime = format.mime || job.mime;
  job.size = format.filesize ?? null;
  job.ext = format.ext;
  job.requires_merge = !!format.requires_merge;
}
function formatMeta(j) {
  const parts = [j.format_label || j.name || ''];
  if (j.name) parts.push(`saves as ${j.name}`);
  if (j.requires_merge) parts.push('merged on server');
  return parts.filter(Boolean).join(' · ');
}
function home() {
  return `<section class="hero"><div><div class="eyebrow">A simpler way to save</div><h1>Keep what<br> <em>matters.</em></h1><p class="lede">From videos to documents, save permitted files and public media from the web. Less copying, fewer tabs, more time for everything else.</p><form id="resolve" class="formbox"><input id="link" aria-label="File or media link" placeholder="Paste a link or share URL" autocomplete="off" required><button class="paste" type="button" id="paste">↳ Paste</button><button class="primary" type="submit">Get file ↗</button></form><p class="micro">No account required · Direct files, public Mastodon attachments, and public extractable media pages.<br>Protected, private, DRM and login-only sources are not supported. Only download material you have permission to save.</p></div><div class="visual" aria-hidden="true"><div class="orbit"></div><div class="orbit two"></div><div class="core">↓</div><div class="float f1"><span>▶</span> Video</div><div class="float f2"><span>♫</span> Audio</div><div class="float f3"><span>▤</span> Documents</div><div class="float f4"><span>▧</span> Images</div><div class="visual-label">ONE LINK · LESS FRICTION</div></div></section><div class="strip"><strong>Direct files &amp; permitted public media</strong>${['MP4', 'MP3', 'PDF', 'ZIP', 'JPG', 'PNG'].map(x => `<span class="pill">${x}</span>`).join('')}</div><section class="section"><div class="section-head"><div><div class="eyebrow">How it works</div><h2>Three steps. That's it.</h2></div><span class="micro">Designed for everyday use.</span></div><div class="cards">${[['01', 'Share or paste', 'Send a permitted link from your share menu on supported devices, or paste it here.'], ['02', 'Choose and check', 'We inspect direct files, extract public media details and formats where supported, or let you pick a public Mastodon attachment.'], ['03', 'Save it', 'Download to your device using the browser. Your browser controls the final save location.']].map(([n, t, d]) => `<article class="card"><span class="num">${n}</span><h3>${t}</h3><p>${d}</p></article>`).join('')}</div></section><aside class="banner"><div><h2>Make saving second nature.</h2><p>Set up ShareSave for your device and skip the copy-paste routine.</p></div><button class="primary lime" data-go="setup">Set up my device ↗</button></aside>`;
}
function download() {
  if (!job) return page('Download', 'Ready when you are.', 'Add a link to get started.', `<button class="primary" data-go="home">Add a link</button>`);
  const j = job;
  const heading = j.kind === 'media' && j.title ? j.title : (j.name || 'Your file');
  const metaLine = j.kind === 'media'
    ? [j.platform_label || 'Web media', j.uploader, j.duration ? formatDuration(j.duration) : null].filter(Boolean).join(' · ')
    : [j.host, j.size != null ? bytes(j.size) : null].filter(Boolean).join(' · ');
  const statusLabel = j.state === 'saved' ? 'Handed to browser' : j.state === 'checking' ? 'Inspecting' : j.state === 'receiving' ? 'Receiving' : j.state === 'choices' ? 'Choose attachment' : j.state === 'ready' ? (j.kind === 'media' ? 'Choose format' : 'Ready') : j.state === 'error' ? 'Failed' : 'Unknown';
  const icon = j.state === 'error' ? '!' : j.state === 'saved' ? '✓' : j.state === 'choices' ? '?' : '↓';
  let content = `<article class="card ${j.state === 'error' ? 'error' : ''}"><div class="row"><div class="fileline"><span class="num">${icon}</span><div><strong>${escape(heading)}</strong><small>${escape(metaLine)}${j.state === 'saved' && j.kind === 'media' && j.name ? ' · ' + escape(j.name) : ''}${j.size != null && j.kind === 'media' && j.state === 'saved' ? ' · ' + bytes(j.size) : ''}</small></div></div><span class="status">${escape(statusLabel)}</span></div>`;
  if (j.state === 'checking' || j.state === 'receiving') {
    const indeterminate = !(j.state === 'receiving' && j.size > 0);
    const bar = indeterminate
      ? `<div class="bar"><span></span></div>`
      : `<progress class="bar" max="${j.size}" value="${Math.min(j.received || 0, j.size)}" aria-label="Transfer progress"></progress>`;
    content += `${bar}<p class="progress" role="status">${j.state === 'checking' ? 'Checking the source and available formats…' : `Receiving file data: ${bytes(j.received || 0)}${j.size != null ? ' of ' + bytes(j.size) : ''}`}</p><button class="quiet" id="cancel">Cancel</button>`;
  }
  if (j.state === 'choices') {
    content += `<p class="micro">Public Mastodon media found. Choose an attachment you have permission to save.</p><div class="choices">${(j.options || []).map((o, i) => `<button class="choice" data-option="${i}"><strong>${escape(o.type)}</strong><span>${escape(o.description || `Attachment ${i + 1}`)}</span><span aria-hidden="true">↗</span></button>`).join('')}</div>`;
  }
  if (j.state === 'ready') {
    if (j.kind === 'media') {
      const options = (j.formats || []).map(f => `<option value="${escape(f.id)}" ${f.id === j.format_id ? 'selected' : ''}>${escape(f.label)}</option>`).join('');
      content += `<div class="formatbox"><label for="format">Media format</label><select id="format" class="field">${options}</select><small id="format-meta">${escape(formatMeta(j))}</small></div>`;
      content += `<p class="micro">Confirm you have permission to download this media. ${j.ffmpeg ? '' : 'Merged video + audio formats are unavailable on this server. '}Your browser may ask where to save it.</p>`;
    } else {
      content += `<p class="micro">Confirm you have permission to download this file. Your browser may ask where to save it.</p>`;
    }
    content += `<div class="actions"><button class="primary" id="save">Download file ↓</button><button class="quiet" data-go="home">Different link</button></div>`;
  }
  if (j.state === 'saved') {
    content += `<p class="micro">The file was received and handed to your browser. Check your browser's downloads for the final save status.</p><div class="actions"><button class="primary" data-go="home">Download another</button><button class="quiet" data-go="library">View history</button></div>`;
  }
  if (j.state === 'error') {
    content += `<p role="alert" class="progress">${escape(j.error)}</p><div class="actions">${j.url ? '<button class="primary" id="retry">Inspect again</button>' : ''}<button class="${j.url ? 'quiet' : 'primary'}" data-go="home">Try another link</button><button class="quiet" data-go="setup">Device help</button></div>`;
  }
  const title = j.state === 'saved' ? 'On its way to your device.' : j.state === 'error' ? 'We couldn’t get that file.' : j.state === 'choices' ? 'Pick an attachment.' : 'Your next download.';
  return page('Download workspace', title, 'Real file transfers, with clear status at every step.', content + '</article>');
}
function library() {
  return page('Your space', 'Download history.', 'History is stored on this device. It is not a guarantee that a file was saved.', `<article class="card">${history.length ? `<div class="row"><strong>${history.length} recent files</strong><button class="quiet" id="clear">Clear history</button></div>${history.map(h => `<div class="row history-row"><div class="fileline"><span class="num">↓</span><div><strong>${escape(h.name)}</strong><small>${bytes(h.size)} · ${escape(new Date(h.date).toLocaleDateString())}</small></div></div><span class="status">Handed to browser</span></div>`).join('')}` : `<div class="empty"><span class="num">↓</span><h3>No downloads yet</h3><p>Files you download will appear here if history is enabled.</p><button class="primary" data-go="home">Find your first file</button></div>`}</article>`);
}
function setupPage() {
  const instructions = setup === 'Android'
    ? `<h3>Install the Android PWA</h3><ol class="steps"><li>Open this website in Chrome on Android over HTTPS.</li><li>Choose Install app or Add to Home screen.</li><li>Share a permitted link and choose ShareSave if it appears.</li><li>Confirm or enable auto-download in Settings.</li></ol><button class="primary" id="install">Install app</button><p class="micro">Share target support depends on browser and installation. This build still needs physical device testing.</p>`
    : setup === 'iPhone'
      ? `<h3>Use the iPhone Shortcut</h3><ol class="steps"><li>Open the <a href="/ios"><strong>iPhone Shortcut guide</strong></a> on your iPhone.</li><li>Install the server-configured iCloud Shortcut if the operator has published one, or build it from the exact action sequence listed there.</li><li>Enable <strong>Show in Share Sheet</strong> for URLs.</li><li>Share a permitted public link and let the Shortcut save photos/videos to Photos or other files to Files.</li></ol><p class="micro">The Shortcut calls <code>/api/shortcut/download</code> and iOS performs the save. ShareSave stages the file and cannot verify the final Photos or Files save. Physical-iPhone testing is still required; no iCloud shortcut link is invented by the app.</p>`
      : `<h3>Use ShareSave in your browser</h3><ol class="steps"><li>Bookmark this site or install it from a supported browser.</li><li>Copy a permitted direct file or public media link.</li><li>Open ShareSave and press Paste.</li></ol><button class="primary" id="install">Install if supported</button><p class="micro">A desktop extension is planned, not included.</p>`;
  return page('Device setup', 'One step closer.', 'Choose your device to see the available setup route.', `<div class="tabs">${['Android', 'iPhone', 'Desktop'].map(x => `<button class="quiet ${setup === x ? 'selected' : ''}" data-device="${x}">${x}</button>`).join('')}</div><article class="card">${instructions}</article>`);
}
function settings() {
  const formatOptions = [['best', 'Best available'], ['compact', 'Smallest listed'], ['audio', 'Audio only when available']]
    .map(([value, label]) => `<option value="${value}" ${prefs.prefer === value ? 'selected' : ''}>${label}</option>`).join('');
  return page('Preferences', 'Make it yours.', 'Settings are kept locally on this browser.', `<article class="card"><label class="row setting"><div><strong>Auto-download shared links</strong><small>Opt in to immediate transfer when a shared link resolves to a direct file or an extractable media page. Multi-attachment Mastodon posts still ask you to choose.</small></div><input id="auto" type="checkbox" ${prefs.auto ? 'checked' : ''}></label><label class="row setting"><div><strong>Preferred format for extracted media</strong><small>Used as the default format on media pages and for automatic downloads. You can still choose another listed format before saving.</small></div><select id="prefer" class="field" aria-label="Preferred format">${formatOptions}</select></label><label class="row setting"><div><strong>Remember downloads</strong><small>Keep filenames, sizes and dates on this device.</small></div><input id="remember" type="checkbox" ${prefs.remember ? 'checked' : ''}></label><p class="micro">Browser permissions and save dialogs cannot be overridden by this site.</p></article>`);
}
function privacy() {
  return page('Privacy & limits', 'Your files. Your choice.', 'This build processes permitted direct files, public Mastodon status attachments, and public media pages resolved through its extractor.', `<article class="card"><h3>What this build does</h3><p>Links are sent to the server for inspection. Direct files are streamed through the server (maximum 32 MiB) without server storage. Extractable public media pages are resolved with yt-dlp, downloaded to a temporary server file (maximum 32 MiB), validated, streamed to your browser, and deleted after the request. The iPhone Shortcut endpoint stages one validated file (maximum 32 MiB) in a private temporary directory and returns a short-lived, single-use download link bound to the requesting client; the staged file is deleted after download or when the link expires. History stores filenames, sizes and dates locally if enabled.</p><h3>What it does not do</h3><p>No private or authenticated content, cookie or browser-profile access, DRM bypass, playlists, live streams, silent gallery access, background clipboard monitoring, or executable/active files. Instagram, TikTok, Reddit and some other platforms currently require login or block server requests; the app reports that instead of offering a download. Platform coverage and its limits are documented in the project's platform evaluation. The production privacy notice and operational security review are still pending.</p></article>`);
}
function render() {
  const p = location.hash.slice(1) || 'home';
  const pages = { home, download, library, setup: setupPage, settings, privacy };
  main.innerHTML = (pages[p] || home)();
  document.querySelectorAll('[data-nav]').forEach(a => a.classList.toggle('active', a.dataset.nav === p));
}
async function resolve(text, shared = false) {
  let u;
  try { u = urlFrom(text); } catch (e) { toast(e.message); return; }
  controller?.abort();
  const own = new AbortController();
  controller = own;
  job = { url: u, host: new URL(u).hostname, state: 'checking', shared: !!shared };
  go('download');
  try {
    const res = await fetch('/api/resolve', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ url: u }), signal: own.signal });
    let data = {};
    try { data = await res.json(); } catch {}
    if (!res.ok) throw makeError(detailOf(data, `Source unavailable (HTTP ${res.status}).`), codeOf(data));
    if (controller !== own) return;
    if (data.kind === 'choices') {
      job = { ...job, ...data, state: 'choices' };
      render();
      return;
    }
    if (data.kind === 'media') {
      const formats = Array.isArray(data.formats) ? data.formats : [];
      const choice = pickFormat(formats, prefs.prefer, data.selected);
      if (!choice) throw makeError('No downloadable formats were returned.', 'no_downloadable_formats');
      job = { ...job, ...data, formats, state: 'ready' };
      applyFormat(choice);
      render();
      if (shared && prefs.auto) save();
      return;
    }
    job = { ...job, ...data, kind: 'file', state: 'ready', format_id: null, formats: null };
    render();
    if (shared && prefs.auto) save();
  } catch (e) {
    if (controller !== own) return;
    if (e.name === 'AbortError') { job = { ...job, state: 'error', errorCode: 'cancelled', error: 'Inspection cancelled.' }; render(); return; }
    job = { ...job, state: 'error', errorCode: e.code || null, error: e.message || 'Could not inspect that link.' };
    render();
  }
}
async function save() {
  if (job?.state !== 'ready') return;
  const own = new AbortController();
  controller = own;
  job.state = 'receiving';
  job.received = 0;
  job.error = null;
  render();
  try {
    const payload = { url: job.url };
    if (job.kind === 'media' && job.format_id) payload.format_id = job.format_id;
    if (job.name != null) payload.expected_name = job.name;
    if (job.mime != null) payload.expected_mime = job.mime;
    if (job.size != null) payload.expected_size = job.size;
    const res = await fetch('/api/file', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload), signal: own.signal });
    if (!res.ok) { let d = {}; try { d = await res.json(); } catch {} throw makeError(detailOf(d, `Download failed (HTTP ${res.status}).`), codeOf(d)); }
    if (!res.body) throw makeError('The server returned no file stream.', 'incomplete_transfer');
    const nameHeader = res.headers.get('x-sharesave-name'), mimeHeader = res.headers.get('x-sharesave-mime'), lengthHeader = res.headers.get('content-length');
    const expected = lengthHeader !== null && /^\d+$/.test(lengthHeader) ? Number(lengthHeader) : null;
    let servedName = job.name, changed = false;
    if (nameHeader) { try { servedName = decodeURIComponent(nameHeader); } catch {} }
    if (servedName !== job.name) { job.name = servedName; changed = true; }
    if (expected !== null && expected !== job.size) { job.size = expected; changed = true; }
    if (mimeHeader && mimeHeader !== job.mime) { job.mime = mimeHeader; changed = true; }
    if (changed) render();
    const reader = res.body.getReader(), parts = [];
    let total = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.length;
      if (total > 32 * 1024 * 1024) { try { await reader.cancel(); } catch {} own.abort(); throw makeError('File exceeds the 32 MiB limit.', 'file_too_large'); }
      parts.push(value);
      if (controller !== own) return;
      job.received = total;
      const p = main.querySelector('.progress');
      if (p) p.textContent = `Receiving file data: ${bytes(total)}${job.size != null ? ' of ' + bytes(job.size) : ''}`;
      const bar = main.querySelector('progress.bar');
      if (bar) bar.value = total;
    }
    if (controller !== own) return;
    if (expected !== null && total !== expected) throw makeError('Incomplete transfer. Please retry.', 'incomplete_transfer');
    const object = URL.createObjectURL(new Blob(parts, { type: 'application/octet-stream' })), a = document.createElement('a');
    a.href = object;
    a.download = job.name;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(object), 60000);
    if (prefs.remember) {
      history.unshift({ name: job.name, size: total, date: Date.now() });
      history = history.slice(0, 100);
      write('ss-history', history);
    }
    job.state = 'saved';
    job.size = total;
    job.received = total;
    render();
  } catch (e) {
    if (controller !== own) return;
    job.state = 'error';
    job.errorCode = e.name === 'AbortError' ? 'cancelled' : (e.code || null);
    job.error = e.name === 'AbortError' ? 'Download cancelled.' : e instanceof TypeError ? 'Transfer interrupted before completion. Please retry.' : (e.message || 'Download failed.');
    render();
  }
}
main.addEventListener('submit', e => { if (e.target.id === 'resolve') { e.preventDefault(); resolve($('#link').value); } });
document.addEventListener('click', async e => {
  const b = e.target.closest('button');
  if (!b) return;
  if (b.dataset.go) go(b.dataset.go);
  if (b.dataset.device) { setup = b.dataset.device; render(); }
  if (b.dataset.option && job?.state === 'choices') { const option = job.options?.[Number(b.dataset.option)]; if (option) resolve(option.url); }
  if (b.id === 'retry' && job?.url) resolve(job.url);
  if (b.id === 'paste') { try { $('#link').value = await navigator.clipboard.readText(); $('#link').focus(); } catch { toast('Paste manually using your browser or keyboard.'); } }
  if (b.id === 'save') save();
  if (b.id === 'cancel') controller?.abort();
  if (b.id === 'clear') { if (confirm('Clear local download history?')) { history = []; write('ss-history', history); render(); } }
  if (b.id === 'install') { if (installPrompt) { await installPrompt.prompt(); installPrompt = null; } else toast('Use your browser’s install or Add to Home screen menu, if supported.'); }
});
main.addEventListener('change', e => {
  if (['auto', 'remember'].includes(e.target.id)) { prefs[e.target.id] = e.target.checked; write('ss-prefs', prefs); toast('Preference saved.'); return; }
  if (e.target.id === 'prefer') { prefs.prefer = ['best', 'compact', 'audio'].includes(e.target.value) ? e.target.value : 'best'; write('ss-prefs', prefs); toast('Preference saved.'); return; }
  if (e.target.id === 'format' && job?.state === 'ready' && job.kind === 'media') {
    const format = (job.formats || []).find(f => f.id === e.target.value);
    if (format) { applyFormat(format); const meta = $('#format-meta'); if (meta) meta.textContent = formatMeta(job); }
  }
});
window.addEventListener('hashchange', () => { render(); window.scrollTo(0, 0); });
window.addEventListener('beforeinstallprompt', e => { e.preventDefault(); installPrompt = e; });
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
render();
if (location.pathname === '/share') {
  const q = new URLSearchParams(location.search), s = [q.get('url'), q.get('text'), q.get('title')].filter(Boolean).join(' ');
  window.history.replaceState(null, '', '/#home');
  if (s) resolve(s, true);
}
