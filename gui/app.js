/* Form Submitter GUI front end */
const $ = (id) => document.getElementById(id);
const S = {
  mode: "dry",          // dry run is always the default when the app opens
  input: "",
  pitch: "auto",
  inspect: null,
  preview: null,
  run: null,
  lastState: "idle",
  browseDir: "",
  browseKind: "csv",     // csv | proxy
  proxyFileCount: null,
};

async function api(path, body) {
  const opt = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const r = await fetch(path, opt);
  return r.json();
}

let toastTimer;
function toast(msg, err) {
  const t = $("toast");
  t.textContent = msg;
  t.className = "toast" + (err ? " err" : "");
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), 3200);
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function formData() {
  const sender = {};
  document.querySelectorAll("[data-sender]").forEach((el) => (sender[el.dataset.sender] = el.value));
  return {
    input_csv: S.input,
    sender,
    subject: $("subject").value,
    message: $("message").value,
    pitch_column: S.pitch,
    captcha_mode: $("captchaMode").value,
    resume: $("resume").checked,
    proxies: proxyLines(),
    proxy_file: $("proxy_file").value.trim(),
    concurrency: $("concurrency").value,
    delay_min: $("delay_min").value,
    delay_max: $("delay_max").value,
    page_timeout: $("page_timeout").value,
    success_wait: $("success_wait").value,
    block_resources: $("block_resources").checked,
    limit: $("limit").value ? parseInt($("limit").value, 10) : 0,
    live: S.mode === "live",
  };
}

const STATUS_LABEL = {
  queued: "Queued", working: "Working…", dry_run: "Filled (dry run)", success_confirmed: "Sent · confirmed",
  submitted: "Sent · unconfirmed", captcha_skipped: "Captcha · skipped", captcha_waiting: "Captcha · waiting for you",
  no_form: "No form", error: "Error", not_run: "Not run",
};

// ---------------- init ----------------
async function init() {
  const st = await api("/api/state");
  const c = st.config;
  S.input = c.input_csv || "";
  S.pitch = c.pitch_column || "auto";
  for (const [k, v] of Object.entries(c.sender || {})) {
    const el = document.querySelector('[data-sender="' + k + '"]');
    if (el) el.value = v || "";
  }
  $("subject").value = c.subject || "";
  $("message").value = c.message || "";
  $("captchaMode").value = c.captcha_mode || "skip";
  $("resume").checked = c.resume !== false;
  $("proxies").value = (c.proxies || []).join("\n");
  $("proxy_file").value = c.proxy_file || "";
  S.proxyFileCount = c.proxy_file_count;
  for (const k of ["concurrency", "delay_min", "delay_max", "page_timeout", "success_wait"]) $(k).value = c[k] ?? "";
  $("block_resources").checked = !!c.block_resources;
  updateProxyBadge();
  updateSpeedHint();
  if ((c.proxies || []).length || c.proxy_file) $("proxyDetails").open = true;
  setMode("dry");
  await inspectCsv();
  renderRun(st.run);
  poll();
}


// ---------------- proxies & speed ----------------
function proxyLines() {
  return $("proxies").value.split(/\r?\n/).map((l) => l.trim()).filter((l) => l && !l.startsWith("#"));
}

function updateProxyBadge() {
  const n = proxyLines().length;
  let total = n;
  let txt = n + (n === 1 ? " proxy" : " proxies");
  const pf = $("proxy_file").value.trim();
  if (pf) {
    if (S.proxyFileCount === -1 || S.proxyFileCount == null) txt += " + file not found";
    else { total += S.proxyFileCount; txt = total + (total === 1 ? " proxy" : " proxies") + " (" + n + " in list + " + S.proxyFileCount + " in file)"; }
  }
  $("proxyBadge").textContent = txt;
}

async function refreshProxyFileCount() {
  const pf = $("proxy_file").value.trim();
  if (!pf) { S.proxyFileCount = null; updateProxyBadge(); return; }
  try {
    const r = await api("/api/proxy_file_count?path=" + encodeURIComponent(pf));
    S.proxyFileCount = r.count;
  } catch (e) { S.proxyFileCount = -1; }
  updateProxyBadge();
}

