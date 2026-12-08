"use strict";
const $ = (id) => document.getElementById(id);
const STATUS = {queued: "대기", running: "빚는 중", done: "완성", failed: "실패", canceled: "취소됨", interrupted: "일시정지"};
const FILES = [
  ["model.glb", "최종 모델 (GLB)"], ["textured.glb", "리깅 전 (GLB)"], ["shape.glb", "형태만 (GLB)"],
  ["preview.jpg", "미리보기"], ["preview_detail.jpg", "확대 미리보기"], ["views.png", "다시점 텍스처"], ["input.png", "배경 지운 원본"],
];
let jobs = [], selected = null, file = null, timer = null;
const extras = {};   // left / back / right drawings of the same character

async function api(path, options = {}) {
  const response = await fetch(path, {credentials: "same-origin", ...options});
  const body = response.headers.get("content-type")?.includes("json") ? await response.json() : {};
  if (!response.ok) throw new Error(body.error || `요청 실패 (${response.status})`);
  return body;
}

function minutes(seconds) {
  if (!seconds) return "";
  return seconds < 90 ? `약 ${Math.max(1, Math.round(seconds / 60))}분 이하` : `약 ${Math.round(seconds / 60)}분`;
}

function setFile(next) {
  if (!next) return;
  file = next;
  const url = URL.createObjectURL(next);
  $("thumb").src = url; $("thumb").hidden = false; $("drop-hint").hidden = true;
  $("submit").disabled = false;
  if (!$("name").value) $("name").value = next.name.replace(/\.[^.]+$/, "").slice(0, 40);
}

function renderList() {
  const list = $("list");
  list.replaceChildren();
  $("empty").hidden = jobs.length > 0;
  for (const job of jobs) {
    const li = document.createElement("li");
    li.className = "item" + (job.id === selected ? " active" : "");
    li.tabIndex = 0;
    const img = document.createElement("img");
    img.alt = ""; img.loading = "lazy";
    if (job.files.includes("input.png")) img.src = `/api/jobs/${job.id}/files/input.png`;
    const text = document.createElement("div");
    const done = job.stages.filter((s) => s.status === "done").length;
    const extra = job.status === "queued" && job.queue_position ? ` · ${job.queue_position}번째` :
      job.status === "running" ? ` · ${done}/${job.stages.length} · ${minutes(job.remaining_seconds)} 남음` : "";
    const angles = job.views && job.views.length > 1 ? ` · 그림 ${job.views.length}장` : "";
    text.innerHTML = `<b></b><small><span class="badge ${job.status}">${STATUS[job.status]}</span>${angles}${extra}</small>`;
    text.querySelector("b").textContent = job.name;
    li.append(img, text);
    li.onclick = li.onkeydown = (event) => {
      if (event.type === "keydown" && event.key !== "Enter") return;
      selected = job.id; renderList(); loadDetail();
    };
    list.append(li);
  }
}

let shownModel = null;
function renderDetail(job) {
  $("detail").hidden = false;
  $("d-name").textContent = job.name;
  $("d-status").textContent = STATUS[job.status];
  $("d-status").className = "badge " + job.status;
  $("d-msg").textContent = job.message || (job.status === "running" ? `${minutes(job.remaining_seconds)} 남았습니다.` : "");
  const stages = $("d-stages");
  stages.replaceChildren(...job.stages.map((stage) => {
    const li = document.createElement("li");
    li.className = stage.status;
    const progress = stage.status === "running" && stage.progress != null ? ` ${stage.progress}%` : "";
    li.textContent = stage.label + (stage.sec ? ` · ${Math.round(stage.sec)}초` : "") + progress;
    return li;
  }));
  const model = $("d-model"), preview = $("d-preview");
  if (job.files.includes("model.glb")) {
    const src = `/api/jobs/${job.id}/files/model.glb?v=${job.finished_at || 0}`;
    if (shownModel !== src) { model.src = src; shownModel = src; }
    model.hidden = !customElements.get("model-viewer");
    preview.hidden = !model.hidden || !job.files.includes("preview.jpg");
    if (!preview.hidden) preview.src = `/api/jobs/${job.id}/files/preview.jpg`;
    $("d-wait").hidden = true;
  } else {
    model.hidden = true; shownModel = null;
    preview.hidden = !job.files.includes("input.png");
    if (!preview.hidden) preview.src = `/api/jobs/${job.id}/files/input.png`;
    $("d-wait").hidden = false;
  }
  $("d-files").replaceChildren(...FILES.filter(([name]) => job.files.includes(name)).map(([name, label]) => {
    const a = document.createElement("a");
    a.href = `/api/jobs/${job.id}/files/${name}?download=1`; a.textContent = label; a.className = "file";
    return a;
  }));
  const active = job.status === "queued" || job.status === "running";
  $("d-cancel").hidden = !active;
  $("d-resume").hidden = !["failed", "canceled", "interrupted"].includes(job.status);
  $("d-delete").hidden = active;
  $("d-log").textContent = job.log || "";
}

