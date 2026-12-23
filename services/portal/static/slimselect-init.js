// Apply SlimSelect to native selects for a themed, searchable dropdown.
//
// Selects inside HTMX live fragments ([data-live]) are left native: shell.js morphs
// the fragment on each refresh, which reuses the native <select> but drops the
// SlimSelect wrapper, so wrapping them would reset the dropdown every poll. The
// reservation form sits outside those fragments and is wrapped normally.
(() => {
  const UI = window.GnuvilUI;
  if (!UI || !window.SlimSelect) return;

  function wrapSelects(root) {
    if (!root || typeof root.querySelectorAll !== 'function') return;
    for (const select of root.querySelectorAll('select')) {
      if (select.dataset.slimselect === '1') continue;
      if (select.hasAttribute('data-no-slimselect') || select.closest('[data-live]')) continue;
      const settings = { closeOnSelect: true };
      if (select.hasAttribute('data-slimsearch')) settings.showSearch = true;
      new window.SlimSelect({ select, settings });
      select.dataset.slimselect = '1';
    }
  }

  UI.register(main => wrapSelects(main));
  document.body.addEventListener('htmx:afterSwap', event => wrapSelects(event.target));
})();