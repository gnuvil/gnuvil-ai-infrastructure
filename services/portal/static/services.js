(() => {
  const search = document.getElementById('service-search');
  const type = document.getElementById('service-type');
  const category = document.getElementById('service-category');
  function filter() {
    const query = search.value.trim().toLocaleLowerCase();
    let visible = 0, builtin = 0;
    for (const card of document.querySelectorAll('.service-card')) {
      card.hidden = !card.textContent.toLocaleLowerCase().includes(query) || (type.value && card.dataset.device !== type.value) || (category.value && card.dataset.category !== category.value);
      if (!card.hidden) { visible++; if (card.closest('#dashboard')) builtin++; }
    }
    const count = document.querySelector('#dashboard .service-count');
    if (count) count.textContent = `표시 중 ${builtin}개`;
    const empty = document.getElementById('service-filter-empty');
    empty.hidden = visible !== 0;
  }
  search.addEventListener('input', filter);
  type.addEventListener('change', filter);
  category.addEventListener('change', filter);
  document.body.addEventListener('htmx:afterSwap', filter);
  document.body.addEventListener('htmx:beforeRequest', event => {
    if (event.detail.requestConfig?.verb === 'get' && document.getElementById('dashboard')?.contains(document.activeElement)) event.preventDefault();
  });
})();
