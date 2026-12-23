// Live GPU job log page: resumes an SSE stream from the rendered tail and keeps
// the view pinned to the newest line unless the reader scrolls up.
(() => {
  window.GnuvilUI.register(page => {
    const root = page.querySelector('[data-gpu-log-stream]');
    if (!root) return undefined;
    const body = root.querySelector('#gpu-log-body');
    const status = root.querySelector('#log-status');
    const follow = root.querySelector('#log-follow');
    const jumpRow = root.querySelector('#log-jump');
    const jumpButton = root.querySelector('#log-jump-button');
    const jumpCount = root.querySelector('#log-jump-count');
    const errorBox = root.querySelector('#log-error');
    const errorMessage = root.querySelector('#log-error-message');
    const retryButton = root.querySelector('#log-retry');
    let cursorUs = root.dataset.cursorUs ? Number(root.dataset.cursorUs) : null;
    let seen = Number(root.dataset.cursorSeen) || 0;
    let source = null;
    let retryTimer = null;
    let stopped = false;
    let lost = false;
    let unread = 0;
    let pinned = true;

    const setStatus = (tone, text) => { status.className = 'badge ' + tone; status.textContent = text; };
    const nearBottom = () => body.scrollHeight - body.scrollTop - body.clientHeight <= 32;
    const toBottom = () => {
      body.scrollTop = body.scrollHeight;
      pinned = true;
      follow.checked = true;
      unread = 0;
      jumpRow.hidden = true;
    };

    body.addEventListener('scroll', () => {
      pinned = nearBottom();
      follow.checked = pinned;
      if (pinned) { unread = 0; jumpRow.hidden = true; }
    });
    follow.addEventListener('change', () => { pinned = follow.checked; if (pinned) toBottom(); });
    jumpButton.addEventListener('click', toBottom);
    retryButton.addEventListener('click', () => {
      body.replaceChildren();
      cursorUs = null;
      seen = 0;
      unread = 0;
      jumpRow.hidden = true;
      errorBox.hidden = true;
      stopped = false;
      setStatus('badge-info', '연결 중');
      connect();
    });

    function connect() {
      if (stopped) return;
      const params = new URLSearchParams();
      if (cursorUs !== null) { params.set('after', String(cursorUs)); params.set('seen', String(seen)); }
      const query = params.toString();
      source = new EventSource(root.dataset.streamUrl + (query ? '?' + query : ''));
      source.onopen = () => {
        if (lost) { lost = false; setStatus('badge-success', '실행 중'); }
      };
      source.onmessage = event => {
        let data;
        try { data = JSON.parse(event.data); } catch (_) { return; }
        if (typeof data.cursor === 'number') { cursorUs = data.cursor; seen = data.seen; }
        if (data.type === 'lines' && Array.isArray(data.lines)) {
          const fragment = document.createDocumentFragment();
          for (const line of data.lines) fragment.appendChild(document.createTextNode(line.text + '\n'));
          body.appendChild(fragment);
          setStatus('badge-success', '실행 중');
          if (pinned || follow.checked) toBottom();
          else { unread += data.lines.length; jumpCount.textContent = '새 로그 ' + unread + '줄'; jumpRow.hidden = false; }
        } else if (data.type === 'done') {
          stopped = true;
          source.close();
          follow.disabled = true;
          setStatus(data.exit_code ? 'badge-warning' : 'badge-info',
                    data.exit_code ? '종료 · 종료 코드 ' + data.exit_code : '종료');
        } else if (data.type === 'error') {
          stopped = true;
          source.close();
          setStatus('badge-danger', '오류');
          errorMessage.textContent = data.message || '로그 스트림을 확인할 수 없습니다.';
          errorBox.hidden = false;
        }
      };
      source.onerror = () => {
        if (stopped) return;
        // CLOSED means a permanent refusal (auth, 4xx/5xx); retrying cannot help.
        const fatal = source.readyState === EventSource.CLOSED;
        source.close();
        if (fatal) {
          setStatus('badge-danger', '연결할 수 없습니다');
          errorMessage.textContent = '로그 스트림에 연결할 수 없습니다. 페이지를 새로고침해 주세요.';
          errorBox.hidden = false;
          return;
        }
        lost = true;
        setStatus('badge-info', '연결 끊김 · 재시도 중');
        retryTimer = setTimeout(connect, 3000);
      };
    }

    // The page rendered the recent tail; start pinned to the newest line.
    toBottom();
    connect();
    return () => {
      stopped = true;
      clearTimeout(retryTimer);
      if (source) source.close();
    };
  });
})();