function updateSpeedHint() {
  const c = $("concurrency").value || 1;
  $("speedHint").textContent = c + " at a time · " + ($("delay_min").value || 0) + "–" + ($("delay_max").value || 0) + "s delay";
}

// ---------------- CSV ----------------
function showCsv() {
  const p = S.input || "";
  const name = p.split(/[\\/]/).pop();
  $("csvName").textContent = name || "No CSV chosen";
  $("csvPath").textContent = p;
  $("csvChip").title = p;
}

async function inspectCsv() {
  showCsv();
  if (!S.input) { $("pitchStatus").textContent = "Choose a CSV to see its columns."; return; }
  const r = await api("/api/inspect", { input_csv: S.input, pitch_column: S.pitch });
  S.inspect = r;
  const sel = $("pitchSelect");
  sel.innerHTML = "";
  if (r.error) {
    $("csvRows").textContent = "";
    $("pitchStatus").innerHTML = '<span style="color:#ffc9c5">' + esc(r.error) + "</span> <span class='hint'>(choose another CSV)</span>";
    S.preview = null;
    renderPreviewTable();
    return;
  }
  $("csvRows").textContent = r.rows + " rows";
  const add = (v, label) => { const o = document.createElement("option"); o.value = v; o.textContent = label; sel.appendChild(o); };
  add("auto", "Auto-detect");
  r.columns.forEach((c) => add(c, "Column: " + c));
  add("none", "Don't use the CSV (default message only)");
  const known = [...sel.options].some((o) => o.value === S.pitch);
  if (!known) add(S.pitch, "Column: " + S.pitch + " (not in this CSV)");
  sel.value = S.pitch;

  let html;
  if (S.pitch === "none") {
    html = "CSV pitches are turned off. Every site gets the <b>default message</b>.";
  } else if (r.pitch_column) {
    html = "Using column <b>" + esc(r.pitch_column) + "</b> as the pitch: <span class='ok'>" + r.pitch_filled + " of " + r.rows + " rows</span> have a pitch. Rows with an empty pitch get the default message.";
  } else if (S.pitch !== "auto") {
    html = "Column <b>" + esc(S.pitch) + "</b> isn't in this CSV, so every site gets the <b>default message</b>.";
  } else {
    html = "No pitch column found (looked for pitch, message, body…). Every site gets the <b>default message</b>. You can also pick a column above.";
  }
  if (!r.url_column) html += " <span style='color:#ffc9c5'>No website/url column found.</span>";
  if (r.subject_column) html += " Subject from column <b>" + esc(r.subject_column) + "</b> where filled.";
  $("pitchStatus").innerHTML = html;
  await refreshPreview(false);
}

async function refreshPreview(showModal) {
  if (!S.input) return;
  const r = await api("/api/preview", formData());
  if (r.error) { if (showModal) toast(r.error, true); return; }
  S.preview = r;
  if (!(S.run && S.run.running) && (!S.run || S.run.state === "idle")) renderPreviewTable();
  if (showModal) showPreviewModal(r);
}

function planSummary(p) {
  if (!p) return "";
  if (p.error) return p.error;
  const bits = [p.to_process + " site" + (p.to_process === 1 ? "" : "s") + " to process"];
  if (p.already_done) bits.push(p.already_done + " already done (resume)");
  if (p.duplicates) bits.push(p.duplicates + " duplicate domain" + (p.duplicates === 1 ? "" : "s"));
  if (p.no_url) bits.push(p.no_url + " without a website");
  if (p.pitch_column) bits.push(p.with_pitch + " with their own CSV pitch");
  return bits.join(" · ");
}

