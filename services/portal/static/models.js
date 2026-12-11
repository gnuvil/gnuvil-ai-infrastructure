// llama.cpp model manager.
(() => {
  const sizeText = bytes => `${(bytes / 1024 ** 3).toFixed(2)} GiB`;

  window.GnuvilUI.register(page => {
    const modelPage = page.querySelector('#model-page');
    if (!modelPage) return undefined;
    const find = id => modelPage.querySelector(`#${id}`);
    const modelMessage = find('model-message');
    const modelActionError = find('model-action-error');
    const modelChoice = find('model-choice');
    const modelCatalog = find('model-catalog');
    const modelProgress = find('model-progress');
    const list = find('model-list');
    let catalogKey = '';
    let filesKey = null;
    let modelBusy = false;
    let downloadSample = null;
    let gone = false;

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
      if (gone || modelBusy) return;
      modelBusy = true;
      try {
        const response = await fetch('/models', {cache: 'no-store'});
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '모델 목록을 확인할 수 없습니다.');
        find('model-storage').textContent = `사용 ${sizeText(data.used)} / 전체 ${sizeText(data.total)} · 여유 ${sizeText(data.free)}`;
        find('model-storage-bar').value = data.total ? 100 * data.used / data.total : 0;
        modelMessage.textContent = data.job.message || ({searching: '저장소를 확인하고 있습니다.', downloading: '모델을 다운로드하고 있습니다.'}[data.job.state] || '');
        modelProgress.hidden = data.job.state !== 'downloading';
        if (!modelProgress.hidden) {
          find('model-progress-bar').value = 100 * data.job.bytes / data.job.total;
          const now = performance.now();
          let speed = '속도 계산 중';
          if (downloadSample && downloadSample.name === data.job.name && data.job.bytes >= downloadSample.bytes && now > downloadSample.time) {
            const bytesPerSecond = (data.job.bytes - downloadSample.bytes) * 1000 / (now - downloadSample.time);
            speed = bytesPerSecond >= 1024 ** 2 ? `${(bytesPerSecond / 1024 ** 2).toFixed(1)} MiB/s` : `${(bytesPerSecond / 1024).toFixed(1)} KiB/s`;
          }
          downloadSample = {name: data.job.name, bytes: data.job.bytes, time: now};
          find('model-progress-text').textContent = `${data.job.name} · ${sizeText(data.job.bytes)} / ${sizeText(data.job.total)} · ${speed}`;
        } else {
          downloadSample = null;
        }
        const nextKey = JSON.stringify([data.repo, data.commit, data.catalog]);
        if (nextKey !== catalogKey) {
          catalogKey = nextKey;
          modelChoice.replaceChildren(...data.catalog.map(file => new Option(`${file.name} · ${sizeText(file.size)}`, file.name)));
        }
        modelCatalog.hidden = !data.catalog.length || !['ready', 'complete'].includes(data.job.state);
        // Redraw only when the files change, so a refresh never steals focus or a click.
        const nextFiles = JSON.stringify(data.files);
        if (nextFiles === filesKey) return;
        filesKey = nextFiles;
        list.replaceChildren();
        if (!data.files.length) {
          const empty = document.createElement('p');
          empty.className = 'empty-state';
          empty.textContent = '설치된 GGUF 모델이 없습니다.';
          list.append(empty);
        }
        for (const file of data.files) {
          const row = document.createElement('div'); row.className = 'model-row';
          const info = document.createElement('div'); info.className = 'break'; info.textContent = file.name;
          const size = document.createElement('small'); size.textContent = sizeText(file.size); info.append(size);
          const remove = document.createElement('button'); remove.type = 'button'; remove.className = 'btn btn-danger btn-icon model-delete';
          remove.setAttribute('aria-label', `${file.name} 삭제`);
          remove.dataset.tooltip = '삭제';
          remove.append(window.GnuvilUI.icon('trash'));
          remove.addEventListener('click', async () => {
            if (!await window.GnuvilUI.confirm(`${file.name} 모델을 삭제할까요? 삭제하면 복구할 수 없습니다.`)) return;
            try { await modelAction('delete', {name: file.name, confirm: true}); window.GnuvilUI.toast('모델을 삭제했습니다.'); }
            catch (error) { showModelError(error.message); }
          });
          row.append(info, remove); list.append(row);
        }
      } catch (error) { downloadSample = null; showModelError(error.message); }
      finally { modelBusy = false; }
    }
    find('model-search').addEventListener('submit', async event => {
      event.preventDefault();
      try { await modelAction('inspect', {url: find('model-url').value}); } catch (error) { showModelError(error.message); }
    });
    find('model-download').addEventListener('click', async () => {
      try { await modelAction('download', {name: modelChoice.value}); } catch (error) { showModelError(error.message); }
    });
    refreshModels();
    const timer = setInterval(refreshModels, 2000);
    return () => { gone = true; clearInterval(timer); };
  });
})();
