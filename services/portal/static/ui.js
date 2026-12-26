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
  const compact = new Intl.DateTimeFormat('ko-KR', {month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23'});
  const clock = new Intl.DateTimeFormat('ko-KR', {hour: '2-digit', minute: '2-digit', hourCycle: 'h23'});

  // Keep the marker on its exact boundary, even when the label must move.
  function layoutTimeline(track) {
    const width = track.clientWidth;
    if (!width) return;
    let nowRight = 0;
    let startRight = 0;
    track.classList.remove('two-rows');
    for (const marker of track.querySelectorAll('.boundary')) {
      marker.hidden = false;
      const label = marker.firstElementChild;
      const anchor = width * Number(marker.dataset.left) / 100;
      const size = label.offsetWidth;
      const left = Math.max(0, Math.min(anchor - size / 2, width - size));
      label.style.left = (left - anchor) + 'px';
      if (marker.classList.contains('boundary-now')) {
        nowRight = left + size + 10;
      } else if (left < startRight) {
        marker.hidden = true;
      } else {
        if (left < nowRight) track.classList.add('two-rows');
        startRight = left + size + 10;
      }
    }
  }

  const timelineObserver = new ResizeObserver(entries => {
    for (const entry of entries) layoutTimeline(entry.target);
  });

  function writeClipboard(text, scope) {
    if (navigator.clipboard?.writeText) {
      return navigator.clipboard.writeText(text).catch(() => fallbackCopy(text, scope));
    }
    return fallbackCopy(text, scope);
  }

  function fallbackCopy(text, scope) {
    return new Promise((resolve, reject) => {
      const box = document.createElement('textarea');
      box.value = text;
      box.setAttribute('readonly', '');
      box.style.position = 'fixed';
      box.style.opacity = '0';
      (scope || document.body).append(box);
      box.select();
      const ok = document.execCommand?.('copy');
      box.remove();
      if (ok) resolve(); else reject(new Error('copy failed'));
    });
  }

  // Safari does not focus buttons on tap, so expose the same details as keyboard focus.
  document.addEventListener('click', async event => {
    event.target.closest('.timeline .slot')?.focus({ preventScroll: true });
    const selectable = event.target.closest?.('[data-select-all]');
    if (selectable?.select) selectable.select();
    const copyButton = event.target.closest?.('[data-copy]');
    if (!copyButton) return;
    const text = copyButton.dataset.copy;
    if (!text) return;
    const modal = copyButton.closest('dialog[open]');
    try {
      await writeClipboard(text, modal);
      const label = copyButton.querySelector('[data-copy-text]');
      const glyph = copyButton.querySelector('svg');
      if (label || glyph) {
        const previousText = label?.textContent;
        const previousGlyph = glyph?.cloneNode(true);
        if (label) label.textContent = '복사됨';
        if (glyph) glyph.replaceWith(icon('check'));
        clearTimeout(copyButton._copyTimer);
        copyButton._copyTimer = setTimeout(() => {
          if (label && previousText) label.textContent = previousText;
          const currentGlyph = copyButton.querySelector('svg');
          if (currentGlyph && previousGlyph) currentGlyph.replaceWith(previousGlyph);
        }, 2000);
      }
      if (!modal) toast(copyButton.dataset.copyLabel || '클립보드에 복사했습니다.');
    } catch (_) {
      if (!modal) toast('클립보드에 복사할 수 없습니다. 키 입력칸을 눌러 직접 복사해 주세요.', 'danger');
    }
  });

  function formatTimes(root = document) {
    for (const time of root.querySelectorAll('time[data-local-time]')) {
      const date = new Date(time.dateTime);
      if (Number.isNaN(date.getTime())) continue;
      time.title = date.toLocaleString('ko-KR');
      if (time.dataset.localTime === 'axis') {
        time.textContent = clock.format(date);
        if (time.closest('.timeline-axis') && date.getHours() === 0 && date.getMinutes() === 0) {
          time.dataset.day = (date.getMonth() + 1) + '/' + date.getDate();
        }
        time.classList.toggle('hour', date.getMinutes() === 0);
        continue;
      }
      if (time.dataset.localTime === 'compact') {
        time.textContent = compact.format(date);
        continue;
      }
      time.textContent = (time.dataset.localTime === 'clock' && date.toDateString() === new Date().toDateString() ? clock : moment).format(date);
    }
    for (const track of root.querySelectorAll('[data-timeline]')) {
      for (const item of track.querySelectorAll('[data-left]')) {
        item.style.left = item.dataset.left + '%';
        if (item.dataset.width) item.style.width = item.dataset.width + '%';
      }
      layoutTimeline(track);
      timelineObserver.observe(track);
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

  // Update an element from a freshly parsed one. Matched nodes are reused in
  // place so a live refresh does not destroy and repaint the whole subtree.
  function morph(target, source) {
    for (const attribute of Array.from(target.attributes)) {
      if (!source.hasAttribute(attribute.name)) target.removeAttribute(attribute.name);
    }
    for (const attribute of Array.from(source.attributes)) {
      if (target.getAttribute(attribute.name) !== attribute.value) target.setAttribute(attribute.name, attribute.value);
    }
    if (!source.children.length) {
      if (target.textContent !== source.textContent) target.textContent = source.textContent;
      return;
    }
    const oldElements = Array.from(target.children);
    const matched = new Map();
    const taken = new Set();
    for (const element of Array.from(source.children)) {
      if (!element.id) continue;
      const match = oldElements.find(candidate => !taken.has(candidate) && candidate.id === element.id);
      if (match) { matched.set(element, match); taken.add(match); }
    }
    for (const element of Array.from(source.children)) {
      if (matched.has(element)) continue;
      const match = oldElements.find(candidate => !taken.has(candidate) && candidate.tagName === element.tagName);
      if (match) { matched.set(element, match); taken.add(match); }
    }
    for (const element of oldElements) if (!taken.has(element)) element.remove();
    for (const [element, match] of matched) if (!element.hasAttribute('hx-preserve')) morph(match, element);
    // Text nodes hold no state, so rebuild them to keep conditional text fresh.
    for (const node of Array.from(target.childNodes)) if (node.nodeType === Node.TEXT_NODE) node.remove();
    let previous = null;
    for (const node of Array.from(source.childNodes)) {
      let current;
      if (node.nodeType === Node.TEXT_NODE) current = document.createTextNode(node.data);
      else if (node.nodeType === Node.ELEMENT_NODE) current = matched.get(node) || document.importNode(node, true);
      else continue;
      if (previous) { if (previous.nextSibling !== current) previous.after(current); }
      else if (target.firstChild !== current) target.prepend(current);
      previous = current;
    }
  }

  window.GnuvilUI = {pages, register: init => pages.push(init), icon, toast, confirm, formatTimes, duration, morph};
})();