function renderPreviewTable() {
  const p = S.preview;
  const body = $("sitesBody");
  if (!p) { body.innerHTML = '<tr class="empty"><td colspan="6">Choose a CSV to see the sites.</td></tr>'; $("planText").textContent = ""; return; }
  $("planText").textContent = planSummary(p);
  $("progressText").textContent = "0 / " + (p.to_process || 0);
  $("barFill").style.width = "0%";
  $("chips").innerHTML = "";
  if (!p.sites || !p.sites.length) { body.innerHTML = '<tr class="empty"><td colspan="6">No sites to process' + (p.already_done ? " (all already done; turn off Resume to redo them)" : "") + ".</td></tr>"; return; }
  body.innerHTML = p.sites.map((s, i) => "<tr>" +
      '<td class="c-n">' + (i + 1) + "</td>" +
      '<td><div class="site-name">' + esc(s.name || s.domain) + '</div><div class="site-dom">' + esc(s.domain) + "</div></td>" +
      '<td><span class="st queued">Queued</span></td>' +
      '<td><span class="src ' + s.source + '">' + (s.source === "csv" ? "CSV pitch" : "Default") + "</span></td>" +
      '<td class="detail" title="' + esc(s.message) + '">' + esc((s.message || "").split("\n")[0]) + "</td><td></td></tr>").join("");
}

function showPreviewModal(p) {
  $("previewSummary").textContent = planSummary(p) + (p.pitch_column ? " · pitch column: " + p.pitch_column : " · no pitch column");
  $("previewList").innerHTML = (p.sites || []).map((s) => '<div class="pv">' +
      '<div class="pv-h"><span class="pv-name">' + esc(s.name || s.domain) + '</span><span class="pv-src ' + s.source + '">' + (s.source === "csv" ? "CSV pitch" : "Default message") + "</span></div>" +
      '<div class="pv-sub">Subject: ' + esc(s.subject) + "</div>" +
      '<pre class="pv-msg">' + esc(s.message) + "</pre></div>").join("") || '<div class="hint">Nothing to preview.</div>';
  $("previewModal").hidden = false;
}

// ---------------- file browser ----------------
async function openBrowser(dir, kind) {
  if (kind) S.browseKind = kind;
  const proxy = S.browseKind === "proxy";
  $("fileModalTitle").textContent = proxy ? "Choose a proxy file" : "Choose a CSV";
  $("uploadBtn").hidden = proxy;
  $("manualPath").placeholder = proxy ? "Or paste a full path, e.g. /Users/you/proxies.txt" : "Or paste a full path, e.g. /Users/you/Downloads/gmaps.csv";
  const r = await api("/api/list_csv?dir=" + encodeURIComponent(dir || "") + "&kind=" + (proxy ? "proxy" : "csv"));
  S.browseDir = r.dir;
  S.home = r.home;
  S.parent = r.parent;
  $("dirLabel").textContent = r.dir;
  $("fileList").innerHTML = r.items.length ? r.items.map((it) => '<div class="fileitem" data-path="' + esc(it.path) + '" data-dir="' + (it.dir ? 1 : 0) + '"><span class="k">' + (it.dir ? "▸" : "▤") + "</span>" + esc(it.name) + "</div>").join("") : '<div class="fileitem"><span class="hint">No folders or ' + (proxy ? "text" : "CSV") + ' files here.</span></div>';
  $("fileModal").hidden = false;
}

function useProxyFile(path) {
  const root = "";
  $("proxy_file").value = path;
  $("fileModal").hidden = true;
  $("proxyDetails").open = true;
  refreshProxyFileCount();
}

async function useCsv(path) {
  S.input = path;
  $("fileModal").hidden = true;
  S.run = null;
  $("stateBadge").textContent = "Idle";
  await inspectCsv();
}

async function uploadFile(file) {
  if (!file) return;
  const content = await file.text();
  const r = await api("/api/upload", { name: file.name, content });
  if (r.error) return toast(r.error, true);
  await useCsv(r.path);
  toast("Loaded " + file.name);
}

// ---------------- mode ----------------
function setMode(mode) {
  S.mode = mode;
  const live = mode === "live";
  $("segDry").classList.toggle("active", !live);
  $("segLive").classList.toggle("active", live);
  document.querySelector(".mode-switch").dataset.mode = mode;
  $("runCard").dataset.mode = mode;
  $("modePill").dataset.mode = mode;
  $("modePillText").textContent = live ? "LIVE · forms will be submitted" : "Dry run · fills forms, does not send";
  $("modeTitle").textContent = live ? "Live: forms will be filled AND submitted" : "Dry run: forms are filled, nothing is sent";
  $("modeSub").textContent = live
    ? "Messages will actually be sent to these websites. Check your dry-run screenshots first."
    : "Each contact form is filled with your details and message, and a screenshot is saved so you can check it.";
  $("startLabel").textContent = live ? "Start live run (sends)" : "Start dry run";
  $("startBtn").classList.toggle("live", live);
  $("barFill").classList.toggle("live", live);
  refreshPreview(false);
}

