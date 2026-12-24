(() => {
  const root = document.documentElement;
  const key = 'meshcore-flasher-theme';
  try {
    if (localStorage.getItem(key) === 'light') root.dataset.theme = 'light';
  } catch { /* Keep the default when storage is unavailable. */ }

  document.addEventListener('DOMContentLoaded', () => {
    const buttons = document.querySelectorAll('[data-theme-choice]');
    const update = theme => {
      root.dataset.theme = theme;
      for (const button of buttons) {
        button.setAttribute('aria-pressed', String(button.dataset.themeChoice === theme));
      }
    };
    update(root.dataset.theme || 'dark');
    for (const button of buttons) {
      button.addEventListener('click', () => {
        const theme = button.dataset.themeChoice;
        update(theme);
        try { localStorage.setItem(key, theme); } catch { /* Keep the current page theme. */ }
      });
    }
  });
})();
