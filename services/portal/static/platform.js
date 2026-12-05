(() => {
  const root = document.querySelector('.platform');
  const discordConnect = document.querySelector('#discord-connect');
  if (discordConnect) discordConnect.addEventListener('click', async () => {
    const status = document.querySelector('#discord-connect-status');
    discordConnect.disabled = true;
    try {
      const response = await fetch('/platform/discord/begin', {method:'POST', body:new URLSearchParams(), headers:{'X-CSRF-Token':root.dataset.csrf}});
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
  for (const time of document.querySelectorAll('time[data-local-time]')) {
    const date = new Date(time.dateTime);
    if (!Number.isNaN(date.getTime())) time.textContent = new Intl.DateTimeFormat(undefined, {dateStyle:'medium', timeStyle:'medium'}).format(date);
  }
  const mode = document.querySelector('select[name=mode]');
  const localButton = document.querySelector('#load-local-images');
  if (localButton) {
    const status = document.querySelector('#local-images-status');
    const label = document.querySelector('#local-images-label');
    const select = document.querySelector('#local-images-select');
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
        const response = await fetch('/platform/local-images', {cache:'no-store'});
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
  const port = document.querySelector('[data-service-only]');
  if (mode && port) {
    const updateMode = () => { port.hidden = mode.value === 'job'; };
    mode.addEventListener('change', updateMode);
    updateMode();
  }
  const webAccess = document.querySelector('[data-cpu-web-access]');
  if (webAccess) {
    const gpu = webAccess.form.elements.gpu;
    const updateAccess = () => {
      webAccess.hidden = mode.value !== 'service' || gpu.value !== 'no';
      webAccess.disabled = webAccess.hidden;
    };
    mode.addEventListener('change', updateAccess);
    gpu.addEventListener('change', updateAccess);
    updateAccess();
  }
  const inspectButton = document.querySelector('#inspect-registration-image');
  if (inspectButton) {
    const {image, port: portInput} = inspectButton.form.elements;
    const status = document.querySelector('#registration-image-status');
    const portsLabel = document.querySelector('#registration-image-ports');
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
          method:'POST', body:new URLSearchParams({image:imageId}), headers:{'X-CSRF-Token':root.dataset.csrf}
        });
        const result = await response.json();
        if (!response.ok || !result.ok) throw new Error(result.message);
        if (image.value.trim() !== imageId) return;
        const data = result.inspection;
        const ports = data.exposed_ports.filter(port => port.endsWith('/tcp')).map(port => port.split('/')[0]);
        portsSelect.replaceChildren(new Option('포트 후보 선택', ''), ...ports.map(port => new Option(port, port)));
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
  const duration = ms => { const seconds = Math.max(0, Math.floor(ms / 1000)); return `${Math.floor(seconds / 3600)}시간 ${Math.floor(seconds % 3600 / 60)}분 ${seconds % 60}초`; };
  if (window.gnuvilLeaseTimer) clearInterval(window.gnuvilLeaseTimer);
  const expiry = document.querySelector('[data-lease-expiry]');
  if (expiry) {
    const updateExpiry = () => {
      const end = Date.parse(expiry.dataset.leaseExpiry);
      expiry.textContent = !Number.isFinite(end) ? '남은 시간 확인 불가' : end <= Date.now() ? '기한 도달 · 작업 상태 확인 필요' : `남은 시간 ${duration(end - Date.now())}`;
    };
    updateExpiry();
    window.gnuvilLeaseTimer = setInterval(updateExpiry, 1000);
  }
  for (const entry of document.querySelectorAll('.job-entry')) {
    const created = Date.parse(entry.dataset.jobCreated), started = Date.parse(entry.dataset.jobStarted), ended = Date.parse(entry.dataset.jobEnded);
    const parts = [];
    if (Number.isFinite(created) && Number.isFinite(started) && started >= created) parts.push(`대기 ${duration(started-created)}`);
    if (Number.isFinite(started) && Number.isFinite(ended) && ended >= started) parts.push(`실행 ${duration(ended-started)}`);
    entry.querySelector('.job-duration').textContent = parts.join(' · ');
  }
  for (const form of document.querySelectorAll('form.platform-form, form.platform-actions')) {
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const submitter = event.submitter;
      if (submitter?.dataset.confirm && !window.confirm(submitter.dataset.confirm)) return;
      const body = new URLSearchParams(new FormData(form));
      if (submitter && submitter.name) body.append(submitter.name, submitter.value);
      const action = submitter?.hasAttribute('formaction') ? submitter.formAction : form.action;
      for (const button of form.querySelectorAll('button')) button.disabled = true;
      try {
        const response = await fetch(action, {method:'POST', body, headers:{'X-CSRF-Token':root.dataset.csrf}});
        const html = await response.text();
        if (response.headers.get('content-type')?.includes('text/html')) {
          const destination = response.headers.get('X-Portal-Page');
          if (destination && destination.startsWith('/platform') && destination !== location.pathname) history.pushState(null, '', destination);
          document.open(); document.write(html); document.close();
        } else throw new Error('요청을 처리하지 못했습니다.');
      } catch (_) {
        alert('요청 결과를 확인할 수 없습니다. 잠시 후 다시 확인해 주세요.');
        for (const button of form.querySelectorAll('button')) button.disabled = false;
      }
    });
  }
  window.addEventListener('popstate', () => location.reload());
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') for (const detail of document.querySelectorAll('.help details[open]')) detail.open = false;
  });
  document.addEventListener('click', event => {
    for (const detail of document.querySelectorAll('.help details[open]')) if (!detail.contains(event.target)) detail.open = false;
  });
})();