// ---------------- run ----------------
function renderRun(run) {
  if (!run) return;
  S.run = run;
  const running = run.running;
  $("startBtn").disabled = running;
  $("stopBtn").disabled = !running || run.state === "stopping";
  ["segDry", "segLive", "chooseBtn", "saveBtn"].forEach((id) => ($(id).disabled = running));
  const labels = { idle: "Idle", running: run.mode === "live" ? "Running · live" : "Running · dry run", stopping: "Stopping…", finished: "Finished", stopped: "Stopped", failed: "Failed" };
  $("stateBadge").textContent = labels[run.state] || run.state;
  $("stateBadge").dataset.s = run.state;

  if (run.state === "idle") return;
  const total = run.total || 0;
  const done = run.done || 0;
  $("progressText").textContent = done + " / " + total;
  $("barFill").style.width = total ? Math.round((done / total) * 100) + "%" : "0%";
  $("barFill").classList.toggle("live", run.mode === "live");
  const order = ["dry_run", "success_confirmed", "submitted", "captcha_skipped", "no_form", "error", "working", "queued", "not_run"];
  $("chips").innerHTML = order.filter((k) => run.counts[k]).map((k) => '<span class="chip">' + (STATUS_LABEL[k] || k) + "<b>" + run.counts[k] + "</b></span>").join("");
  const plan = run.plan || {};
  $("planText").textContent = [run.pitch_info, planSummary(plan)].filter(Boolean).join(" · ");
  const body = $("sitesBody");
  if (!run.sites.length) {
    body.innerHTML = '<tr class="empty"><td colspan="6">No sites to process.</td></tr>';
  } else {
    body.innerHTML = run.sites.map((s, i) => {
      const st = s.status || "queued";
      const detail = s.error || (s.fields_filled ? "filled: " + s.fields_filled : "") || s.detail || "";
      const shot = s.screenshot ? '<button class="shot-btn" data-shot="' + esc(s.screenshot) + '">Screenshot</button>' : "";
      const src = s.pitch_source ? '<span class="src ' + (s.pitch_source === "CSV pitch" ? "csv" : "") + '">' + esc(s.pitch_source) + "</span>" : "";
      return "<tr>" +
        '<td class="c-n">' + (i + 1) + "</td>" +
        '<td><div class="site-name">' + esc(s.name || s.domain) + '</div><div class="site-dom">' + esc(s.domain) + "</div></td>" +
        '<td><span class="st ' + esc(st) + '">' + esc(STATUS_LABEL[st] || st) + "</span></td>" +
        "<td>" + src + "</td>" +
        '<td class="detail" title="' + esc(detail) + '">' + esc(detail) + "</td>" +
        "<td>" + shot + "</td></tr>";
    }).join("");
  }
  const log = $("log");
  const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
  log.textContent = (run.log || []).join("\n");
  if (atBottom) log.scrollTop = log.scrollHeight;

  if (S.lastState !== run.state && ["finished", "stopped", "failed"].includes(run.state)) {
    toast(run.state === "finished" ? "Run finished. Open the results or screenshots to review." : run.state === "stopped" ? "Stopped. Results so far are saved." : "The run ended with an error. Check the activity log.", run.state === "failed");
  }
  S.lastState = run.state;
}

async function poll() {
  try {
    const run = await api("/api/status");
    renderRun(run);
  } catch (e) { /* server gone */ }
  setTimeout(poll, 900);
}

async function startRun() {
  if (!S.input) return toast("Choose a website CSV first.", true);
  const r = await api("/api/start", formData());
  if (r.error) return toast(r.error, true);
  S.lastState = "running";
  toast(S.mode === "live" ? "Live run started." : "Dry run started. Nothing will be sent.");
}

