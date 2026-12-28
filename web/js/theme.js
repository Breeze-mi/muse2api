/* Apply before first paint; a manual choice takes priority over the system. */
(() => {
  const storeKey = 'muse2api_theme';
  const system = window.matchMedia('(prefers-color-scheme: dark)');
  let preference = 'auto';
  try { preference = localStorage.getItem(storeKey) || 'auto'; } catch (e) {}
  function apply(value){
    preference = ['light', 'dark'].includes(value) ? value : 'auto';
    document.documentElement.dataset.theme = preference === 'auto' ? (system.matches ? 'dark' : 'light') : preference;
    const button = document.getElementById('themeToggle');
    if (button) {
      const label = document.documentElement.dataset.theme === 'dark' ? '切换到日间模式' : '切换到夜间模式';
      const translated = typeof window.t === 'function' ? window.t(label) : label;
      button.setAttribute('aria-label', translated);
      button.title = translated;
    }
  }
  window.setTheme = value => {
    apply(value);
    try { localStorage.setItem(storeKey, preference); } catch (e) {}
  };
  window.toggleTheme = () => window.setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
  apply(preference);
  system.addEventListener('change', () => { if (preference === 'auto') apply('auto'); });
  window.addEventListener('storage', event => { if (event.key === storeKey) apply(event.newValue); });
  document.addEventListener('DOMContentLoaded', () => apply(preference));
})();
