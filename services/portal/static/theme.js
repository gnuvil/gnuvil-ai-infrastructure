// Loaded before first paint so a chosen theme or collapsed sidebar never flashes.
(() => {
  const root = document.documentElement;
  try {
    const theme = localStorage.getItem('gnuvil-theme');
    if (theme === 'light' || theme === 'dark') root.dataset.theme = theme;
    if (localStorage.getItem('gnuvil-sidebar-collapsed') === '1') root.classList.add('sidebar-collapsed');
  } catch (_) {}
})();
