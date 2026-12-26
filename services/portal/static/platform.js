// Registration helpers, Discord linking and job durations.
// Form submission itself is handled by shell.js.
(() => {
  window.GnuvilUI.register(page => {
    const root = page.querySelector('.platform');
    if (!root) return undefined;
    for (const fieldset of root.querySelectorAll('[data-lease-sharing]')) {
      const form = fieldset.closest('form');
      const visibility = form.elements.namedItem('visibility');
      const accounts = form.elements.namedItem('accounts');
      const accountsField = fieldset.querySelector('[data-shared-accounts]');
      const updateSharing = () => {
        accountsField.hidden = visibility.value !== 'accounts';
        accounts.required = visibility.value === 'accounts';
      };
      visibility.addEventListener('change', updateSharing);
      updateSharing();
    }
    const discordConnect = root.querySelector('#discord-connect');
    if (discordConnect) discordConnect.addEventListener('click', async () => {
      const status = root.querySelector('#discord-connect-status');
      discordConnect.disabled = true;
      try {
        const response = await fetch('/platform/discord/begin', {method: 'POST', body: new URLSearchParams(), headers: {'X-CSRF-Token': root.dataset.csrf}});
        const result = await response.json();
        if (!response.ok || !result.ok) throw new Error();
        const url = new URL(result.url);
        if (url.origin !== 'https://discord.com' || url.pathname !== '/oauth2/authorize') throw new Error();
        window.location.assign(url.href);
      } catch (_) {
        status.textContent = 'Discord 연결을 시작할 수 없습니다. 잠시 후 다시 시도하세요.';
        discordConnect.disabled = false;
      }
    });

    const mode = root.querySelector('select[name=mode]');
    const localButton = root.querySelector('#load-local-images');
    if (localButton) {
      const status = root.querySelector('#local-images-status');
      const label = root.querySelector('#local-images-label');
      const select = root.querySelector('#local-images-select');
      select.addEventListener('change', () => {
        if (!select.value) return;
        const input = localButton.form.elements.image;
        input.value = select.value;
        input.dispatchEvent(new Event('input'));
      });
      localButton.addEventListener('click', async () => {
        localButton.disabled = true;
        status.textContent = '로컬 이미지 목록을 불러오는 중입니다.';
        try {
          const response = await fetch('/platform/local-images', {cache: 'no-store'});
          const result = await response.json();
          if (!response.ok || !result.ok || !Array.isArray(result.ids)) throw new Error(result.message || '목록을 불러올 수 없습니다.');
          select.replaceChildren(new Option('이미지 ID 선택', ''), ...result.ids.map(id => new Option(id, id)));
          label.hidden = result.ids.length === 0;
          status.textContent = result.ids.length ? (result.truncated ? '일부 이미지만 표시합니다. 목록은 호환성을 보장하지 않습니다.' : '이미지 ID를 선택하세요. 목록은 호환성을 보장하지 않습니다.') : '서버에 준비된 이미지가 없습니다.';
        } catch (_) {
          label.hidden = true;
          status.textContent = '로컬 이미지 목록을 불러올 수 없습니다. 운영자에게 확인하세요.';
        } finally { localButton.disabled = false; }
      });
    }

    const port = root.querySelector('[data-service-only]');
    if (mode && port) {
      const updateMode = () => { port.hidden = mode.value === 'job'; };
      mode.addEventListener('change', updateMode);
      updateMode();
    }

    const inspectButton = root.querySelector('#inspect-registration-image');
    if (inspectButton) {
      const {image, port: portInput} = inspectButton.form.elements;
      const status = root.querySelector('#registration-image-status');
      const portsLabel = root.querySelector('#registration-image-ports');
      const portsSelect = portsLabel.querySelector('select');
      const showPorts = () => { portsLabel.hidden = mode.value !== 'service' || portsSelect.options.length < 2; };
      mode.addEventListener('change', showPorts);
      portsSelect.addEventListener('change', () => {
        if (portsSelect.value) portInput.value = portsSelect.value;
      });
      image.addEventListener('input', () => {
        portsSelect.replaceChildren();
        showPorts();
        status.textContent = '';
      });
      inspectButton.addEventListener('click', async () => {
        const imageId = image.value.trim();
        if (!/^sha256:[a-f0-9]{64}$/.test(imageId)) {
          status.textContent = '서버에 준비된 전체 sha256 이미지 ID를 입력하세요.';
          return;
        }
        inspectButton.disabled = true;
        portsSelect.replaceChildren();
        showPorts();
        status.textContent = '로컬 이미지 정보를 확인하는 중입니다.';
        try {
          const response = await fetch('/platform/registration-image', {
            method: 'POST', body: new URLSearchParams({image: imageId}), headers: {'X-CSRF-Token': root.dataset.csrf}
          });
          const result = await response.json();
          if (!response.ok || !result.ok) throw new Error(result.message);
          if (image.value.trim() !== imageId) return;
          const data = result.inspection;
          const ports = data.exposed_ports.filter(value => value.endsWith('/tcp')).map(value => value.split('/')[0]);
          portsSelect.replaceChildren(new Option('포트 후보 선택', ''), ...ports.map(value => new Option(value, value)));
          showPorts();
          const size = (data.size_bytes / 1048576).toFixed(1);
          status.textContent = `linux/amd64 · ${size} MiB · 선언된 볼륨 ${data.declared_volume_count}개 · Health Check ${data.image_healthcheck_declared ? '선언됨' : '없음'} · Ivy Bridge 및 V100 호환성은 별도 확인 필요`;
        } catch (error) {
          if (image.value.trim() === imageId) status.textContent = error.message || '로컬 이미지 정보를 확인할 수 없습니다.';
        } finally {
          inspectButton.disabled = false;
        }
      });
    }

    const dates = root.querySelector('.job-dates');
    if (dates) {
      const range = root.querySelector('#job-range');
      dates.addEventListener('click', () => {
        range.hidden = !range.hidden;
        dates.setAttribute('aria-expanded', String(!range.hidden));
      });
    }

    const {duration} = window.GnuvilUI;
    for (const entry of root.querySelectorAll('.job-entry')) {
      const created = Date.parse(entry.dataset.jobCreated), started = Date.parse(entry.dataset.jobStarted), ended = Date.parse(entry.dataset.jobEnded);
      const cell = entry.querySelector('.job-duration');
      const used = Number.isFinite(started) && Number.isFinite(ended) && ended >= started;
      const label = document.createElement('span');
      label.className = 'job-used-label';
      label.textContent = '사용 ';
      cell.replaceChildren(label, used ? duration(ended - started) : '—');
      if (Number.isFinite(created) && Number.isFinite(started) && started >= created) {
        const wait = document.createElement('span');
        wait.className = 'job-wait muted';
        wait.textContent = `대기 ${duration(started - created)}`;
        cell.append(wait);
      }
    }
    return undefined;
  });
})();

