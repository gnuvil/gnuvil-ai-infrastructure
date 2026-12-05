(() => {
  const modelPage = document.getElementById('model-page');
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
    const response = await fetch(`/models/${action}`, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': modelPage.dataset.csrf}, body: JSON.stringify(payload)});
    const body = await response.json();
    if (!response.ok || !body.ok) throw new Error(body.message || body.detail || '요청을 처리할 수 없습니다.');
    await refreshModels();
  }
  async function refreshModels() {
    if (modelBusy || document.getElementById('model-list').contains(document.activeElement)) return;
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
  document.getElementById('model-search').addEventListener('submit', async event => {
    event.preventDefault();
    try { await modelAction('inspect', {url: document.getElementById('model-url').value}); } catch (error) { showModelError(error.message); }
  });
  document.getElementById('model-download').addEventListener('click', async () => {
    try { await modelAction('download', {name: modelChoice.value}); } catch (error) { showModelError(error.message); }
  });
  refreshModels();
  setInterval(refreshModels, 2000);
})();
