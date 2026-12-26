// Persistent application shell: theme, sidebar, and navigation that swaps only
// the page body. Any response that is not a portal page falls back to a normal load.
(() => {
  const UI = window.GnuvilUI;
  const root = document.documentElement;
  const layout = document.getElementById('app-layout');
  const main = document.getElementById('main-content');
  const progress = document.getElementById('nav-progress');
  const toggle = document.getElementById('menu-toggle');
  const mobile = matchMedia('(max-width: 800px)');

  // ---- theme ----
  const themeMenu = document.getElementById('theme-menu');
  const markTheme = () => {
    const current = root.dataset.theme || 'system';
    for (const choice of document.querySelectorAll('[data-theme-choice]')) choice.setAttribute('aria-checked', String(choice.dataset.themeChoice === current));
  };
  // The header menu and the settings page share these choices.
  document.addEventListener('click', event => {
    const choice = event.target.closest?.('[data-theme-choice]');
    if (!choice) return;
    const theme = choice.dataset.themeChoice;
    if (theme === 'system') delete root.dataset.theme; else root.dataset.theme = theme;
    try { localStorage.setItem('gnuvil-theme', theme); } catch (_) {}
    markTheme();
    if (themeMenu.contains(choice)) {
      themeMenu.open = false;
      themeMenu.querySelector('summary').focus();
    }
  });
  markTheme();

  // ---- profile image (preference is scoped to the authenticated account) ----
  const account = document.querySelector('[data-avatar-account]');
  const avatar = account?.querySelector('[data-avatar-url]');
  const avatarKey = account && `gnuvil-avatar:${account.dataset.avatarAccount}`;
  let avatarMode = 'gravatar';
  try { if (avatarKey && localStorage.getItem(avatarKey) === 'initials') avatarMode = 'initials'; } catch (_) {}
  function applyAvatar() {
    const preference = document.getElementById('avatar-preference');
    if (preference) preference.value = avatarMode;
    if (!avatar) return;
    avatar.hidden = true;
    if (avatarMode === 'initials') avatar.removeAttribute('src');
    else avatar.src = avatar.dataset.avatarUrl;
  }
  avatar?.addEventListener('load', () => { avatar.hidden = avatarMode !== 'gravatar'; });
  avatar?.addEventListener('error', () => { avatar.hidden = true; });
  document.addEventListener('change', event => {
    if (event.target.id !== 'avatar-preference' || !avatarKey) return;
    avatarMode = event.target.value === 'initials' ? 'initials' : 'gravatar';
    try { localStorage.setItem(avatarKey, avatarMode); } catch (_) {}
    applyAvatar();
  });
  applyAvatar();

  // ---- sidebar ----
  const labelToggle = () => {
    const open = mobile.matches ? layout.classList.contains('menu-open') : !root.classList.contains('sidebar-collapsed');
    toggle.setAttribute('aria-expanded', String(open));
    toggle.setAttribute('aria-label', mobile.matches ? (open ? '메뉴 닫기' : '메뉴 열기') : (open ? '사이드바 접기' : '사이드바 펼치기'));
  };
  const setDrawer = open => { layout.classList.toggle('menu-open', open); labelToggle(); };
  toggle.addEventListener('click', () => {
    if (mobile.matches) {
      setDrawer(!layout.classList.contains('menu-open'));
      if (layout.classList.contains('menu-open')) document.querySelector('#sidebar-nav a')?.focus();
      return;
    }
    const collapsed = root.classList.toggle('sidebar-collapsed');
    try { localStorage.setItem('gnuvil-sidebar-collapsed', collapsed ? '1' : '0'); } catch (_) {}
    labelToggle();
  });
  document.getElementById('sidebar-backdrop').addEventListener('click', () => { setDrawer(false); toggle.focus(); });
  mobile.addEventListener('change', () => setDrawer(false));
  setDrawer(false);

  // ---- popovers and menus close on Escape or an outside click ----
  const popovers = () => document.querySelectorAll('.help details[open], details.dropdown[open]');
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    for (const popover of popovers()) { popover.open = false; popover.querySelector('summary')?.focus(); }
    if (layout.classList.contains('menu-open')) { setDrawer(false); toggle.focus(); }
  });
  document.addEventListener('click', event => {
    for (const popover of popovers()) if (!popover.contains(event.target)) popover.open = false;
  });

  // ---- tabs (the chosen one survives form submissions and revisits) ----
  const tabKey = tabs => `gnuvil-tab:${tabs.dataset.tabs}`;
  const remembered = tabs => { try { return sessionStorage.getItem(tabKey(tabs)); } catch (_) { return null; } };
  function selectTab(tabs, name) {
    const buttons = Array.from(tabs.querySelectorAll('[role=tab]'));
    const chosen = buttons.find(button => button.dataset.tab === name) || buttons[0];
    for (const button of buttons) {
      const selected = button === chosen;
      button.setAttribute('aria-selected', String(selected));
      button.tabIndex = selected ? 0 : -1;
      const panel = document.getElementById(button.getAttribute('aria-controls'));
      if (panel) panel.hidden = !selected;
    }
    return chosen;
  }
  const choose = (tabs, button) => {
    selectTab(tabs, button.dataset.tab);
    try { sessionStorage.setItem(tabKey(tabs), button.dataset.tab); } catch (_) {}
  };
  document.addEventListener('click', event => {
    const button = event.target.closest?.('[data-tabs] [role=tab]');
    if (button) choose(button.closest('[data-tabs]'), button);
  });
  document.addEventListener('keydown', event => {
    const button = event.target.closest?.('[data-tabs] [role=tab]');
    const step = {ArrowLeft: -1, ArrowRight: 1}[event.key];
    if (!button || !step) return;
    const tabs = button.closest('[data-tabs]');
    const buttons = Array.from(tabs.querySelectorAll('[role=tab]'));
    const next = buttons[(buttons.indexOf(button) + step + buttons.length) % buttons.length];
    event.preventDefault();
    choose(tabs, next);
    next.focus();
  });

  // ---- page lifecycle ----
  let cleanups = [];
  const mount = () => {
    cleanups = UI.pages.map(init => init(main)).filter(Boolean);
    UI.formatTimes(main);
    markTheme();
    const avatarPreference = document.getElementById('avatar-preference');
    if (avatarPreference) avatarPreference.value = avatarMode;
    for (const tabs of main.querySelectorAll('[data-tabs]')) selectTab(tabs, remembered(tabs));
    const autoDialog = main.querySelector('dialog[data-auto-dialog]');
    if (autoDialog?.showModal && !autoDialog.open) autoDialog.showModal();
  };
  const unmount = () => { for (const cleanup of cleanups.splice(0)) cleanup(); };
  const key = url => url.pathname + url.search;
  let current = key(location);

  const parse = (response, text) => {
    if (!response.headers.get('content-type')?.includes('text/html')) return null;
    const doc = new DOMParser().parseFromString(text, 'text/html');
    return doc.getElementById('main-content') && doc.getElementById('sidebar-nav') ? doc : null;
  };
  const adopt = (target, source) => target.replaceChildren(...Array.from(source.childNodes, node => document.importNode(node, true)));

  function render(doc, keep) {
    unmount();
    document.title = doc.title;
    adopt(main, doc.getElementById('main-content'));
    for (const id of ['sidebar-nav', 'breadcrumb']) adopt(document.getElementById(id), doc.getElementById(id));
    if (keep) for (const detail of main.querySelectorAll('details[data-key]')) if (keep.has(detail.dataset.key)) detail.open = true;
    window.htmx?.process(main);
    mount();
  }

  function enter() {
    main.classList.remove('is-entering');
    void main.offsetWidth;
    main.classList.add('is-entering');
    document.getElementById('route-status').textContent = document.title;
  }

  function remember(url) {
    history.scrollRestoration = 'manual';
    history.replaceState({scroll: window.scrollY}, '');
    history.pushState({scroll: 0}, '', url);
  }

  const routable = url => url.origin === location.origin &&
    !/^\/(static\/|internal\/|healthz|status|gpu-history|models$|platform\/(queue-summary|discord\/|local-images))/.test(url.pathname);

  let pending = null;
  async function visit(href, {push = true, scroll = 0} = {}) {
    pending?.abort();
    const request = pending = new AbortController();
    const slow = setTimeout(() => { progress.hidden = false; }, 150);
    const wanted = new URL(href, location.href);
    try {
      const response = await fetch(wanted, {signal: request.signal, cache: 'no-store', headers: {Accept: 'text/html'}});
      const doc = parse(response, await response.text());
      if (!doc) { location.assign(wanted.href); return; }
      const url = new URL(response.url);
      url.hash = wanted.hash;
      if (push && url.href !== location.href) remember(url);
      current = key(url);
      render(doc);
      const target = url.hash && document.getElementById(url.hash.slice(1));
      if (target) target.scrollIntoView(); else window.scrollTo(0, scroll);
      main.focus({preventScroll: true});
      enter();
    } catch (error) {
      if (error.name !== 'AbortError') location.assign(wanted.href);
    } finally {
      clearTimeout(slow);
      if (pending === request) progress.hidden = true;
    }
  }

  async function submit(form, submitter) {
    if (form.dataset.busy) return;
    // Read the request before asking: the form may be replaced while the dialog is open.
    const body = new URLSearchParams(new FormData(form));
    if (submitter?.name) body.append(submitter.name, submitter.value);
    const action = new URL(submitter?.getAttribute('formaction') || form.getAttribute('action'), location.href);
    const csrf = form.closest('[data-csrf]')?.dataset.csrf || '';
    if (submitter?.dataset.confirm && !await UI.confirm(submitter.dataset.confirm)) return;
    const buttons = Array.from(form.querySelectorAll('button')).filter(button => !button.disabled);
    const restore = () => {
      delete form.dataset.busy;
      submitter?.removeAttribute('aria-busy');
      for (const button of buttons) button.disabled = false;
    };
    form.dataset.busy = 'yes';
    submitter?.setAttribute('aria-busy', 'true');
    for (const button of buttons) button.disabled = true;
    const slow = setTimeout(() => { progress.hidden = false; }, 150);
    const from = location.pathname;
    try {
      const response = await fetch(action, {method: 'POST', body, headers: {'X-CSRF-Token': csrf}});
      const text = await response.text();
      // The visitor moved on while this was running; do not pull them back.
      if (location.pathname !== from) return;
      const doc = parse(response, text);
      if (!doc) {
        const reason = new DOMParser().parseFromString(text, 'text/html').body.textContent.trim().slice(0, 200);
        UI.toast(reason || '요청을 처리하지 못했습니다.', 'danger');
        restore();
        return;
      }
      const destination = response.redirected ? new URL(response.url).pathname : response.headers.get('X-Portal-Page');
      const stay = !destination || destination === location.pathname;
      const keep = stay ? new Set(Array.from(main.querySelectorAll('details[data-key][open]'), detail => detail.dataset.key)) : null;
      const scroll = window.scrollY;
      if (!stay) { remember(destination); current = key(new URL(destination, location.href)); }
      render(doc, keep);
      window.htmx?.trigger(document.body, 'gnuvil-refresh'); // header status may have changed
      window.scrollTo(0, stay ? scroll : 0);
      const modal = main.querySelector('dialog[open]');
      const reveal = main.querySelector('[data-reveal]');
      const flash = main.querySelector('[data-flash]');
      if (modal) {
        (modal.querySelector('[autofocus]') || modal).focus({preventScroll: true});
      } else {
        if (reveal) reveal.scrollIntoView({block: 'start'});
        (reveal || main).focus({preventScroll: true});
      }
      if (flash && !modal) {
        const box = flash.getBoundingClientRect();
        if (box.bottom < 64 || box.top > window.innerHeight) UI.toast(flash.textContent.trim(), response.ok ? 'success' : 'danger');
      }
    } catch (_) {
      UI.toast('요청 결과를 확인할 수 없습니다. 새로고침해서 상태를 확인해 주세요.', 'danger');
      restore();
    } finally {
      clearTimeout(slow);
      progress.hidden = true;
    }
  }

  document.addEventListener('click', event => {
    const link = event.target.closest?.('a[href]');
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if ((link.target && link.target !== '_self') || link.hasAttribute('download')) return;
    const url = new URL(link.href, location.href);
    if (!routable(url) || (key(url) === key(location) && url.hash)) return;
    event.preventDefault();
    setDrawer(false);
    visit(url.href);
  });

  // Bubbling phase: page scripts that handle their own forms run first.
  document.addEventListener('submit', event => {
    const form = event.target;
    if (event.defaultPrevented || !main.contains(form) || form.method === 'dialog') return;
    if (form.method === 'get') {
      const url = new URL(form.getAttribute('action') || location.pathname, location.href);
      if (!routable(url)) return;
      url.search = new URLSearchParams(new FormData(form)).toString();
      event.preventDefault();
      visit(url.href);
      return;
    }
    event.preventDefault();
    submit(form, event.submitter);
  });

  window.addEventListener('popstate', event => {
    if (key(location) === current) return;
    visit(location.href, {push: false, scroll: event.state?.scroll || 0});
  });

  // ---- live fragments refreshed by htmx ----
  document.body.addEventListener('htmx:beforeRequest', event => {
    const live = event.detail.elt;
    if (event.detail.requestConfig?.verb !== 'get' || !live.matches('#dashboard, [data-live]')) return;
    // Do not swap away what a keyboard user or someone typing is working in.
    if (asking() || live.querySelector(':focus-visible, input:focus, select:focus, textarea:focus, .help details[open]')) event.preventDefault();
  });
  // A confirmation names what was on screen, so keep it there until answered.
  const asking = () => document.querySelector('dialog[open]') !== null;
  let opened = [];
  document.body.addEventListener('htmx:beforeSwap', event => {
    const detail = event.detail;
    if (asking()) { detail.shouldSwap = false; return; }
    const live = detail.target;
    opened = Array.from(live?.querySelectorAll('details[id][open]') || [], item => item.id);
    // Live polls update in place: a whole-subtree swap repaints everything and
    // detaches elements the page scripts still reference.
    if (!live?.matches?.('#dashboard, [data-live]') || detail.isError) return;
    const response = detail.serverResponse;
    const text = typeof response === 'string' ? response
      : typeof response?.responseText === 'string' ? response.responseText : null;
    if (text === null) return;
    const parsed = new DOMParser().parseFromString(text, 'text/html');
    const incoming = live.id ? parsed.getElementById(live.id) : parsed.body?.firstElementChild;
    if (!incoming) return;
    UI.morph(live, incoming);
    detail.shouldSwap = false;
    UI.formatTimes(live);
    for (const id of opened) { const item = document.getElementById(id); if (item) item.open = true; }
    live.dispatchEvent(new Event('htmx:afterSwap', {bubbles: true}));
  });
  document.body.addEventListener('htmx:afterSettle', event => {
    for (const id of opened) { const detail = document.getElementById(id); if (detail) detail.open = true; }
    if (event.target instanceof Element) UI.formatTimes(event.target.parentElement || event.target);
  });

  mount();
})();