function setupReservationForm(page) {
  const form = page.querySelector('[data-reservation-form]');
  if (!form) return;
  const find = selector => form.querySelector(selector);
  const { mode, date, minutes, scheduled_at: start, duration_mode: duration, minimum_minutes: minimum, gap } = form.elements;
  const service = form.elements.namedItem('id');
  const submit = find('button[type=submit]');
  const status = find('[data-finder-status]');
  const preview = find('[data-gpu-preview]');
  const fast = find('[data-fast]');
  const flex = find('[data-flex]');
  const strip = find('.finder-strip');
  const lengths = Array.from(form.querySelectorAll('[name=minutes]'), input => Number(input.value));
  const more = find('[data-more]');
  const extra = find('#more-durations');
  function expand(open) {
    if (!more) return;
    extra.hidden = !open;
    more.setAttribute('aria-expanded', String(open));
    more.textContent = open ? '접기' : extra.querySelector(':checked') ? length(Number(minutes.value)) + ' ▾' : '더보기';
  }
  if (more) more.onclick = () => expand(extra.hidden);
  const timeline = () => page.querySelector('[data-gpu-timeline]');
  let original = timeline()?.innerHTML || '';
  let selected = 'queue', pending, timer, lastRefresh = 0, overlay = '';
  const clock = new Intl.DateTimeFormat('ko-KR', { timeZone: 'Asia/Seoul', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  const day = new Intl.DateTimeFormat('sv-SE', {timeZone: 'Asia/Seoul'});
  const format = value => {
    const t = new Date(value);
    const prefix = day.format(t) === date.value ? '' : day.format(t).slice(5).replace('-', '/') + ' ';
    return prefix + clock.format(t);
  };
  const length = n => n < 60 ? n + '분' : Math.floor(n / 60) + '시간' + (n % 60 ? ' ' + n % 60 + '분' : '');
  const range = item => format(item.estimated_start_at) + ' – ' + format(item.estimated_end_at);

  function updateTimeline() {
    const node = timeline();
    if (!node) return;
    node.innerHTML = overlay || original;
    window.GnuvilUI.formatTimes(node);
  }

  // A KST day starts at a fixed UTC offset. Show the rest of today or the selected day.
  function draw(data, item) {
    strip.replaceChildren();
    const summary = find('[data-long-bookings]');
    summary.replaceChildren();
    const hour = 3600000;
    const midnight = Date.parse(date.value + 'T00:00:00+09:00');
    const limit = midnight + 24 * hour;
    const origin = Math.max(midnight, Math.min(limit - 4 * hour, Math.floor(Date.parse(data.now) / hour) * hour));
    const span = limit - origin;
    axisState = { origin, limit, span, step: data.step * 60000 };
    drawAxis();
    function block(kind, from, to, label) {
      const left = Math.max(origin, Date.parse(from));
      const right = Math.min(limit, Date.parse(to));
      if (!(right > left)) return;
      const el = document.createElement('span');
      el.className = 'period period-' + kind;
      el.style.left = (left - origin) * 100 / span + '%';
      el.style.width = (right - left) * 100 / span + '%';
      el.title = label + ' ' + format(from) + ' – ' + format(to);
      const text = document.createElement('b');
      text.textContent = label;
      if (['reserved', 'active', 'waiting', 'mine'].includes(kind)) {
        const duration = length(Math.round((Date.parse(to) - Date.parse(from)) / 60000));
        const detail = document.createElement('small');
        const prefix = day.format(new Date(from)) < date.value ? '전날 ' : '';
        const suffix = day.format(new Date(to)) > date.value ? '다음 날 ' : '';
        detail.textContent = prefix + clock.format(new Date(from)) + ' – ' + suffix + clock.format(new Date(to));
        if (prefix || suffix) el.classList.add('cross-day');
        if (kind === 'reserved' && Date.parse(to) - Date.parse(from) >= 2 * hour) {
          const line = document.createElement('div');
          line.textContent = '예약 · ' + detail.textContent + ' (' + duration + ')';
          summary.append(line);
        }
        const amount = document.createElement('span');
        amount.textContent = ' · ' + duration;
        text.append(amount, detail);
        el.title += ' · ' + duration;
      }
      el.append(text);
      strip.append(el);
    }
    for (const g of data.gaps) {
      if (!g.end) continue;
      const overlaps = item?.estimated_start_at && Date.parse(item.estimated_start_at) < Date.parse(g.end)
        && Date.parse(item.estimated_end_at) > Date.parse(g.start);
      block('free', g.start, g.end, overlaps ? '' : length(g.minutes));
    }
    for (const s of data.segments) {
      block(s.kind, s.start, s.end, {reserved: '예약', buffer: '', waiting: '대기', active: '사용 중'}[s.kind]);
    }
    if (item?.estimated_start_at) {
      block('mine', item.estimated_start_at, item.estimated_end_at, '내 선택');
    }
    find('[data-day-view]').hidden = false;
  }

  function drawAxis() {
    if (!axisState) return;
    const {origin, limit, span} = axisState;
    const hour = 3600000;
    const axis = find('.finder-axis');
    axis.replaceChildren();
    const width = strip.clientWidth || form.clientWidth;
    const step = Math.ceil(span / hour / Math.max(2, Math.min(9, Math.floor(width / 76))));
    const grid = span / (hour / 2) * 8 > width ? hour : hour / 2;
    strip.style.setProperty('--tick', (grid / span * 100) + '%');
    for (let t = origin; t <= limit; t += hour) {
      if (t !== limit && (t - origin) % (step * hour)) continue;
      if (t !== origin && t !== limit && limit - t < step * hour * 0.7) continue;
      const tick = document.createElement('span');
      tick.style.left = (t - origin) * 100 / span + '%';
      tick.textContent = t === limit ? '24:00' : clock.format(t);
      axis.append(tick);
    }
  }
  const resize = new ResizeObserver(drawAxis);
  resize.observe(strip);

  // Both click and drag are previews. The controller checks the whole interval
  // again before enabling submission, including buffers and overnight rules.
  let axisState, drag;
  const snap = x => {
    const {origin, limit, span, step} = axisState;
    const rect = strip.getBoundingClientRect();
    const raw = origin + (x - rect.left) * span / rect.width;
    return Math.max(origin, Math.min(limit, Math.round(raw / step) * step));
  };
  function interval(x) {
    const cursor = snap(x);
    const moved = Math.abs(x - drag.x) >= 4 && cursor !== drag.anchor;
    const from = moved ? Math.min(drag.anchor, cursor) : drag.anchor;
    const size = moved ? Math.abs(cursor - drag.anchor) / 60000 : Number(minutes.value || Math.min(...lengths));
    return {from, size, to: from + size * 60000};
  }
  function paintDrag(x) {
    const {origin, limit, span} = axisState;
    const {from, to, size} = interval(x);
    drag.band.style.left = (from - origin) * 100 / span + '%';
    drag.band.style.width = (Math.min(to, limit) - from) * 100 / span + '%';
    drag.band.classList.toggle('invalid', !lengths.includes(size) || from === limit);
    status.textContent = format(from) + ' – ' + format(to) + ' · ' + length(size);
  }
  strip.onpointerdown = event => {
    if (!axisState || !event.isPrimary || event.button !== 0 || drag) return;
    strip.setPointerCapture(event.pointerId);
    const band = document.createElement('span');
    band.className = 'selection-band';
    strip.append(band);
    drag = {id: event.pointerId, x: event.clientX, anchor: snap(event.clientX), band, message: status.textContent};
    paintDrag(event.clientX);
  };
  strip.onpointermove = event => {
    if (drag?.id === event.pointerId) paintDrag(event.clientX);
  };
  strip.onpointercancel = strip.onlostpointercapture = event => {
    if (drag?.id !== event.pointerId) return;
    drag.band.remove();
    status.textContent = drag.message;
    drag = null;
  };
  strip.onpointerup = event => {
    if (drag?.id !== event.pointerId) return;
    const {from, size} = interval(event.clientX);
    drag.band.remove();
    drag = null;
    if (!lengths.includes(size) || from === axisState.limit) {
      clearTimeout(timer);
      pending?.abort();
      status.textContent = '선택할 수 없는 구간입니다. 사용 시간 버튼에서 길이를 선택하세요.';
      submit.disabled = true;
      submit.textContent = '다시 선택하세요';
      return;
    }
    minutes.value = String(size);
    if (more) expand(Boolean(extra.querySelector(':checked')));
    start.value = date.value + 'T' + clock.format(from);
    select('reservation');
  };

  function choice(parent, text, type, value) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = text;
    button.setAttribute('aria-pressed', selected === type && (type === 'gap' ? gap.value === value : start.value === value));
    button.onclick = () => {
      if (type === 'gap') gap.value = value;
      else {
        date.value = value.slice(0, 10);
        start.value = value;
      }
      select(type);
    };
    parent.append(button);
    return button;
  }

  function showOptions(data) {
    const times = find('[data-times]');
    times.replaceChildren();
    for (const slot of data.slots) {
      const button = choice(times, slot.start.slice(11), 'reservation', slot.start);
      if (slot.start === data.recommended) {
        button.classList.add('recommended');
        button.textContent += ' 추천';
        button.title = '예약 사이에 짧은 공백을 적게 남기는 시각';
      }
      if (slot.start === start.value) times.scrollTop = button.offsetTop;
    }
    if (data.next_start) {
      const next = data.next_start;
      choice(times, '다음 가능 시각 · ' + next.slice(5, 10).replace('-', '/') + ' ' + next.slice(11), 'reservation', next);
    }
    find('[data-booking-note]').textContent = data.next_start
      ? '선택한 날짜에는 ' + length(Number(minutes.value)) + ' 연속 예약이 어렵습니다. 누르면 해당 날짜로 이동해 미리 봅니다.'
      : data.slots.length
      ? '추천은 짧은 공백을 줄이는 시각입니다. 준비 시간 포함 · 종료 시각 고정' : data.reasons.join(' ') || '예약 가능한 시각이 없습니다.';
    const openings = find('[data-gaps]');
    openings.replaceChildren();
    for (const g of data.gaps) {
      if (!g.end) continue;
      const n = Math.min(Number(minutes.value), g.minutes);
      const label = format(g.start) + ' – ' + format(g.end) + ' · 최대 ' + length(n);
      choice(openings, label, 'gap', g.start + '|' + g.end);
    }
    find('[data-openings]').hidden = !openings.childElementCount;
    find('[data-results]').hidden = false;
  }

  function select(type) {
    selected = type;
    mode.value = type === 'reservation' ? type : 'queue';
    if (type !== 'reservation') start.value = '';
    if (type !== 'queue') flex.checked = false;
    gap.disabled = type !== 'gap';
    if (gap.disabled) gap.value = '';
    const flexible = type === 'queue' && flex.checked;
    duration.value = type === 'gap' ? type : flexible ? 'flexible' : 'fixed';
    minimum.disabled = !flexible;
    minimum.required = flexible;
    minimum.max = minutes.value;
    find('[data-minimum]').hidden = !flexible;
    fast.setAttribute('aria-pressed', type === 'queue');
    refresh();
  }

  async function load(url, signal) {
    const response = await fetch(url, {signal});
    const data = await response.json();
    if (!data.ok) throw new Error(data.message || '일정을 확인할 수 없습니다.');
    return data;
  }

  function refresh() {
    clearTimeout(timer);
    pending?.abort();
    submit.disabled = true;
    preview.textContent = '';
    overlay = '';
    updateTimeline();
    lastRefresh = Date.now();
    if (!date.value || !date.validity.valid) {
      submit.textContent = '사용 시간 선택';
      find('[data-results]').hidden = find('[data-day-view]').hidden = true;
      status.textContent = '예약 가능한 날짜를 선택하세요.';
      return;
    }
    submit.textContent = '일정 확인 중';
    status.textContent = '사용 가능한 구간을 확인하고 있습니다.';
    pending = new AbortController();
    const signal = pending.signal;
    timer = setTimeout(async () => {
      try {
        const params = new URLSearchParams({day: date.value, minutes: minutes.value || Math.min(...lengths)});
        const data = await load('/platform/gpu-availability?' + params, signal);
        if (signal.aborted) return;
        if (!minutes.value) {
          draw(data);
          find('[data-results]').hidden = true;
          status.textContent = '필요한 시간을 선택하거나 시간표에서 원하는 구간을 드래그하세요.';
          submit.textContent = '사용 시간 선택';
          return;
        }
        if (selected === 'gap') {
          const [from, to] = gap.value.split('|');
          const current = data.gaps.find(g => g.end === to && Math.abs(Date.parse(g.start) - Date.parse(from)) < 120000);
          if (current) gap.value = current.start + '|' + current.end;
        }
        showOptions(data);
        draw(data);
        status.textContent = minutes.value === '480'
          ? '8시간 예약은 한국 시각 00:00부터 05:00 전까지 시작할 수 있습니다.'
          : '일반 대기는 현재부터 계산하며, 날짜는 예약과 빈 구간 조회에 적용됩니다.';
        find('[data-first]').textContent = '서비스 선택 필요';
        find('[data-wait]').textContent = '';
        if (!service.value) {
          submit.textContent = '서비스 선택 필요';
          return;
        }
        const query = new URLSearchParams({service: service.value, minutes: minutes.value, duration_mode: 'fixed'});
        if (!minimum.disabled) {
          if (!minimum.validity.valid) throw new Error('최소 사용 시간을 ' + minimum.min + '분 이상, ' + minutes.value + '분 이하로 입력하세요.');
          query.set('duration_mode', 'flexible');
          query.set('minimum_minutes', minimum.value);
        }
        const request = () => load('/platform/gpu-preview?' + query, signal);
        // Reservation admission and queue limits are independent.
        let result;
        try {
          result = await request();
          if (signal.aborted) return;
          const first = result.preview;
          find('[data-first]').textContent = first.estimated_start_at ? range(first) : '시작 시각 미정';
          find('[data-wait]').textContent = first.estimated_start_at
            ? (first.wait_minutes ? '약 ' + length(first.wait_minutes) + ' 뒤 시작 예상' : 'GPU 준비 후 시작 예상')
            : 'GPU 반환 확인 후 예상할 수 있습니다.';
        } catch (error) {
          if (signal.aborted) return;
          find('[data-first]').textContent = '대기 신청 불가';
          find('[data-wait]').textContent = error.message;
          if (selected === 'queue') throw error;
        }
        if (selected === 'reservation') {
          if (!data.slots.some(slot => slot.start === start.value)) {
            throw new Error(start.value.slice(11) + '부터 ' + length(Number(minutes.value)) + ' 예약은 불가능합니다. 가능한 시각을 다시 선택하세요.');
          }
          query.set('scheduled_at', start.value);
          result = await request();
        } else if (selected === 'gap') {
          query.set('duration_mode', 'gap');
          query.set('gap', gap.value);
          result = await request();
        }
        if (signal.aborted) return;
        const item = result.preview;
        if (selected === 'gap' && !item.estimated_start_at) throw new Error('해당 구간을 다시 선택하세요.');
        draw(data, item);
        overlay = result.timeline;
        updateTimeline();
        const booked = selected === 'reservation';
        const amount = length(item.estimated_minutes || Number(minutes.value));
        preview.textContent = item.estimated_start_at
          ? (booked ? '예약 구간　' : '예상 사용　') + range(item) + ' KST　·　' + amount
          : '일반 대기열에 등록됩니다. 시작 시각은 아직 정해지지 않았습니다.';
        const dateLabel = date.value === day.format(new Date(data.now)) ? '' : date.value.slice(5).replace('-', '/') + ' ';
        submit.textContent = booked ? dateLabel + start.value.slice(11) + ' 예약하기'
          : selected === 'gap' ? '이 구간에만 신청' : length(Number(minutes.value)) + (flex.checked ? ' 이내 대기 신청' : ' 대기 신청');
        submit.disabled = false;
      } catch (error) {
        if (signal.aborted) return;
        submit.textContent = '신청 불가';
        status.textContent = error.message;
      }
    }, 150);
  }

  fast.onclick = () => select('queue');
  flex.onchange = () => select('queue');
  minimum.oninput = refresh;
  for (const field of form.querySelectorAll('[name=minutes], [name=id], [name=date]')) {
    field.addEventListener('change', () => {
      if (field === date) find('[data-results]').hidden = find('[data-day-view]').hidden = true;
      if (more) expand(!extra.hidden);
      select(field === date ? 'queue' : selected === 'reservation' ? 'reservation' : 'queue');
    });
  }
  function afterSwap(event) {
    if (event.target.id !== 'queue-live') return;
    original = timeline()?.innerHTML || '';
    if (!drag && Date.now() - lastRefresh >= 60000) refresh();
    else if (overlay) updateTimeline();
  }
  document.body.addEventListener('htmx:afterSwap', afterSwap);
  select('queue');
  return () => {
    clearTimeout(timer);
    pending?.abort();
    resize.disconnect();
    document.body.removeEventListener('htmx:afterSwap', afterSwap);
  };
}

window.GnuvilUI.register(setupReservationForm);
