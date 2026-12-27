// Each page insertion (including portal navigation) owns one request and its cancellation.
customElements.define('llm-test', class extends HTMLElement {
  connectedCallback() {
    const get = selector => this.querySelector(selector);
    const select = get('select'), prompt = get('textarea'), run = get('[data-run]');
    const stop = get('[data-stop]'), refresh = get('[data-refresh]'), load = get('[data-load]');
    const state = get('[data-state]'), answer = get('[data-answer]'), stats = get('[data-stats]');
    let pending = false, switching = false, current, active, ready = false;
    const update = () => {
      refresh.disabled = pending;
      select.disabled = pending || switching || !ready;
      if (load) load.disabled = select.disabled || active || !select.value || current === select.value;
      run.disabled = select.disabled || !select.value || !prompt.value.trim() || (load && select.value !== current);
    };
    select.onchange = prompt.oninput = update;
    stop.onclick = () => this.controller?.abort();
    const request = async (path, body) => {
      this.controller = new AbortController();
      const response = await fetch('/llm-test/' + this.dataset.service + '/' + path, {
        signal: this.controller.signal, redirect: 'error',
        ...(body ? {method: 'POST', headers: {'Content-Type': 'application/json',
          'X-CSRF-Token': this.dataset.csrf}, body: JSON.stringify(body)} : {})
      });
      if (!response.ok) {
        const doc = await response.json().catch(() => ({}));
        throw new Error(doc.detail || doc.error?.message || '요청 실패 (HTTP ' + response.status + ')');
      }
      return response;
    };
    const models = async (change = false) => {
      clearTimeout(this.timer);
      pending = true;
      ready = false;
      update();
      state.textContent = change ? '전환 요청 중…' : '모델 조회 중…';
      try {
        if (change) await request('load', {model: select.value});
        const doc = await (await request('models')).json();
        const rows = load ? doc.models : doc.data;
        const previous = select.value;
        select.replaceChildren();
        for (const row of rows) {
          const option = new Option(row.display_name || row.id, row.id);
          option.disabled = row.status === 'unavailable';
          select.add(option);
        }
        switching = Boolean(doc.switching);
        active = doc.active;
        current = doc.current;
        if (load) select.value = doc.switching || current;
        else if (rows.some(row => row.id === previous)) select.value = previous;
        ready = load ? rows.some(row => row.id === current && row.status === 'loaded') : !!rows.length;
        state.textContent = switching ? '모델 전환 중…' : doc.failed ? '전환 실패 · 현재 모델을 확인해 주세요.' :
          !ready ? '준비된 모델이 없습니다.' : active ? '요청 처리 중' :
          load ? '현재 모델 · ' + current : rows.length + '개 모델';
        if ((switching || active) && this.isConnected) this.timer = setTimeout(models, 2500);
      } catch (error) {
        state.textContent = error.message;
      } finally {
        pending = false;
        update();
      }
    };
    refresh.onclick = () => models();
    if (load) load.onclick = () => models(true);
    run.onclick = async () => {
      clearTimeout(this.timer);
      pending = true;
      update();
      stop.hidden = false;
      answer.textContent = stats.textContent = '';
      state.textContent = '응답 대기 중…';
      const start = performance.now();
      let first, usage, complete = false;
      const consume = doc => {
        if (doc.error) throw new Error(doc.error.message || '추론 실패');
        const choice = doc.choices?.[0];
        if (doc.usage) usage = doc.usage;
        if (choice?.finish_reason) complete = true;
        const delta = choice?.delta || choice?.message;
        const text = delta?.content || delta?.reasoning_content;
        if (text) {
          first ??= performance.now();
          state.textContent = '응답 수신 중…';
          answer.textContent += text;
        }
      };
      try {
        const res = await request('run', {model: select.value, prompt: prompt.value});
        if (res.headers.get('content-type')?.includes('text/event-stream')) {
          const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
          let buffer = '';
          while (true) {
            const {value, done} = await reader.read();
            const lines = (buffer + (value || '')).split(/\r?\n/);
            buffer = done ? '' : lines.pop();
            for (const line of lines) {
              if (!line.startsWith('data:')) continue;
              const data = line.slice(5).trim();
              if (data === '[DONE]') complete = true;
              else if (data) consume(JSON.parse(data));
            }
            if (done) break;
          }
        } else {
          consume(await res.json());
          complete = true;
        }
        if (!complete) throw new Error('응답이 중간에 끊겼습니다.');
        const end = performance.now();
        const parts = ['전체 ' + ((end - start) / 1000).toFixed(2) + '초'];
        if (first) parts.push('첫 응답 ' + ((first - start) / 1000).toFixed(2) + '초');
        if (Number.isInteger(usage?.prompt_tokens)) parts.push('입력 ' + usage.prompt_tokens + ' 토큰');
        if (Number.isInteger(usage?.completion_tokens)) {
          parts.push('출력 ' + usage.completion_tokens + ' 토큰');
          if (first && end > first && usage.completion_tokens > 1)
            parts.push('약 ' + ((usage.completion_tokens - 1) * 1000 / (end - first)).toFixed(1) + ' tok/s');
        } else parts.push('출력 토큰 수 미제공');
        stats.textContent = parts.join(' · ');
        state.textContent = '완료';
      } catch (error) {
        this.controller?.abort();
        state.textContent = error.name === 'AbortError' ? '중지됨' : error.message;
      } finally {
        pending = false;
        stop.hidden = true;
        update();
      }
    };
    if (location.hash === '#api-test') models();
    else update();
  }
  disconnectedCallback() {
    clearTimeout(this.timer);
    this.controller?.abort();
  }
});