async function loadDetail() {
  if (!selected) return;
  try { renderDetail(await api(`/api/jobs/${selected}`)); }
  catch (error) { $("d-msg").textContent = error.message; }
}

async function refresh() {
  clearTimeout(timer);
  try {
    jobs = (await api("/api/jobs")).jobs;
    if (selected && !jobs.some((job) => job.id === selected)) { selected = null; $("detail").hidden = true; }
    if (!selected && jobs.length) selected = jobs[0].id;
    renderList();
    await loadDetail();
  } catch (error) {
    $("form-msg").textContent = error.message;
  }
  const busy = jobs.some((job) => job.status === "queued" || job.status === "running");
  timer = setTimeout(refresh, busy ? 3000 : 15000);
}

async function act(path, method = "POST") {
  try { await api(path, {method}); } catch (error) { alert(error.message); }
  refresh();
}

function setExtra(slot, next) {
  if (!next) return;
  extras[slot.dataset.view] = next;
  const img = slot.querySelector("img");
  img.src = URL.createObjectURL(next); img.hidden = false;
  slot.querySelector("span").hidden = true; slot.querySelector(".clear").hidden = false;
}

function clearExtra(slot) {
  delete extras[slot.dataset.view];
  const img = slot.querySelector("img");
  img.hidden = true; img.removeAttribute("src");
  slot.querySelector("span").hidden = false; slot.querySelector(".clear").hidden = true;
  slot.querySelector("input").value = "";
}

function clearExtras() { document.querySelectorAll(".angle").forEach(clearExtra); }

function init() {
  document.querySelectorAll(".angle").forEach((slot) => {
    const input = slot.querySelector("input");
    input.onchange = () => setExtra(slot, input.files[0]);
    slot.onkeydown = (event) => { if (event.key === "Enter" || event.key === " ") input.click(); };
    slot.ondragover = (event) => { event.preventDefault(); slot.classList.add("over"); };
    slot.ondragleave = () => slot.classList.remove("over");
    slot.ondrop = (event) => { event.preventDefault(); slot.classList.remove("over"); setExtra(slot, event.dataTransfer.files[0]); };
    slot.querySelector(".clear").onclick = (event) => { event.preventDefault(); event.stopPropagation(); clearExtra(slot); };
  });
  const drop = $("drop");
  drop.onkeydown = (event) => { if (event.key === "Enter" || event.key === " ") $("file").click(); };
  $("file").onchange = () => setFile($("file").files[0]);
  drop.ondragover = (event) => { event.preventDefault(); drop.classList.add("over"); };
  drop.ondragleave = () => drop.classList.remove("over");
  drop.ondrop = (event) => { event.preventDefault(); drop.classList.remove("over"); setFile(event.dataTransfer.files[0]); };
  $("form").onsubmit = async (event) => {
    event.preventDefault();
    if (!file) return;
    const data = new FormData();
    data.append("image", file);
    for (const [view, extra] of Object.entries(extras)) data.append(`image_${view}`, extra);
    data.append("name", $("name").value);
    data.append("quality", document.querySelector("input[name=quality]:checked").value);
    data.append("rig", $("rig").checked ? "true" : "false");
    data.append("skirt_fix", $("rig").checked && $("skirt").checked ? "true" : "false");
    $("submit").disabled = true; $("form-msg").textContent = "올리는 중…";
    try {
      const job = await api("/api/jobs", {method: "POST", body: data});
      selected = job.id; file = null; $("form").reset(); clearExtras();
      $("thumb").hidden = true; $("drop-hint").hidden = false;
      $("form-msg").textContent = "대기열에 올렸습니다.";
    } catch (error) {
      $("form-msg").textContent = error.message; $("submit").disabled = false;
    }
    refresh();
  };
  $("rig").onchange = () => { $("skirt").disabled = !$("rig").checked; };
  $("d-cancel").onclick = () => act(`/api/jobs/${selected}/cancel`);
  $("d-resume").onclick = () => act(`/api/jobs/${selected}/resume`);
  $("d-delete").onclick = () => { if (confirm("이 작업과 결과 파일을 모두 지울까요?")) act(`/api/jobs/${selected}`, "DELETE"); };
  api("/api/me").then((me) => {
    $("who").textContent = me.name + (me.accepting ? "" : " · 곧 종료");
  }).catch((error) => { $("form-msg").textContent = error.message; });
  refresh();
}
init();
