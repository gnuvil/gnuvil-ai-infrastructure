(() => {
  const button = document.getElementById('theme-toggle');
  const labels = {system: '시스템 테마', light: '라이트 모드', dark: '다크 모드'};
  let theme = 'system';
  try { theme = localStorage.getItem('gnuvil-theme') || 'system'; } catch (_) {}
  if (!(theme in labels)) theme = 'system';
  function apply() {
    document.documentElement.dataset.theme = theme;
    button.textContent = labels[theme];
    try { localStorage.setItem('gnuvil-theme', theme); } catch (_) {}
  }
  apply();
  button.addEventListener('click', () => {
    theme = {system: 'light', light: 'dark', dark: 'system'}[theme];
    apply();
  });
  document.body.addEventListener('htmx:configRequest', event => {
    event.detail.headers['X-CSRF-Token'] = document.getElementById('dashboard').dataset.csrf;
  });
  function showRequestError(event) {
    const badge = document.getElementById('connection-status');
    badge.textContent = '갱신 지연';
    badge.className = 'connection delayed';
    for (const action of document.querySelectorAll('#dashboard form button')) {
      action.disabled = true;
    }
    const status = event.detail.xhr?.status;
    let message = '상태 갱신이 지연되고 있습니다. 자동으로 다시 확인합니다.';
    if (event.detail.requestConfig?.verb === 'post') {
      message = '제어 요청 결과를 확인할 수 없습니다. 서비스 상태를 다시 확인해 주세요.';
    }
    if (status === 401 || status === 403) {
      message = '인증을 확인하려면 페이지를 새로고침해 주세요.';
    }
    document.getElementById('refresh-status').textContent = message;
  }
  for (const event of ['htmx:responseError', 'htmx:sendError', 'htmx:timeout']) {
    document.body.addEventListener(event, showRequestError);
  }
  let openCategories = {};
  document.body.addEventListener('htmx:beforeSwap', event => {
    if (event.detail.target?.id !== 'dashboard') return;
    openCategories = Object.fromEntries([...document.querySelectorAll('#dashboard details[id]')].map(item => [item.id, item.open]));
  });
  document.body.addEventListener('htmx:afterSwap', event => {
    if (event.detail.target?.id !== 'dashboard') return;
    for (const [id, isOpen] of Object.entries(openCategories)) {
      const item = document.getElementById(id);
      if (item) item.open = isOpen;
    }
  });
  const modelDialog = document.getElementById('model-dialog');
  const modelMessage = document.getElementById('model-message');
  const modelActionError = document.getElementById('model-action-error');
  const modelChoice = document.getElementById('model-choice');
  const modelCatalog = document.getElementById('model-catalog');
  const modelProgress = document.getElementById('model-progress');
  let catalogKey = '';
  let modelBusy = false;
  let downloadSample = null;
  const sizeText = bytes => `${(bytes / 1024 ** 3).toFixed(2)} GiB`;
  function showModelError(message) {
    modelActionError.textContent = message;
    modelActionError.hidden = false;
  }
  async function modelAction(action, payload) {
    modelActionError.hidden = true;
    modelActionError.textContent = '';
    const response = await fetch(`/models/${action}`, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': document.getElementById('dashboard').dataset.csrf}, body: JSON.stringify(payload)});
    const body = await response.json();
    if (!response.ok || !body.ok) throw new Error(body.message || body.detail || '요청을 처리할 수 없습니다.');
    await refreshModels();
  }
  async function refreshModels() {
    if (!modelDialog.open || modelBusy) return;
    modelBusy = true;
    try {
      const response = await fetch('/models', {cache: 'no-store'});
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || '모델 목록을 확인할 수 없습니다.');
      document.getElementById('model-storage').textContent = `사용 ${sizeText(data.used)} / 전체 ${sizeText(data.total)} · 여유 ${sizeText(data.free)}`;
      modelMessage.textContent = data.job.message || ({searching: '저장소를 확인하고 있습니다.', downloading: '모델을 다운로드하고 있습니다.'}[data.job.state] || '');
      modelProgress.hidden = data.job.state !== 'downloading';
      if (!modelProgress.hidden) {
        document.getElementById('model-progress-bar').value = 100 * data.job.bytes / data.job.total;
        const now = performance.now();
        let speed = '속도 계산 중';
        if (downloadSample && downloadSample.name === data.job.name && data.job.bytes >= downloadSample.bytes && now > downloadSample.time) {
          const bytesPerSecond = (data.job.bytes - downloadSample.bytes) * 1000 / (now - downloadSample.time);
          speed = bytesPerSecond >= 1024 ** 2 ? `${(bytesPerSecond / 1024 ** 2).toFixed(1)} MiB/s` : `${(bytesPerSecond / 1024).toFixed(1)} KiB/s`;
        }
        downloadSample = {name: data.job.name, bytes: data.job.bytes, time: now};
        document.getElementById('model-progress-text').textContent = `${data.job.name} · ${sizeText(data.job.bytes)} / ${sizeText(data.job.total)} · ${speed}`;
      } else {
        downloadSample = null;
      }
      const key = JSON.stringify([data.repo, data.commit, data.catalog]);
      if (key !== catalogKey) {
        catalogKey = key;
        modelChoice.replaceChildren();
        for (const file of data.catalog) {
          const option = document.createElement('option'); option.value = file.name; option.textContent = `${file.name} · ${sizeText(file.size)}`; modelChoice.append(option);
        }
      }
      modelCatalog.hidden = !data.catalog.length || !['ready', 'complete'].includes(data.job.state);
      const list = document.getElementById('model-list'); list.replaceChildren();
      if (!data.files.length) list.textContent = '설치된 GGUF 모델이 없습니다.';
      for (const file of data.files) {
        const row = document.createElement('div'); row.className = 'model-row';
        const info = document.createElement('div'); info.textContent = file.name;
        const size = document.createElement('small'); size.textContent = sizeText(file.size); info.append(size);
        const remove = document.createElement('button'); remove.type = 'button'; remove.className = 'button secondary model-delete';
        remove.setAttribute('aria-label', `${file.name} 삭제`);
        const icon = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        icon.setAttribute('viewBox', '0 0 24 24'); icon.setAttribute('fill', 'none'); icon.setAttribute('stroke', 'currentColor');
        icon.setAttribute('stroke-width', '1.8'); icon.setAttribute('stroke-linecap', 'round'); icon.setAttribute('stroke-linejoin', 'round'); icon.setAttribute('aria-hidden', 'true');
        const outline = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        outline.setAttribute('d', 'M4 7h16M9 7V4h6v3m3 0-1 13H7L6 7m4 4v5m4-5v5');
        icon.append(outline); remove.append(icon);
        remove.addEventListener('click', async () => {
          if (!window.confirm(`${file.name} 모델을 삭제할까요? 삭제하면 복구할 수 없습니다.`)) return;
          try { await modelAction('delete', {name: file.name, confirm: true}); } catch (error) { showModelError(error.message); }
        });
        row.append(info, remove); list.append(row);
      }
    } catch (error) { downloadSample = null; showModelError(error.message); }
    finally { modelBusy = false; }
  }
  document.body.addEventListener('click', event => { if (event.target.closest('[data-model-settings]')) { modelDialog.showModal(); refreshModels(); } });
  document.getElementById('model-close').addEventListener('click', () => modelDialog.close());
  modelDialog.addEventListener('close', () => { downloadSample = null; });
  document.getElementById('model-search').addEventListener('submit', async event => {
    event.preventDefault();
    try { await modelAction('inspect', {url: document.getElementById('model-url').value}); } catch (error) { showModelError(error.message); }
  });
  document.getElementById('model-download').addEventListener('click', async () => {
    try { await modelAction('download', {name: modelChoice.value}); } catch (error) { showModelError(error.message); }
  });
  setInterval(refreshModels, 2000);
  const range = document.getElementById('history-range');
  const graph = document.getElementById('history-graph');
  const historyStatus = document.getElementById('history-status');
  const hover = document.getElementById('history-hover');
  const hoverValue = document.getElementById('history-hover-value');
  const hoverTime = document.getElementById('history-hover-time');
  const dateFormat = new Intl.DateTimeFormat('ko-KR', {timeZone: 'Asia/Seoul', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit'});
  const detailFormat = new Intl.DateTimeFormat('ko-KR', {timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'});
  let historyData = null;
  let historyRequest = 0;
  graph.addEventListener('pointermove', event => {
    if (!historyData) return;
    const bounds = graph.getBoundingClientRect();
    const index = Math.max(0, Math.min(historyData.values.length - 1,
      Math.floor((event.clientX - bounds.left) / bounds.width * historyData.values.length)));
    const interval = (historyData.end - historyData.start) / historyData.values.length;
    const start = historyData.start + index * interval;
    const end = start + interval;
    const value = historyData.values[index];
    hoverValue.textContent = value === null ? '기록 없음' : `GPU 최고 사용률: ${value}%`;
    hoverTime.textContent = `${detailFormat.format(start * 1000)} ~ ${detailFormat.format(end * 1000)} KST`;
    hover.hidden = false;
    const x = event.clientX - bounds.left;
    const y = event.clientY - bounds.top;
    const left = x + 14 + hover.offsetWidth <= bounds.width ? x + 14 : x - hover.offsetWidth - 14;
    const top = y + 14 + hover.offsetHeight <= bounds.height ? y + 14 : y - hover.offsetHeight - 14;
    hover.style.left = `${Math.max(0, Math.min(left, bounds.width - hover.offsetWidth))}px`;
    hover.style.top = `${Math.max(0, Math.min(top, bounds.height - hover.offsetHeight))}px`;
  });
  graph.addEventListener('pointerleave', () => { hover.hidden = true; });
  async function updateHistory() {
    const request = ++historyRequest;
    try {
      const response = await fetch(`/gpu-history?seconds=${range.value}`, {cache: 'no-store'});
      if (!response.ok) throw new Error('history unavailable');
      const data = await response.json();
      if (request !== historyRequest) return;
      historyData = data;
      hover.hidden = true;
      graph.replaceChildren();
      const svgNS = 'http://www.w3.org/2000/svg';
      const width = 720 / data.values.length;
      let pathData = '';
      let connected = false;
      for (const [index, value] of data.values.entries()) {
        if (value === null) { connected = false; continue; }
        const x = (index + 0.5) * width;
        const y = 158 - value * 1.56;
        pathData += `${connected ? 'L' : 'M'}${x} ${y} `;
        if ((index === 0 || data.values[index - 1] === null) &&
            (index === data.values.length - 1 || data.values[index + 1] === null)) {
          const point = document.createElementNS(svgNS, 'circle');
          point.setAttribute('cx', x);
          point.setAttribute('cy', y);
          point.setAttribute('r', 2);
          graph.append(point);
        }
        connected = true;
      }
      const line = document.createElementNS(svgNS, 'path');
      line.setAttribute('d', pathData);
      line.setAttribute('fill', 'none');
      line.setAttribute('stroke', 'currentColor');
      line.setAttribute('stroke-width', '2');
      line.setAttribute('vector-effect', 'non-scaling-stroke');
      graph.append(line);
      document.getElementById('history-start').textContent = `${dateFormat.format(data.start * 1000)} KST`;
      document.getElementById('history-end').textContent = `${dateFormat.format(data.end * 1000)} KST`;
      const recorded = data.values.filter(value => value !== null);
      historyStatus.textContent = recorded.length ? `선택 기간 최고 ${Math.max(...recorded)}%` : '선택 기간 기록 없음';
    } catch (_) {
      if (request !== historyRequest) return;
      historyData = null;
      hover.hidden = true;
      graph.replaceChildren();
      document.getElementById('history-start').textContent = '';
      document.getElementById('history-end').textContent = '';
      historyStatus.textContent = 'GPU 기록을 가져올 수 없습니다. 잠시 후 다시 확인합니다.';
    }
  }
  range.addEventListener('change', updateHistory);
  updateHistory();
  setInterval(updateHistory, 15000);
})();
