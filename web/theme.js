(() => {
  const STORAGE_KEY = 'ss-theme';
  const root = document.documentElement;
  const media = typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-color-scheme: dark)')
    : null;
  const readStored = () => {
    try {
      const value = window.localStorage.getItem(STORAGE_KEY);
      return value === 'light' || value === 'dark' ? value : null;
    } catch {
      return null;
    }
  };
  let stored = readStored();
  const current = () => root.dataset.theme === 'dark' ? 'dark' : 'light';
  const sync = () => {
    const theme = current();
    const target = theme === 'dark' ? 'light' : 'dark';
    const label = `Switch to ${target} theme`;
    document.querySelectorAll('[data-theme-toggle]').forEach(button => {
      button.setAttribute('aria-label', label);
      button.setAttribute('title', label);
      button.dataset.theme = theme;
    });
  };
  const apply = theme => {
    const next = theme === 'dark' ? 'dark' : 'light';
    root.dataset.theme = next;
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', next === 'dark' ? '#0f1713' : '#f7f8f3');
    sync();
  };
  const bind = () => {
    document.querySelectorAll('[data-theme-toggle]').forEach(button => {
      if (button.dataset.themeBound === 'true') return;
      button.dataset.themeBound = 'true';
      button.addEventListener('click', () => {
        const next = current() === 'dark' ? 'light' : 'dark';
        try {
          window.localStorage.setItem(STORAGE_KEY, next);
        } catch {
          // Storage can be blocked; the toggle still works for this page view.
        }
        stored = next;
        apply(next);
      });
    });
    sync();
  };
  apply(stored || (media && media.matches ? 'dark' : 'light'));
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bind, { once: true });
  } else {
    bind();
  }
  if (media) {
    const onChange = event => {
      if (!stored) apply(event.matches ? 'dark' : 'light');
    };
    if (typeof media.addEventListener === 'function') media.addEventListener('change', onChange);
    else if (typeof media.addListener === 'function') media.addListener(onChange);
  }
  window.addEventListener('storage', event => {
    if (event.key !== STORAGE_KEY) return;
    if (event.newValue === 'light' || event.newValue === 'dark') {
      stored = event.newValue;
      apply(stored);
    } else {
      stored = null;
      apply(media && media.matches ? 'dark' : 'light');
    }
  });
})();
