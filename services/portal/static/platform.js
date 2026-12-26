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
  const controls = form.elements;
  const { mode, date, minutes, scheduled_at: start, duration_mode: duration, minimum_minutes: minimum } = controls;
  const service = controls.namedItem('id');
  const fields = form.querySelector('[data-reservation-fields]');
  const feedback = form.querySelector('[data-reservation-feedback]');
  const forecast = form.querySelector('[data-gpu-preview]');
  // Polling replaces the timeline node, so query it fresh instead of keeping a
  // reference that goes stale after the first refresh.
  const timelineNode = () => page.querySelector('[data-gpu-timeline]');
  let serverTimeline = timelineNode()?.innerHTML ?? '';
  let previewTimeline = null;
  let previewMinute;
  const submit = form.querySelector('button[type="submit"]');
  const formatter = new Intl.DateTimeFormat('ko-KR', { timeZone: 'Asia/Seoul', month: 'numeric',
    day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  let slotsRequest, previewRequest, timer;

  const format = value => formatter.format(new Date(value));
  const allowedToSubmit = () => mode.value !== 'reservation' || Boolean(start.value);
  const restoreTimeline = () => {
    const node = timelineNode();
    if (!node) return;
    node.innerHTML = serverTimeline;
    window.GnuvilUI.formatTimes(node);
  };
  const applyPreviewTimeline = html => {
    previewTimeline = html;
    const node = timelineNode();
    if (!node) return;
    node.innerHTML = html;
    window.GnuvilUI.formatTimes(node);
  };
  // A live refresh restores the server timeline; put the pending preview back.
  const afterLiveSwap = event => {
    if (event.target.id !== 'queue-live') return;
    const node = timelineNode();
    if (node) serverTimeline = node.innerHTML;
    if (!previewTimeline) return;
    // A cached preview includes the current-time marker and relative labels.
    if (previewMinute !== Math.floor(Date.now() / 60000)) refreshPreview();
    else applyPreviewTimeline(previewTimeline);
  };
  document.body.addEventListener('htmx:afterSwap', afterLiveSwap);

  function refreshPreview() {
    clearTimeout(timer);
    previewRequest?.abort();
    previewTimeline = null;
    restoreTimeline();
    forecast.textContent = '';
    submit.disabled = !allowedToSubmit();
    if (!service.value || !allowedToSubmit()) return;
    const current = new AbortController();
    previewRequest = current;
    const selection = mode.value === 'reservation' ? 'fixed' : duration.value;
    const query = new URLSearchParams({ service: service.value, minutes: minutes.value, duration_mode: selection });
    if (mode.value === 'reservation') query.set('scheduled_at', start.value);
    if (selection === 'flexible') {
      if (!minimum.value || !minimum.validity.valid) {
        submit.disabled = true;
        forecast.textContent = '정책 범위에 맞는 최소 사용 시간을 입력하세요.';
        return;
      }
      query.set('minimum_minutes', minimum.value);
    }
    forecast.textContent = '예상 배정을 계산하는 중입니다.';
    timer = setTimeout(async () => {
      try {
        const response = await fetch('/platform/gpu-preview?' + query, { signal: current.signal });
        const result = await response.json();
        if (current.signal.aborted) return;
        if (!result.ok) {
          submit.disabled = response.status === 400 || response.status === 403;
          forecast.textContent = result.message || '예상 배정을 확인할 수 없습니다.';
          return;
        }
        const item = result.preview;
        if (!item.estimated_start_at) {
          forecast.textContent = 'GPU 반환이 확인된 뒤에 시작 시각을 예상할 수 있습니다.';
          return;
        }
        const note = item.fallback ? '다음 예약 전에는 배정할 수 없어 이후 기본 사용 시간을 예상합니다.'
          : selection === 'flexible' && item.estimated_minutes < item.requested_minutes
            ? '희망 시간보다 ' + (item.requested_minutes - item.estimated_minutes) + '분 단축 예상'
            : item.after_reservation ? '다음 확정 예약 전에는 요청 시간이 들어가지 않습니다.' : '';
        forecast.replaceChildren();
        const chip = (label, value) => {
          const span = document.createElement('span');
          span.className = 'preview-item';
          const strong = document.createElement('b');
          strong.textContent = label;
          span.append(strong, value);
          forecast.append(span);
        };
        chip('예상 시작', format(item.estimated_start_at));
        chip('종료', format(item.estimated_end_at) + ' (KST)');
        chip('대기', item.wait_minutes + '분');
        chip('할당', item.estimated_minutes + '분');
        if (note) {
          const aside = document.createElement('span');
          aside.className = 'preview-note';
          aside.textContent = note;
          forecast.append(aside);
        }
        previewMinute = Math.floor(Date.now() / 60000);
        applyPreviewTimeline(result.timeline);
      } catch (error) {
        if (!current.signal.aborted) forecast.textContent = '예상 배정을 확인할 수 없습니다.';
      }
    }, 250);
  }

  async function refreshSlots() {
    slotsRequest?.abort();
    const scheduled = mode.value === 'reservation';
    fields.hidden = !scheduled;
    date.required = scheduled;
    start.required = scheduled;
    feedback.textContent = '';
    const previous = start.value;
    start.replaceChildren(new Option('시작 시각 선택', ''));
    refreshPreview();
    if (!scheduled || !date.value) return;
    const current = new AbortController();
    slotsRequest = current;
    const query = new URLSearchParams({ day: date.value, minutes: minutes.value });
    feedback.textContent = '예약 가능 시각을 확인하는 중입니다.';
    try {
      const response = await fetch('/platform/gpu-availability?' + query, { signal: current.signal });
      const result = await response.json();
      if (current.signal.aborted) return;
      if (!result.ok) {
        feedback.textContent = result.message || '예약 가능 시각을 확인할 수 없습니다.';
        return;
      }
      for (const slot of result.slots) {
        const option = new Option(slot.start.slice(11), slot.start);
        option.dataset.end = slot.end.replace('T', ' ');
        start.add(option);
      }
      if (Array.from(start.options).some(option => option.value === previous)) start.value = previous;
      feedback.textContent = result.slots.length
        ? (start.value ? '종료 예정 ' + start.selectedOptions[0].dataset.end + ' (KST)' : '예약 가능한 시작 시각을 선택하세요.')
        : result.reasons.join(' ') || '이 날짜에는 예약 가능한 시각이 없습니다.';
      refreshPreview();
    } catch (error) {
      if (!current.signal.aborted) feedback.textContent = '예약 가능 시각을 확인할 수 없습니다.';
    }
  }

  function updateDurationControls() {
    const scheduled = mode.value === 'reservation';
    const flexible = !scheduled && duration.value === 'flexible';
    const until = !scheduled && duration.value === 'until';
    form.querySelector('[data-duration-mode]').hidden = scheduled;
    form.querySelector('[data-minimum-duration]').hidden = !flexible;
    form.querySelector('[data-until-hint]').hidden = !until;
    form.querySelector('[data-duration-label]').parentElement.hidden = until;
    minimum.disabled = !flexible;
    minimum.required = flexible;
    minimum.max = flexible ? minutes.value : '';
  }

  start.addEventListener('change', () => {
    feedback.textContent = start.value ? '종료 예정 ' + start.selectedOptions[0].dataset.end + ' (KST)' : '시작 시각을 선택하세요.';
    refreshPreview();
  });
  for (const field of [mode, date, minutes]) field.addEventListener('change', () => {
    updateDurationControls();
    refreshSlots();
  });
  duration.addEventListener('change', () => {
    updateDurationControls();
    refreshPreview();
  });
  service.addEventListener('change', refreshPreview);
  minimum.addEventListener('input', refreshPreview);
  updateDurationControls();
  refreshSlots();
  return () => {
    clearTimeout(timer);
    slotsRequest?.abort();
    previewRequest?.abort();
    document.body.removeEventListener('htmx:afterSwap', afterLiveSwap);
  };
}

window.GnuvilUI.register(setupReservationForm);
