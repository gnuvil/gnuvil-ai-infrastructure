// Client-side search and filtering of the service cards.
(() => {
  function filter() {
    const search = document.getElementById('service-search');
    if (!search) return;
    const type = document.getElementById('service-type');
    const category = document.getElementById('service-category');
    const query = search.value.trim().toLocaleLowerCase();
    let visible = 0;
    for (const card of document.querySelectorAll('.service-card')) {
      card.hidden = !card.textContent.toLocaleLowerCase().includes(query) || (type.value && card.dataset.device !== type.value) || (category.value && card.dataset.category !== category.value);
      if (!card.hidden) visible++;
    }
    for (const group of document.querySelectorAll('#dashboard .service-group')) {
      const count = group.querySelectorAll('.service-card:not([hidden])').length;
      group.hidden = !count;
      const label = group.querySelector('.service-count');
      if (label) label.textContent = count + '개';
    }
    document.getElementById('service-filter-empty').hidden = visible !== 0;
  }
  // The built-in cards are replaced on every refresh; apply the filter again.
  document.body.addEventListener('htmx:afterSwap', filter);

  window.GnuvilUI.register(page => {
    const search = page.querySelector('#service-search');
    if (!search) return undefined;
    search.addEventListener('input', filter);
    page.querySelector('#service-type').addEventListener('change', filter);
    page.querySelector('#service-category').addEventListener('change', filter);
    filter();
    return undefined;
  });
})();
