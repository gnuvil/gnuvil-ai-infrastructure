(() => {
  const themeButton = document.getElementById('theme-toggle');
  const labels = {system: '시스템 테마', light: '라이트 모드', dark: '다크 모드'};
  let theme = 'system';
  try { theme = localStorage.getItem('gnuvil-theme') || 'system'; } catch (_) {}
  if (!(theme in labels)) theme = 'system';
  function applyTheme() {
    document.documentElement.dataset.theme = theme;
    themeButton.textContent = labels[theme];
    try { localStorage.setItem('gnuvil-theme', theme); } catch (_) {}
  }
  applyTheme();
  themeButton.addEventListener('click', () => { theme = {system:'light', light:'dark', dark:'system'}[theme]; applyTheme(); });
  const account = document.querySelector('[data-avatar-account]');
  if (account) {
    const preference = document.getElementById('avatar-preference');
    const image = account.querySelector('[data-avatar-url]');
    const key = `gnuvil-avatar:${account.dataset.avatarAccount}`;
    let mode = 'gravatar';
    try { if (localStorage.getItem(key) === 'initials') mode = 'initials'; } catch (_) {}
    const applyAvatar = () => {
      if (preference) preference.value = mode;
      if (!image) return;
      image.hidden = true;
      if (mode === 'initials') image.removeAttribute('src');
      else image.src = image.dataset.avatarUrl;
    };
    image?.addEventListener('load', () => { image.hidden = mode !== 'gravatar'; });
    image?.addEventListener('error', () => { image.hidden = true; });
    preference?.addEventListener('change', () => {
      mode = preference.value === 'initials' ? 'initials' : 'gravatar';
      try { localStorage.setItem(key, mode); } catch (_) {}
      applyAvatar();
    });
    applyAvatar();
  }
  const layout = document.getElementById('app-layout');
  const sidebar = document.getElementById('sidebar');
  const toggle = document.getElementById('menu-toggle');
  const backdrop = document.getElementById('sidebar-backdrop');
  const mobile = matchMedia('(max-width: 760px)');
  const setOpen = open => {
    layout.classList.toggle('menu-open', open);
    sidebar.inert = mobile.matches && !open;
    backdrop.hidden = !open;
    toggle.setAttribute('aria-expanded', String(open));
    toggle.setAttribute('aria-label', open ? '메뉴 닫기' : '메뉴 열기');
  };
  toggle.addEventListener('click', () => {
    if (mobile.matches) setOpen(!layout.classList.contains('menu-open'));
    else {
      const collapsed = layout.classList.toggle('sidebar-collapsed');
      toggle.setAttribute('aria-label', collapsed ? '사이드바 펼치기' : '사이드바 접기');
      try { localStorage.setItem('gnuvil-sidebar-collapsed', collapsed ? '1' : '0'); } catch (_) {}
    }
  });
  try { if (localStorage.getItem('gnuvil-sidebar-collapsed') === '1') layout.classList.add('sidebar-collapsed'); } catch (_) {}
  setOpen(false);
  backdrop.addEventListener('click', () => { setOpen(false); toggle.focus(); });
  document.addEventListener('keydown', event => { if (event.key === 'Escape' && layout.classList.contains('menu-open')) { setOpen(false); toggle.focus(); } });
  mobile.addEventListener('change', () => setOpen(false));
  document.body.addEventListener('htmx:beforeRequest', event => {
    if (event.detail.requestConfig?.verb === 'get' && document.getElementById('dashboard')?.contains(document.activeElement)) event.preventDefault();
  });
})();
