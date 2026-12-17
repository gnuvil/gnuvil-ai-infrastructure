// Loaded only in the lease owner's PolyStrata chat, after the pinned client.
(() => {
  const brand = document.querySelector(".st-header__brand");
  brand.textContent = "PolyStrata";
  brand.href = "https://github.com/simplexai-labs/PolyStrata";
  const bar = document.createElement("div");
  bar.style.cssText = "display:flex;flex-wrap:wrap;gap:.5rem;align-items:center;padding:.4rem 1rem";
  const select = document.createElement("select");
  select.setAttribute("aria-label", "추론 모델");
  select.style.cssText = "max-width:100%;padding:.45rem;border-radius:.5rem;color:CanvasText;background:Canvas";
  const button = document.createElement("button");
  button.className = "st-btn st-btn--secondary";
  button.textContent = "모델 전환";
  const status = document.createElement("span");
  status.setAttribute("role", "status");
  bar.append(select, button, status);
  document.querySelector(".st-header").after(bar);
  const stop = document.getElementById("stop-btn");
  const input = document.getElementById("input");
  let current, timer, locked = true, active = false, pending = false;
  function update() {
    select.disabled = locked || active || !stop.hidden;
    button.disabled = select.disabled || !select.value || select.value === current;
    if (input) input.readOnly = locked;
  }
  new MutationObserver(update).observe(stop, {attributes: true, attributeFilter: ["hidden"]});
  select.onchange = update;
  document.getElementById("composer").addEventListener("submit", event => {
    if (locked) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, true);
  async function refresh() {
    clearTimeout(timer);
    pending = true;
    try {
      const response = await fetch("api/models");
      if (!response.ok) throw new Error();
      const doc = await response.json();
      const row = doc.models.find(m => m.id === doc.current);
      if (!select.options.length) {
        for (const m of doc.models) select.add(new Option(m.display_name, m.id));
      }
      for (const option of select.options) {
        option.disabled = doc.models.find(m => m.id === option.value).status === "unavailable";
      }
      if (current !== doc.current || locked) {
        select.value = doc.switching || doc.current;
        if (!doc.switching) await loadHealth();
      }
      current = doc.current;
      active = doc.active;
      locked = !!doc.switching || row.status !== "loaded";
      status.textContent = doc.switching ? "모델 전환 중…" :
        doc.failed === "restored" ? "전환 실패 · 이전 모델을 복구했습니다." :
        doc.failed || locked ? "로드 상태를 확인해 주세요." :
        active ? "요청 처리 중" : row.display_name + " · " + (row.context / 1024) + "K";
    } catch {
      locked = true;
      status.textContent = "사용권과 모델 상태를 확인하고 있습니다.";
    } finally {
      pending = false;
      update();
      timer = setTimeout(refresh, locked ? 2500 : 12000);
    }
  }
  button.onclick = async () => {
    if (pending || button.disabled) return;
    clearTimeout(timer);
    locked = true;
    update();
    status.textContent = "전환 요청 중…";
    try {
      const response = await fetch("api/models/load", {
        method: "POST", body: JSON.stringify({model: select.value}),
        headers: {"Content-Type": "application/json",
          "X-CSRF-Token": document.querySelector('meta[name="csrf"]').content}
      });
      if (!response.ok) throw new Error();
      await refresh();
    } catch {
      status.textContent = "전환 요청을 확인할 수 없습니다. 진행 중인 작업과 사용권을 확인해 주세요.";
      timer = setTimeout(refresh, 3500);
    }
  };
  update();
  refresh();
})();
