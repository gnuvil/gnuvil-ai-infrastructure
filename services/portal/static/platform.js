(() => {
  const root = document.querySelector('.platform');
  for (const time of document.querySelectorAll('time[data-local-time]')) {
    const date = new Date(time.dateTime);
    if (!Number.isNaN(date.getTime())) time.textContent = new Intl.DateTimeFormat(undefined, {dateStyle:'medium', timeStyle:'medium'}).format(date);
  }
  const mode = document.querySelector('select[name=mode]');
  const port = document.querySelector('[data-service-only]');
  if (mode && port) {
    const updateMode = () => { port.hidden = mode.value === 'job'; };
    mode.addEventListener('change', updateMode);
    updateMode();
  }
  for (const form of document.querySelectorAll('form.platform-form, form.platform-actions')) {
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const submitter = event.submitter;
      const body = new URLSearchParams(new FormData(form));
      if (submitter && submitter.name) body.append(submitter.name, submitter.value);
      for (const button of form.querySelectorAll('button')) button.disabled = true;
      try {
        const response = await fetch(form.action, {method:'POST', body, headers:{'X-CSRF-Token':root.dataset.csrf}});
        const html = await response.text();
        if (response.headers.get('content-type')?.includes('text/html')) {
          document.open(); document.write(html); document.close();
        } else throw new Error('요청을 처리하지 못했습니다.');
      } catch (_) {
        alert('요청 결과를 확인할 수 없습니다. 잠시 후 다시 확인해 주세요.');
        for (const button of form.querySelectorAll('button')) button.disabled = false;
      }
    });
  }
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') for (const detail of document.querySelectorAll('.help details[open]')) detail.open = false;
  });
  document.addEventListener('click', event => {
    for (const detail of document.querySelectorAll('.help details[open]')) if (!detail.contains(event.target)) detail.open = false;
  });
})();
