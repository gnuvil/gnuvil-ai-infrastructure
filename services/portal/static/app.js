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
  const range = document.getElementById('history-range');
  const graph = document.getElementById('history-graph');
  const historyStatus = document.getElementById('history-status');
  const dateFormat = new Intl.DateTimeFormat('ko-KR', {timeZone: 'Asia/Seoul', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit'});
  let historyRequest = 0;
  async function updateHistory() {
    const request = ++historyRequest;
    try {
      const response = await fetch(`/gpu-history?seconds=${range.value}`, {cache: 'no-store'});
      if (!response.ok) throw new Error('history unavailable');
      const data = await response.json();
      if (request !== historyRequest) return;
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
      historyStatus.textContent = recorded.length ? `기록된 구간의 최고 사용률 ${Math.max(...recorded)}%` : '선택한 기간에 수집된 기록이 없습니다.';
    } catch (_) {
      if (request !== historyRequest) return;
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