// ---------------- events ----------------
window.addEventListener("DOMContentLoaded", () => {
  init().catch((e) => toast("Could not load: " + e, true));

  $("segDry").onclick = () => setMode("dry");
  $("segLive").onclick = () => setMode("live");
  $("pitchSelect").onchange = (e) => { S.pitch = e.target.value; inspectCsv(); };
  $("chooseBtn").onclick = () => openBrowser("", "csv");
  $("pfChoose").onclick = () => openBrowser("", "proxy");
  $("proxies").oninput = updateProxyBadge;
  $("proxy_file").oninput = () => { clearTimeout(S.pfTimer); S.pfTimer = setTimeout(refreshProxyFileCount, 350); };
  ["concurrency", "delay_min", "delay_max"].forEach((k) => ($(k).oninput = updateSpeedHint));
  $("upBtn").onclick = () => openBrowser(S.parent);
  $("homeBtn").onclick = () => openBrowser(S.home);
  $("fileList").onclick = (e) => {
    const it = e.target.closest(".fileitem");
    if (!it || !it.dataset.path) return;
    if (it.dataset.dir === "1") openBrowser(it.dataset.path); else if (S.browseKind === "proxy") useProxyFile(it.dataset.path); else useCsv(it.dataset.path);
  };
  $("manualUse").onclick = () => { const v = $("manualPath").value.trim(); if (!v) return; if (S.browseKind === "proxy") useProxyFile(v); else useCsv(v); };
  $("uploadBtn").onclick = () => $("fileInput").click();
  $("fileInput").onchange = (e) => uploadFile(e.target.files[0]);
  const dz = $("dropZone");
  ["dragenter", "dragover"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add("over"); }));
  ["dragleave", "drop"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove("over"); }));
  dz.addEventListener("drop", (e) => uploadFile(e.dataTransfer.files[0]));

  $("saveBtn").onclick = async () => {
    const r = await api("/api/save", formData());
    if (r.error) return toast(r.error, true);
    $("savedNote").textContent = "Saved to config.yaml";
    setTimeout(() => ($("savedNote").textContent = ""), 2500);
  };
  $("previewBtn").onclick = () => refreshPreview(true);
  $("resume").onchange = () => refreshPreview(false);
  $("limit").onchange = () => refreshPreview(false);

  $("startBtn").onclick = () => {
    if (S.mode === "live") {
      const n = S.preview ? S.preview.to_process : "";
      $("liveText").textContent = "Live mode fills each contact form and presses submit. Messages will actually be sent to " + (n !== "" ? n + " website" + (n === 1 ? "" : "s") : "these websites") + ". Captcha sites are still skipped (or wait for you in manual mode).";
      $("liveModal").hidden = false;
    } else startRun();
  };
  $("liveConfirm").onclick = () => { $("liveModal").hidden = true; startRun(); };
  $("stopBtn").onclick = async () => {
    const r = await api("/api/stop", {});
    if (r.error) toast(r.error, true); else toast("Stopping… results so far are kept.");
  };

  document.querySelectorAll("[data-open]").forEach((b) => (b.onclick = async () => {
    const r = await api("/api/open", { what: b.dataset.open });
    if (r.error) toast(r.error, true);
  }));
  $("sitesBody").onclick = (e) => {
    const b = e.target.closest("[data-shot]");
    if (!b) return;
    $("shotImg").src = "/api/shot?p=" + encodeURIComponent(b.dataset.shot);
    $("shotTitle").textContent = b.dataset.shot.split(/[\\/]/).pop();
    $("shotOpen").onclick = () => api("/api/open", { what: "shot", path: b.dataset.shot });
    $("shotModal").hidden = false;
  };
  document.querySelectorAll("[data-close]").forEach((b) => (b.onclick = () => ($(b.dataset.close).hidden = true)));
  document.querySelectorAll(".modal-bg").forEach((m) => m.addEventListener("click", (e) => { if (e.target === m) m.hidden = true; }));
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") document.querySelectorAll(".modal-bg").forEach((m) => (m.hidden = true)); });
});
