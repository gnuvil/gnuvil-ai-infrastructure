// Small shared helpers. Page scripts register an initialiser that shell.js runs
// after every in-app navigation; the initialiser may return a cleanup function.
(() => {
  const pages = [];

  const icon = name => {
    const source = document.getElementById('icon-templates')?.content.querySelector(`[data-icon="${name}"] svg`);
    return source ? source.cloneNode(true) : document.createTextNode('');
  };

  function toast(message, tone = 'success') {
    const region = document.getElementById('toasts');
    const item = document.createElement('div');
    item.className = `toast toast-${tone}`;
    item.setAttribute('role', tone === 'danger' ? 'alert' : 'status');
    const text = document.createElement('span');
    text.textContent = message;
    const close = document.createElement('button');
    close.type = 'button';
    close.setAttribute('aria-label', '알림 닫기');
    close.append(icon('close'));
    close.addEventListener('click', () => item.remove());
    item.append(icon(tone === 'danger' ? 'x-circle' : tone === 'info' ? 'info' : 'check-circle'), text, close);
    region.append(item);
    while (region.children.length > 3) region.firstElementChild.remove();
    setTimeout(() => item.remove(), tone === 'danger' ? 12000 : 6000);
  }

  function confirm(message) {
    const dialog = document.getElementById('confirm-dialog');
    if (!dialog?.showModal) return Promise.resolve(window.confirm(message));
    document.getElementById('confirm-text').textContent = message;
    dialog.returnValue = 'cancel';
    dialog.showModal();
    return new Promise(resolve => dialog.addEventListener('close', () => resolve(dialog.returnValue === 'ok'), {once: true}));
  }

  const moment = new Intl.DateTimeFormat('ko-KR', {month: 'long', day: 'numeric', weekday: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23'});
  const clock = new Intl.DateTimeFormat('ko-KR', {hour: '2-digit', minute: '2-digit', hourCycle: 'h23'});

  function formatTimes(root = document) {
    for (const time of root.querySelectorAll('time[data-local-time]')) {
      const date = new Date(time.dateTime);
      if (Number.isNaN(date.getTime())) continue;
      time.title = date.toLocaleString('ko-KR');
      time.textContent = (time.dataset.localTime === 'clock' && date.toDateString() === new Date().toDateString() ? clock : moment).format(date);
    }
    tick(root);
  }

  function duration(milliseconds, precise = true) {
    const seconds = Math.max(0, Math.floor(milliseconds / 1000));
    const days = Math.floor(seconds / 86400), hours = Math.floor(seconds % 86400 / 3600), minutes = Math.floor(seconds % 3600 / 60);
    if (days) return `${days}일 ${hours}시간`;
    if (hours) return `${hours}시간 ${minutes}분`;
    if (minutes) return precise ? `${minutes}분 ${seconds % 60}초` : `${minutes}분`;
    return `${seconds % 60}초`;
  }

  // One shared timer: any element with data-countdown shows the time left.
  function tick(root = document) {
    for (const element of root.querySelectorAll('[data-countdown]')) {
      const end = Date.parse(element.dataset.countdown);
      element.textContent = !Number.isFinite(end) ? '확인 불가' : end <= Date.now() ? '기한 도달' : duration(end - Date.now());
    }
  }
  setInterval(tick, 1000);

  window.GnuvilUI = {pages, register: init => pages.push(init), icon, toast, confirm, formatTimes, duration};
})();
