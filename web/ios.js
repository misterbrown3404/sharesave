(() => {
  const $ = s => document.querySelector(s);
  const deviceLabel = $('#device-label');
  const deviceNote = $('#device-note');
  const install = $('#shortcut-install');
  const status = $('#install-status');
  const endpoint = $('#api-endpoint');
  const ua = navigator.userAgent || '';
  const touch = navigator.maxTouchPoints || 0;
  let device = 'desktop';
  if (/iPhone|iPod/i.test(ua)) device = 'iphone';
  else if (/iPad/i.test(ua) || (/Macintosh/i.test(ua) && touch > 1)) device = 'ipad';
  else if (/Android/i.test(ua)) device = 'android';
  else if (/Macintosh/i.test(ua)) device = 'mac';
  document.documentElement.dataset.device = device;
  const labels = {
    iphone: 'iPhone detected',
    ipad: 'iPad detected',
    android: 'Android device detected',
    mac: 'Mac detected',
    desktop: 'Desktop browser detected'
  };
  const notes = {
    iphone: 'You are on an iPhone. Tap Install iPhone Shortcut, review the actions in Shortcuts, then run it from the Share Sheet.',
    ipad: 'You are on an iPad. Shortcuts works on iPad too; this guide uses iPhone labels for the Share Sheet.',
    android: 'This page is for iPhone. Open it in Safari on an iPhone to install the Shortcut; the HTTP API also works from other clients.',
    mac: 'This page is for iPhone. Open it on an iPhone to install the Shortcut in the Share Sheet.',
    desktop: 'This page is for iPhone. Open it in Safari on an iPhone to install the Shortcut.'
  };
  if (deviceLabel) deviceLabel.textContent = labels[device] || labels.desktop;
  if (deviceNote) deviceNote.textContent = notes[device] || notes.desktop;
  if (endpoint && /^https?:$/.test(location.protocol)) endpoint.textContent = location.origin + '/api/shortcut/download';

  const disable = message => {
    if (!install) return;
    install.removeAttribute('href');
    install.setAttribute('aria-disabled', 'true');
    install.classList.add('is-disabled');
    if (status) status.textContent = message;
  };
  const enable = (url, ttl, data = {}) => {
    if (!install) return;
    install.href = url;
    install.removeAttribute('aria-disabled');
    install.classList.remove('is-disabled');
    const extras = [];
    if (ttl) extras.push(`temporary downloads expire after ${Math.round(ttl / 60)} min`);
    if (data.async_supported) extras.push('async polling supported');
    if (data.idempotency_key_supported) extras.push('idempotency keys supported');
    if (status) status.textContent = `Install link configured${extras.length ? ` · ${extras.join(' · ')}` : ''}. Opens iCloud in the Shortcuts app; the currently published Shortcut uses the API polling recipe to save to Photos or Files, so review every action before adding. ShareSave still cannot verify the final OS save.`;
  };
  if (install) {
    install.addEventListener('click', e => {
      if (install.getAttribute('aria-disabled') === 'true') e.preventDefault();
    });
  }
  async function loadConfig() {
    try {
      const res = await fetch('/api/ios/config', { credentials: 'omit', cache: 'no-store', headers: { Accept: 'application/json' } });
      if (!res.ok) throw Error('HTTP ' + res.status);
      const data = await res.json();
      if (data && data.configured && typeof data.shortcut_url === 'string') {
        let valid = false;
        try {
          const u = new URL(data.shortcut_url);
          valid = u.protocol === 'https:' && (u.hostname === 'www.icloud.com' || u.hostname === 'icloud.com') &&
            /^\/shortcuts\/[A-Za-z0-9_-]{6,128}\/?$/.test(u.pathname) && !u.username && !u.password;
        } catch {}
        if (valid) { enable(data.shortcut_url, data.link_ttl_seconds, data); return; }
      }
      if (data && data.configuration_error) {
        disable('The server operator has a misconfigured shortcut link: ' + data.configuration_error + ' The button is disabled until it is fixed.');
      } else {
        disable('No iCloud Shortcut link is configured on this server yet. The operator can set SHARESAVE_IOS_SHORTCUT_URL; the button is disabled instead of inventing a link.');
      }
    } catch {
      disable('Could not load the installation configuration from the server. Check your connection and reload; the button stays disabled until the server answers.');
    }
  }
  loadConfig();
})();
