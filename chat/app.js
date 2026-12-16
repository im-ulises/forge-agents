import { renderMarkdown, splitJobHeader, escapeHtml } from "/markdown.js";

const $ = (id) => document.getElementById(id);
const ICON = {
  owner: '<svg viewBox="0 0 24 24"><circle cx="12" cy="9" r="3.4" fill="none" stroke="currentColor" stroke-width="1.7"/><path d="M5.5 19c.8-3.2 3.3-4.8 6.5-4.8s5.7 1.6 6.5 4.8" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>',
  claude: '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M4.709 15.955l4.72-2.647.08-.23-.08-.128H9.2l-.79-.048-2.698-.073-2.339-.097-2.266-.122-.571-.121L0 11.784l.055-.352.48-.321.686.06 1.52.103 2.278.158 1.652.097 2.449.255h.389l.055-.157-.134-.098-.103-.097-2.358-1.596-2.552-1.688-1.336-.972-.724-.491-.364-.462-.158-1.008.656-.722.881.06.225.061.893.686 1.908 1.476 2.491 1.833.365.304.145-.103.019-.073-.164-.274-1.355-2.446-1.446-2.49-.644-1.032-.17-.619a2.97 2.97 0 01-.104-.729L6.283.134 6.696 0l.996.134.42.364.62 1.414 1.002 2.229 1.555 3.03.456.898.243.832.091.255h.158V9.01l.128-1.706.237-2.095.23-2.695.08-.76.376-.91.747-.492.584.28.48.685-.067.444-.286 1.851-.559 2.903-.364 1.942h.212l.243-.242.985-1.306 1.652-2.064.73-.82.85-.904.547-.431h1.033l.76 1.129-.34 1.166-1.064 1.347-.881 1.142-1.264 1.7-.79 1.36.073.11.188-.02 2.856-.606 1.543-.28 1.841-.315.833.388.091.395-.328.807-1.969.486-2.309.462-3.439.813-.042.03.049.061 1.549.146.662.036h1.622l3.02.225.79.522.474.638-.079.485-1.215.62-1.64-.389-3.829-.91-1.312-.329h-.182v.11l1.093 1.068 2.006 1.81 2.509 2.33.127.578-.322.455-.34-.049-2.205-1.657-.851-.747-1.926-1.62h-.128v.17l.444.649 2.345 3.521.122 1.08-.17.353-.608.213-.668-.122-1.374-1.925-1.415-2.167-1.143-1.943-.14.08-.674 7.254-.316.37-.729.28-.607-.461-.322-.747.322-1.476.389-1.924.315-1.53.286-1.9.17-.632-.012-.042-.14.018-1.434 1.967-2.18 2.945-1.726 1.845-.414.164-.717-.37.067-.662.401-.589 2.388-3.036 1.44-1.882.93-1.086-.006-.158h-.055L4.132 18.56l-1.13.146-.487-.456.061-.746.231-.243 1.908-1.312-.006.006z" fill="#D97757" fill-rule="nonzero"></path></svg>',
  codex: '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M9.205 8.658v-2.26c0-.19.072-.333.238-.428l4.543-2.616c.619-.357 1.356-.523 2.117-.523 2.854 0 4.662 2.212 4.662 4.566 0 .167 0 .357-.024.547l-4.71-2.759a.797.797 0 00-.856 0l-5.97 3.473zm10.609 8.8V12.06c0-.333-.143-.57-.429-.737l-5.97-3.473 1.95-1.118a.433.433 0 01.476 0l4.543 2.617c1.309.76 2.189 2.378 2.189 3.948 0 1.808-1.07 3.473-2.76 4.163zM7.802 12.703l-1.95-1.142c-.167-.095-.239-.238-.239-.428V5.899c0-2.545 1.95-4.472 4.591-4.472 1 0 1.927.333 2.712.928L8.23 5.067c-.285.166-.428.404-.428.737v6.898zM12 15.128l-2.795-1.57v-3.33L12 8.658l2.795 1.57v3.33L12 15.128zm1.796 7.23c-1 0-1.927-.332-2.712-.927l4.686-2.712c.285-.166.428-.404.428-.737v-6.898l1.974 1.142c.167.095.238.238.238.428v5.233c0 2.545-1.974 4.472-4.614 4.472zm-5.637-5.303l-4.544-2.617c-1.308-.761-2.188-2.378-2.188-3.948A4.482 4.482 0 014.21 6.327v5.423c0 .333.143.571.428.738l5.947 3.449-1.95 1.118a.432.432 0 01-.476 0zm-.262 3.9c-2.688 0-4.662-2.021-4.662-4.519 0-.19.024-.38.047-.57l4.686 2.71c.286.167.571.167.856 0l5.97-3.448v2.26c0 .19-.07.333-.237.428l-4.543 2.616c-.619.357-1.356.523-2.117.523zm5.899 2.83a5.947 5.947 0 005.827-4.756C22.287 18.339 24 15.84 24 13.296c0-1.665-.713-3.282-1.998-4.448.119-.5.19-.999.19-1.498 0-3.401-2.759-5.947-5.946-5.947-.642 0-1.26.095-1.88.31A5.962 5.962 0 0010.205 0a5.947 5.947 0 00-5.827 4.757C1.713 5.447 0 7.945 0 10.49c0 1.666.713 3.283 1.998 4.448-.119.5-.19 1-.19 1.499 0 3.401 2.759 5.946 5.946 5.946.642 0 1.26-.095 1.88-.309a5.96 5.96 0 004.162 1.713z"></path></svg>',
  grok: '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M9.27 15.29l7.978-5.897c.391-.29.95-.177 1.137.272.98 2.369.542 5.215-1.41 7.169-1.951 1.954-4.667 2.382-7.149 1.406l-2.711 1.257c3.889 2.661 8.611 2.003 11.562-.953 2.341-2.344 3.066-5.539 2.388-8.42l.006.007c-.983-4.232.242-5.924 2.75-9.383.06-.082.12-.164.179-.248l-3.301 3.305v-.01L9.267 15.292M7.623 16.723c-2.792-2.67-2.31-6.801.071-9.184 1.761-1.763 4.647-2.483 7.166-1.425l2.705-1.25a7.808 7.808 0 00-1.829-1A8.975 8.975 0 005.984 5.83c-2.533 2.536-3.33 6.436-1.962 9.764 1.022 2.487-.653 4.246-2.34 6.022-.599.63-1.199 1.259-1.682 1.925l7.62-6.815"></path></svg>',
  glm: '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M11.991 23.503a.24.24 0 00-.244.248.24.24 0 00.244.249.24.24 0 00.245-.249.24.24 0 00-.22-.247l-.025-.001zM9.671 5.365a1.697 1.697 0 011.099 2.132l-.071.172-.016.04-.018.054c-.07.16-.104.32-.104.498-.035.71.47 1.279 1.186 1.314h.366c1.309.053 2.338 1.173 2.286 2.523-.052 1.332-1.152 2.38-2.478 2.327h-.174c-.715.018-1.274.64-1.239 1.368 0 .124.018.23.053.337.209.373.54.658.96.8.75.23 1.517-.125 1.9-.782l.018-.035c.402-.64 1.17-.96 1.92-.711.854.284 1.378 1.226 1.099 2.167a1.661 1.661 0 01-2.077 1.102 1.711 1.711 0 01-.907-.711l-.017-.035c-.2-.323-.463-.58-.851-.711l-.056-.018a1.646 1.646 0 00-1.954.746 1.66 1.66 0 01-1.065.764 1.677 1.677 0 01-1.989-1.279c-.209-.906.332-1.83 1.257-2.043a1.51 1.51 0 01.296-.035h.018c.68-.071 1.151-.622 1.116-1.333a1.307 1.307 0 00-.227-.693 2.515 2.515 0 01-.366-1.403 2.39 2.39 0 01.366-1.208c.14-.195.21-.444.227-.693.018-.71-.506-1.261-1.186-1.332l-.07-.018a1.43 1.43 0 01-.299-.07l-.05-.019a1.7 1.7 0 01-1.047-2.114 1.68 1.68 0 012.094-1.101zm-5.575 10.11c.26-.264.639-.367.994-.27.355.096.633.379.728.74.095.362-.007.748-.267 1.013-.402.41-1.053.41-1.455 0a1.062 1.062 0 010-1.482zm14.845-.294c.359-.09.738.024.992.297.254.274.344.665.237 1.025-.107.36-.396.634-.756.718-.551.128-1.1-.22-1.23-.781a1.05 1.05 0 01.757-1.26zm-.064-4.39c.314.32.49.753.49 1.206 0 .452-.176.886-.49 1.206-.315.32-.74.5-1.185.5-.444 0-.87-.18-1.184-.5a1.727 1.727 0 010-2.412 1.654 1.654 0 012.369 0zm-11.243.163c.364.484.447 1.128.218 1.691a1.665 1.665 0 01-2.188.923c-.855-.36-1.26-1.358-.907-2.228a1.68 1.68 0 011.33-1.038c.593-.08 1.183.169 1.547.652zm11.545-4.221c.368 0 .708.2.892.524.184.324.184.724 0 1.048a1.026 1.026 0 01-.892.524c-.568 0-1.03-.47-1.03-1.048 0-.579.462-1.048 1.03-1.048zm-14.358 0c.368 0 .707.2.891.524.184.324.184.724 0 1.048a1.026 1.026 0 01-.891.524c-.569 0-1.03-.47-1.03-1.048 0-.579.461-1.048 1.03-1.048zm10.031-1.475c.925 0 1.675.764 1.675 1.706s-.75 1.705-1.675 1.705-1.674-.763-1.674-1.705c0-.942.75-1.706 1.674-1.706zm-2.626-.684c.362-.082.653-.356.761-.718a1.062 1.062 0 00-.238-1.028 1.017 1.017 0 00-.996-.294c-.547.14-.881.7-.752 1.257.13.558.675.907 1.225.783zm0 16.876c.359-.087.644-.36.75-.72a1.062 1.062 0 00-.237-1.019 1.018 1.018 0 00-.985-.301 1.037 1.037 0 00-.762.717c-.108.361-.017.754.239 1.028.245.263.606.377.953.305l.043-.01zM17.19 3.5a.631.631 0 00.628-.64c0-.355-.279-.64-.628-.64a.631.631 0 00-.628.64c0 .355.28.64.628.64zm-10.38 0a.631.631 0 00.628-.64c0-.355-.28-.64-.628-.64a.631.631 0 00-.628.64c0 .355.279.64.628.64zm-5.182 7.852a.631.631 0 00-.628.64c0 .354.28.639.628.639a.63.63 0 00.627-.606l.001-.034a.62.62 0 00-.628-.64zm5.182 9.13a.631.631 0 00-.628.64c0 .355.279.64.628.64a.631.631 0 00.628-.64c0-.355-.28-.64-.628-.64zm10.38.018a.631.631 0 00-.628.64c0 .355.28.64.628.64a.631.631 0 00.628-.64c0-.355-.279-.64-.628-.64zm5.182-9.148a.631.631 0 00-.628.64c0 .354.279.639.628.639a.631.631 0 00.628-.64c0-.355-.28-.64-.628-.64zm-.384-4.992a.24.24 0 00.244-.249.24.24 0 00-.244-.249.24.24 0 00-.244.249c0 .142.122.249.244.249zM11.991.497a.24.24 0 00.245-.248A.24.24 0 0011.99 0a.24.24 0 00-.244.249c0 .133.108.236.223.247l.021.001zM2.011 6.36a.24.24 0 00.245-.249.24.24 0 00-.244-.249.24.24 0 00-.244.249.24.24 0 00.244.249zm0 11.263a.24.24 0 00-.243.248.24.24 0 00.244.249.24.24 0 00.244-.249.252.252 0 00-.244-.248zm19.995-.018a.24.24 0 00-.245.248.24.24 0 00.245.25.24.24 0 00.244-.25.252.252 0 00-.244-.248z" fill="#3859FF" fill-rule="nonzero"></path></svg>',
  system: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="2.2" fill="currentColor"/></svg>',
};
const NAMES = { owner: "Tú", claude: "Claude", "claude-worker": "Claude Sonnet", codex: "Codex", grok: "Grok", glm: "GLM", system: "Sistema" };
// Logical agents that run on another agent's CLI share its look; they stay distinct identities everywhere else.
const LOOKS_LIKE = { "claude-worker": "claude" };
const look = (a) => LOOKS_LIKE[a] || a;
const AGENT_STATE = { available: "Disponible", busy: "Ocupado", offline: "Sin conexión", not_configured: "Sin configurar", quota_paused: "Cuota agotada" };

// What the owner needs to see when sessions queue: real workers, jobs in use, jobs waiting.
function capacityText(a) {
  const c = a.capacity;
  if (!c || !(c.workers || c.running || c.queued)) return "";
  const slots = c.limit ? Math.min(c.limit, c.workers) : c.workers;
  const parts = [`${c.running}/${slots} en uso`];
  if (c.queued) parts.push(`${c.queued} en cola`);
  if (c.paused_until) parts.push(`pausado hasta ${clock(c.paused_until * 1000)}`);
  return " · " + parts.join(" · ");
}
const JOB_STATUS = { queued: "En cola", running: "En curso", succeeded: "Completado", failed: "Fallido", interrupted: "Interrumpido", cancelled: "Cancelado" };
const JOB_WAIT = {
  capacity: "sin cupos disponibles", quota: "proveedor en pausa por cuota",
  mission_lock: "otra tarea de la misión sigue ejecutándose",
  reconciliation: "requiere revisión del propietario", offline: "sin worker disponible",
};
const ACTIVE = new Set(["queued", "thinking", "delegating", "working"]);
const MAX_MESSAGE_CHARS = 100_000;
const MAX_MESSAGE_BYTES = 250_000;  // mirrors the gateway; emoji-heavy text hits this before the character limit
const utf8Size = (text) => new TextEncoder().encode(text).length;
const name = (a) => NAMES[a] || a;
const agentClass = (a) => "a-" + (NAMES[a] ? look(a) : "system");

const S = {
  overview: null, missions: [], search: "", id: null, detail: null, pending: [], drafts: {}, selectedRepo: null,
  seen: new Set(), sending: false, panelOpen: window.matchMedia("(min-width: 1181px)").matches, missingId: null,
};
let loopCount = 0;
let seq = 0;

// ---------- api ----------
async function api(method, path, body, { auth = true } = {}) {
  const response = await fetch(path, {
    method, credentials: "same-origin", cache: "no-store",
    headers: body === undefined ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data = null;
  try { data = await response.json(); } catch { /* empty body */ }
  if (response.status === 401 && auth) { showLogin(); throw Object.assign(new Error("Sesión expirada"), { status: 401 }); }
  if (!response.ok) throw Object.assign(new Error((data && data.error) || "No se pudo completar la solicitud"), { status: response.status });
  return data;
}

// ---------- helpers ----------
function ago(iso) {
  const t = typeof iso === "number" ? iso * 1000 : Date.parse(iso);
  if (!t) return "";
  const s = Math.max(0, (Date.now() - t) / 1000);
  if (s < 45) return "ahora";
  if (s < 3600) return `hace ${Math.round(s / 60)} min`;
  if (s < 86400) return `hace ${Math.round(s / 3600)} h`;
  return new Date(t).toLocaleDateString("es", { day: "numeric", month: "short" });
}
const clock = (iso) => new Date(iso).toLocaleTimeString("es", { hour: "2-digit", minute: "2-digit" });
const full = (iso) => new Date(iso).toLocaleString("es");
const duration = (a, b) => { const s = Math.round((b - a)); return s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${s % 60} s`; };
const uuid = () => (crypto.randomUUID ? crypto.randomUUID() : `${Date.now().toString(16)}-${Math.random().toString(16).slice(2)}-${Math.random().toString(16).slice(2)}`);

async function ownerMessageId(clientId) {
  if (!(crypto.subtle && crypto.subtle.digest)) return null;
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(clientId));
  return "owner-" + [...new Uint8Array(bytes)].map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, 24);
}
function linksFor(detail) {
  const map = {};
  if (!detail) return map;
  for (const c of detail.artifacts.commits) if (c.url) { map[c.sha] = c.url; map[c.sha.slice(0, 7)] = c.url; }
  for (const b of detail.artifacts.branches) if (b.url) map[b.name] = b.url;
  return map;
}
const stateDot = (state) => `<span class="dot ${escapeHtml(state)}"></span>`;

// ---------- login ----------
function showLogin() {
  $("app").hidden = true;
  $("login").hidden = false;
  $("password").focus();
}
$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const error = $("login-error");
  error.hidden = true;
  try {
    await api("POST", "/api/chat/login", { password: $("password").value }, { auth: false });
    $("password").value = "";
    await start();
  } catch (e) {
    error.textContent = e.message;
    error.hidden = false;
  }
});
$("logout").addEventListener("click", async () => {
  try { await api("POST", "/api/chat/logout", {}); } catch { /* already signed out */ }
  S.detail = null; S.missions = []; S.pending = [];
  S.agentConfig = null;
  $("agent-config").hidden = true;
  $("agent-config-details").open = false;
  showLogin();
});

// ---------- sidebar ----------
function renderMissions() {
  const list = $("mission-list");
  if (!S.missions.length) {
    list.innerHTML = `<p class="empty-list">${S.search ? "Ninguna misión coincide." : "Tus misiones aparecerán aquí."}</p>`;
    return;
  }
  const today = new Date().toDateString();
  const yesterday = new Date(Date.now() - 864e5).toDateString();
  let group = "";
  const html = [];
  for (const m of S.missions) {
    const day = new Date(m.updated).toDateString();
    const label = day === today ? "Hoy" : day === yesterday ? "Ayer" : "Anteriores";
    if (label !== group) { group = label; html.push(`<div class="group">${label}</div>`); }
    const agent = m.agent ? ` · ${escapeHtml(name(m.agent))}` : "";
    const project = m.repository ? ` · ${escapeHtml(m.repository.split("/").pop())}` : "";
    html.push(`<a class="mission" href="#/m/${encodeURIComponent(m.id)}" ${m.id === S.id ? 'aria-current="page"' : ""}>${stateDot(m.state)}<span><div class="name">${escapeHtml(m.title)}</div><div class="meta">${escapeHtml(m.label)}${project}${agent} · ${ago(m.updated)}</div></span></a>`);
  }
  list.innerHTML = html.join("");
}

// ---------- thread ----------
// Accessible icon-only copy controls; the checkmark appears only after a successful copy.
const COPY_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/></svg>';
const CHECK_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 12 4 4L19 6"/></svg>';
const COPY_ERROR_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg>';
const copyMessageButton = `<button class="copy-message" type="button" aria-label="Copiar mensaje" title="Copiar mensaje" data-copy-state="idle">${COPY_ICON}</button>`;
const copyFeedback = new WeakMap();

function showCopyFeedback(button, copied, idleLabel) {
  clearTimeout(copyFeedback.get(button));
  const label = copied ? "Copiado" : "No se pudo copiar";
  button.innerHTML = copied ? CHECK_ICON : COPY_ERROR_ICON;
  button.dataset.copyState = copied ? "copied" : "error";
  button.setAttribute("aria-label", label);
  button.title = label;
  copyFeedback.set(button, setTimeout(() => {
    if (!button.isConnected) return;
    button.innerHTML = COPY_ICON;
    button.dataset.copyState = "idle";
    button.setAttribute("aria-label", idleLabel);
    button.title = idleLabel;
  }, 1500));
}

function relay(author, to) {
  return `<span class="route"><span class="to">→</span>${to.map((t) => `<span class="chip ${agentClass(t)}">${escapeHtml(name(t))}</span>`).join(" ")}</span>`;
}

function delegationHtml(report, canRetry) {
  if (!report) return "";
  const accepted = report.accepted.map((item) => {
    const failed = ["failed", "cancelled", "interrupted"].includes(item.status);
    const status = item.received ? "Recibió la tarea"
      : failed ? "La tarea no llegó al ejecutor" : "Delegación aceptada · pendiente de recepción";
    return `<p><b>${escapeHtml(name(item.agent))}</b> · ${status}${failed ? ` · ${escapeHtml(JOB_STATUS[item.status])}` : ""}</p>`;
  }).join("");
  const rejected = report.rejected.map((item) => {
    const action = canRetry && item.retryable
      ? `<button class="ghost" type="button" data-repair-job="${escapeHtml(report.job_id)}" data-repair-slot="${item.slot}">Reintentar delegación</button>` : "";
    return `<div class="delegation-report alert"><b>Delegación fallida</b><p>${escapeHtml(item.reason)}</p>${action}</div>`;
  }).join("");
  return accepted ? `<div class="delegation-report">${accepted}</div>${rejected}` : rejected;
}

function messageHtml(m, links, report, canRetry) {
  const md = (t) => `<div class="md">${renderMarkdown(t, { links })}</div>`;
  const settled = S.seen.has(m.id) ? " settled" : "";
  if (m.author === "system") {
    return `<div class="msg system${settled}" data-id="${escapeHtml(m.id)}"><div class="system-note">${escapeHtml(m.text.replace(/\s+/g, " ").slice(0, 280))}</div>${copyMessageButton}</div>`;
  }
  if (m.author === "owner") {
    return `<div class="msg owner${settled}" data-id="${escapeHtml(m.id)}"><div class="bubble">${md(m.text)}</div>${copyMessageButton}</div>`;
  }
  const head = `<div class="who"><b>${escapeHtml(name(m.author))}</b>${relay(m.author, m.to)}<time title="${escapeHtml(full(m.at))}" data-t="${escapeHtml(m.at)}">${clock(m.at)}</time></div>`;
  let body;
  if (m.kind === "command" || m.kind === "handoff") {
    const open = m.text.length < 420 ? " open" : "";
    body = `<details class="delegation"${open}><summary>Tarea delegada a ${m.to.map((t) => escapeHtml(name(t))).join(", ")}</summary><div class="task">${md(m.text)}</div></details>`;
  } else if (m.kind === "quota") {
    body = `<div class="alert"><b>Cuota agotada.</b> ${md(splitJobHeader(m.text).body)}</div>`;
  } else {
    const { status, body: text } = splitJobHeader(m.text);
    const label = report && status === "succeeded" ? "Trabajo del director completado" : JOB_STATUS[status] || status;
    const badge = status ? `<p><span class="status ${status}">${escapeHtml(label)}</span></p>` : "";
    const bad = status === "failed" || status === "interrupted" || status === "cancelled";
    const delegation = delegationHtml(report, canRetry);
    body = badge + (delegation || (bad && text.trim() ? `<div class="alert">${md(text)}</div>` : md(text)));
  }
  return `<div class="msg ${agentClass(m.author)}${settled}" data-id="${escapeHtml(m.id)}"><div class="avatar">${ICON[look(m.author)] || ICON.system}</div><div class="body">${head}${body}${copyMessageButton}</div></div>`;
}

function pendingHtml(p) {
  const text = `<div class="bubble"><div class="md">${renderMarkdown(p.text)}</div></div>`;
  const note = p.status === "failed"
    ? `<div class="failed-send">No se envió: ${escapeHtml(p.error)}<button class="ghost" data-retry="${escapeHtml(p.clientId)}" type="button">Reintentar</button></div>`
    : '<div class="pending">Enviando…</div>';
  return `<div class="msg owner settled" data-pending="${escapeHtml(p.clientId)}">${text}${note}${copyMessageButton}</div>`;
}

function typingHtml(d) {
  if (!d || !ACTIVE.has(d.state)) return "";
  const who = d.agent || (S.overview && S.overview.director) || "system";
  const text = d.state === "thinking" ? `${name(who)} está pensando…`
    : d.state === "working" ? `${name(who)} está trabajando…`
    : d.state === "delegating" ? "Delegando la tarea…" : "En cola, esperando al agente…";
  return `<div class="typing ${agentClass(who)}"><div class="avatar">${ICON[look(who)] || ICON.system}</div><span class="shimmer">${escapeHtml(text)}</span></div>`;
}

function welcomeHtml() {
  const director = S.overview ? name(S.overview.director) : "El director";
  const starters = [
    "Construye una landing page, delega la programación a Codex, pide a Grok que revise y entrégame el resultado.",
    "Revisa el último commit del repositorio con Grok y resume los riesgos que encuentre.",
    "Pide a Codex que añada pruebas a un módulo sin cobertura y que Claude verifique el resultado.",
  ];
  return `<div class="welcome"><h1>¿Qué trabajo quieres coordinar?</h1>
    <p>${escapeHtml(director)} dirige, reparte el trabajo entre los agentes y te devuelve el resultado. Todo queda registrado en GitHub.</p>
    <div class="relay"><span class="chip a-owner">Tú</span><span class="arrow">→</span><span class="chip a-claude">${escapeHtml(director)}</span><span class="arrow">→</span><span class="chip a-codex">Codex</span><span class="chip a-grok">Grok</span></div>
    <div class="starters">${starters.map((s) => `<button class="starter" type="button" data-starter="${escapeHtml(s)}">${escapeHtml(s)}</button>`).join("")}</div></div>`;
}

function renderThread({ force = false } = {}) {
  const inner = $("thread-inner");
  const scroller = $("thread");
  const nearBottom = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 90;
  const d = S.detail && S.detail.id === S.id ? S.detail : null;
  const links = linksFor(d);
  const mine = S.pending.filter((p) => (p.mission || null) === (S.id || null));
  let html;
  if (!S.id && !mine.length) html = welcomeHtml();
  else {
    const reports = new Map((d?.delegation_reports || []).map((report) => [report.result_id, report]));
    const canRetry = d?.state === "delegation_failed" && !d.reconciliation_job && !d.halted;
    const messages = d ? d.messages.map((m) => messageHtml(m, links, reports.get(m.id), canRetry)).join("") : "";
    const orphanReports = (d?.delegation_reports || []).filter((r) => !d.messages.some((m) => m.id === r.result_id));
    html = messages + orphanReports.map((r) => delegationHtml(r, canRetry)).join("") + mine.map(pendingHtml).join("") + typingHtml(d);
    if (S.id && !d && !mine.length) html = S.missingId === S.id ? '<div class="alert">Esta misión no existe.</div>' : "";
  }
  if (inner.dataset.html !== html || force) {
    inner.innerHTML = html;
    inner.dataset.html = html;
    decorateCode(inner);
    if (d) d.messages.forEach((m) => S.seen.add(m.id));
    if (nearBottom || force) scrollToBottom();
    $("jump").hidden = nearBottom || force;
  }
}
function decorateCode(root) {
  root.querySelectorAll(".code").forEach((box) => {
    if (box.querySelector(".copy")) return;
    const button = document.createElement("button");
    button.type = "button"; button.className = "copy"; button.innerHTML = COPY_ICON;
    button.dataset.copyState = "idle"; button.setAttribute("aria-label", "Copiar código"); button.title = "Copiar código";
    box.appendChild(button);
  });
}
function scrollToBottom() { const t = $("thread"); t.scrollTop = t.scrollHeight; }
$("thread").addEventListener("scroll", () => {
  const t = $("thread");
  $("jump").hidden = t.scrollHeight - t.scrollTop - t.clientHeight < 90 ? true : false;
}, { passive: true });
$("jump").addEventListener("click", scrollToBottom);

async function copyText(text) {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch { /* Fall back if the browser denies clipboard access. */ }
  }

  const focused = document.activeElement;
  const field = document.createElement("textarea");
  field.value = text;
  field.readOnly = true;
  field.style.cssText = "position:fixed;top:0;left:0;opacity:0;font-size:16px";
  document.body.appendChild(field);
  try {
    field.focus({ preventScroll: true });
    field.select();
    field.setSelectionRange(0, field.value.length);
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    field.remove();
    focused?.focus({ preventScroll: true });
  }
}

$("thread-inner").addEventListener("click", async (event) => {
  const copyMessage = event.target.closest(".copy-message");
  if (copyMessage) {
    const { id, pending } = copyMessage.closest(".msg").dataset;
    const message = pending
      ? S.pending.find((p) => p.clientId === pending)
      : S.detail?.messages.find((m) => m.id === id);
    if (!message) return;
    const copied = await copyText(message.text);
    showCopyFeedback(copyMessage, copied, "Copiar mensaje");
    return;
  }
  const copy = event.target.closest(".copy");
  if (copy) {
    const copied = await copyText(copy.parentElement.querySelector("code").textContent);
    showCopyFeedback(copy, copied, "Copiar código");
    return;
  }
  const starter = event.target.closest("[data-starter]");
  if (starter) { $("input").value = starter.dataset.starter; autosize(); $("input").focus(); updateSend(); return; }
  const repair = event.target.closest("[data-repair-job]");
  if (repair) openDelegationRetry(repair.dataset.repairJob, Number(repair.dataset.repairSlot));
  const retry = event.target.closest("[data-retry]");
  if (retry) resend(retry.dataset.retry);
});

// ---------- header / panel ----------
function renderHeader() {
  const d = S.detail && S.detail.id === S.id ? S.detail : null;
  const active = d && ACTIVE.has(d.state);
  $("title").textContent = d ? d.title : S.id ? "Cargando…" : "Nueva conversación";
  $("subtitle").textContent = d ? `${d.repository || "Proyecto anterior"} · ${d.messages.length} mensajes · ${ago(d.messages[0].at)}` : S.overview ? `Director: ${name(S.overview.director)}` : "";
  const chip = $("state-chip");
  if (d) {
    chip.hidden = false;
    const label = d.label + (d.agent ? " · " + name(d.agent) : "");
    chip.setAttribute("aria-label", label);
    chip.innerHTML = `${stateDot(d.state)}<span class="txt">${escapeHtml(label)}</span>`;
  } else chip.hidden = true;
  $("halt").hidden = !active;
  const recovery = d?.reconciliation_job || (d?.state === "interrupted" && d?.jobs?.some((job) => job.reconciled_at));
  $("retry").hidden = !(d && !recovery && ["failed", "interrupted", "halted"].includes(d.state));
  document.title = d && active ? `${d.label} · Forge Chat` : "Forge Chat";
}

function renderRoute() {
  const o = S.overview;
  if (!o) { $("route").textContent = ""; return; }
  const director = o.agents.find((a) => a.name === o.director);
  $("route").innerHTML = `Se envía a <b>${escapeHtml(name(o.director))}</b> (director)`;
  const notice = $("notice");
  if (director && (director.state === "offline" || director.state === "not_configured")) {
    notice.textContent = `${name(o.director)} está ${director.state === "offline" ? "sin conexión" : "sin configurar"}: tu mensaje quedará en cola.`;
    notice.className = "notice bad"; notice.hidden = false;
  } else if (!S.noticeSticky) notice.hidden = true;
}

function renderPanel() {
  const o = S.overview;
  const d = S.detail && S.detail.id === S.id ? S.detail : null;
  $("panel").hidden = !S.panelOpen;
  $("app").classList.toggle("with-panel", S.panelOpen);
  $("info").setAttribute("aria-expanded", String(S.panelOpen));
  if (!S.panelOpen) return;
  if (o) {
    const rows = o.agents.map((a) => `<div class="agent-row ${agentClass(a.name)}"><div class="avatar">${ICON[look(a.name)]}</div><div><div class="name">${escapeHtml(name(a.name))}</div><small>${a.name === o.director ? "Coordina las misiones" : "Ejecuta tareas"}${escapeHtml(capacityText(a))}</small></div><div>${a.name === o.director ? '<span class="badge director">Director</span> ' : ""}<span class="badge ${a.state}">${AGENT_STATE[a.state] || a.state}</span></div></div>`).join("");
    const options = o.agents.filter((a) => a.state !== "not_configured" && a.name !== o.director && a.roles.includes("director"))
      .map((a) => `<option value="${a.name}">${escapeHtml(name(a.name))}</option>`).join("");
    $("team").innerHTML = `<h4>Agentes</h4>${rows}
      <form id="director-form" class="director-form"><label class="sr-only" for="director-select">Nuevo director</label><select id="director-select">${options}</select><button class="ghost" type="submit" ${options ? "" : "disabled"}>Cambiar</button></form>
      <p class="hint">Solo tú puedes cambiar el director; los agentes no pueden hacerlo.${o.autonomous ? "" : " La ejecución autónoma está desactivada."}${o.problem ? " " + escapeHtml(o.problem) : ""}</p>`;
  }
  const jobs = d ? d.jobs : [];
  $("reconcile").hidden = !d?.reconciliation_job;
  $("activity").innerHTML = jobs.length ? jobs.map((j) => {
    const live = j.status === "running";
    const dotClass = live ? (j.role === "director" ? "thinking" : "working") : j.status === "succeeded" ? "completed" : j.status === "failed" ? "failed" : j.status === "queued" ? "queued" : "interrupted";
    const when = j.finished && j.started ? duration(j.started, j.finished)
      : live ? "en curso" : j.status === "queued" ? JOB_WAIT[j.wait_reason] || "esperando asignación" : "";
    const model = jobModelText(j.model, j.requested);
    const invoked = j.skills?.invoked?.map((skill) => skill.name) || [];
    const status = j.role === "director" && j.status === "succeeded" ? "Trabajo del director completado" : JOB_STATUS[j.status] || j.status;
    return `<li>${stateDot(dotClass)}<span>${escapeHtml(name(j.agent))} · ${j.role === "director" ? "coordina" : "ejecuta"}<small>${escapeHtml(status)}${when ? " · " + when : ""}</small>${model ? `<small>${escapeHtml(model)}</small>` : ""}${invoked.length ? `<small>${escapeHtml("Skills invocadas: " + invoked.join(", "))}</small>` : ""}</span></li>`;
  }).join("") : '<li><span class="dot"></span><span class="muted">Sin actividad todavía.</span></li>';
  $("results").innerHTML = d ? resultsHtml(d) : '<p class="hint">Aquí aparecerán commits, ramas y el registro en GitHub.</p>';
}

function jobModelText(model, requested) {
  if (!model && !requested) return "";
  const selection = model?.requested || requested?.model || "Predeterminado";
  const effort = model?.effort || requested?.effort;
  const observed = model?.observed?.join(", ");
  let evidence = "Modelo efectivo sin verificar";
  if (observed && model.status === "mismatch") evidence = "Modelo distinto al solicitado: " + observed;
  else if (observed && model.status?.endsWith("client_reported")) evidence = "Registro de la CLI (sin verificación del servidor): " + observed;
  else if (observed) evidence = "Modelo confirmado: " + observed;
  return `Solicitado: ${selection}${effort ? " · " + effort : ""} · ${evidence}${model?.cli_version ? " · " + model.cli_version : ""}`;
}

function setOptions(select, options, current) {
  select.replaceChildren(...options.map(({ value, label, disabled }) => {
    const option = new Option(label, value);
    option.disabled = Boolean(disabled);
    return option;
  }));
  if (options.some((option) => option.value === current)) select.value = current;
}

function renderEffort(preferred) {
  const provider = S.agentConfig.providers[$("agent-provider").value];
  const model = provider.models.find((item) => item.id === $("agent-model").value);
  const efforts = model?.efforts || provider.efforts;
  $("agent-effort-field").hidden = !efforts.length;
  setOptions($("agent-effort"), [{ value: "", label: "Predeterminado" }, ...efforts.map((value) => ({ value, label: value }))], preferred);
}

// Evidence belongs to the selected logical agent, not to its provider: a Sonnet worker's job is not the Opus director's.
function selectedIdentity() {
  const provider = $("agent-provider").value;
  const known = S.agentConfig?.providers[provider]?.identities || [];
  const chosen = $("agent-identity").value;
  return known.some((item) => item.id === chosen) ? chosen : provider;
}

function renderSkills() {
  const provider = $("agent-provider").value;
  const repo = $("skill-repository").value;
  const evidence = S.agentConfig.repositories[selectedIdentity()]?.[repo];
  $("skills-form").hidden = !repo || !S.agentConfig.providers[provider].supports_skills;
  $("skill-grants").value = (S.agentConfig.grants[provider]?.[repo] || []).join(", ");
  const lines = evidence
    ? [
      ["Disponibles en el repositorio", evidence.available?.project],
      ["Disponibles en la cuenta", evidence.available?.global],
      ["Habilitadas en el trabajo", evidence.enabled],
      ["Invocadas", evidence.invoked?.map((skill) => skill.name)],
      ["Bloqueadas", evidence.denied],
      ["Leídas fuera del perfil", evidence.outside_profile],
    ].map(([label, values]) => `${label}: ${values?.length ? values.join(", ") : "ninguna"}`)
    : ["La lista de skills se registra cuando termina un trabajo de este proveedor en el repositorio."];
  $("skill-evidence").replaceChildren(...lines.map((line) => {
    const row = document.createElement("p");
    row.textContent = line;
    return row;
  }));
}

function renderIdentity(provider) {
  const identities = provider.identities || [];
  $("agent-identity-field").hidden = identities.length < 2;
  setOptions($("agent-identity"), identities.map((item) => ({
    value: item.id,
    label: name(item.id) + (item.roles.length === 1 ? " · ejecutor" : " · director o ejecutor"),
  })), $("agent-identity").value);
  const pinned = identities.find((item) => item.id === selectedIdentity())?.pinned_model;
  if (pinned) setOptions($("agent-model"), [{ value: "", label: `${pinned} (fijo)` }], "");
  $("agent-model").disabled = Boolean(pinned);
  $("agent-effort").disabled = Boolean(pinned);
  $("model-submit").disabled = Boolean(pinned);
  $("agent-model-note").hidden = !pinned;
  $("agent-model-note").textContent = pinned ? `${name(selectedIdentity())} usa siempre ${pinned}; el modelo del director se cambia con el agente base.` : "";
}

function renderAgentProvider() {
  const key = $("agent-provider").value;
  const provider = S.agentConfig.providers[key];
  if (!provider) return;
  const saved = S.agentConfig.settings[key] || {};
  const choices = provider.models.map((model) => ({
    value: model.id,
    label: model.label + (model.unavailable ? " (no disponible)" : model.verified ? "" : " (sin verificar)"),
    disabled: model.unavailable,
  }));
  if (saved.model && !choices.some(({ value }) => value === saved.model)) {
    choices.unshift({ value: saved.model, label: saved.model + " (fuera del catálogo)", disabled: true });
  }
  setOptions($("agent-model"), [{ value: "", label: "Predeterminado" }, ...choices], saved.model);
  renderEffort(saved.effort);
  renderIdentity(provider);
  const identity = selectedIdentity();
  const last = S.agentConfig.latest[identity]?.model;
  $("agent-cli").textContent = [S.agentConfig.cli_versions[key], last && jobModelText(last)].filter(Boolean).join(" · ");
  renderSkills();
}

function renderAgentConfig() {
  const data = S.agentConfig;
  setOptions($("agent-provider"), Object.keys(data.providers).map((value) => ({ value, label: name(value) })), $("agent-provider").value);
  const repos = S.overview?.repositories || [];
  const selectedRepo = $("skill-repository").value || $("repository").value;
  setOptions($("skill-repository"), repos.map((value) => ({ value, label: value })), selectedRepo);
  $("model-form").hidden = !$("agent-provider").value;
  renderAgentProvider();
}

async function loadAgentConfig() {
  const status = $("agent-config-status");
  status.textContent = "Cargando configuración…";
  try {
    S.agentConfig = await api("GET", "/api/chat/agent-config");
    renderAgentConfig();
    status.textContent = "";
  } catch (e) { status.textContent = e.message; }
}

async function saveAgentConfig(event, fields) {
  event.preventDefault();
  const status = $("agent-config-status");
  const button = event.submitter || event.currentTarget.querySelector("button");
  button.disabled = true;
  status.textContent = "";
  try {
    S.agentConfig = await api("POST", "/api/chat/agent-config", { provider: $("agent-provider").value, ...fields });
    renderAgentConfig();
    status.textContent = "Guardado para los próximos trabajos.";
  } catch (e) { status.textContent = e.message; }
  finally { button.disabled = false; }
}

$("agent-config-details").addEventListener("toggle", () => {
  if ($("agent-config-details").open) loadAgentConfig();
});
$("agent-provider").addEventListener("change", () => { $("agent-identity").replaceChildren(); renderAgentProvider(); });
$("agent-identity").addEventListener("change", renderAgentProvider);
$("agent-model").addEventListener("change", () => renderEffort($("agent-effort").value));
$("skill-repository").addEventListener("change", renderSkills);
$("model-form").addEventListener("submit", (event) => saveAgentConfig(event, {
  action: "model", model: $("agent-model").value || null, effort: $("agent-effort").value || null,
}));
$("skills-form").addEventListener("submit", (event) => saveAgentConfig(event, {
  action: "skills", repository: $("skill-repository").value,
  skills: $("skill-grants").value.split(",").map((value) => value.trim()).filter(Boolean),
}));

function resultsHtml(d) {
  const parts = [];
  if (d.state === "completed") {
    const final = [...d.messages].reverse().find((m) => m.author !== "owner" && m.author !== "system" && m.to.includes("owner"));
    if (final) parts.push(`<div class="final"><h5>Resumen final</h5><div class="md">${renderMarkdown(splitJobHeader(final.text).body, { links: linksFor(d) })}</div></div>`);
  }
  const a = d.artifacts;
  const row = (label, url, ok) => `<div class="link-row">${url ? `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(label)}</a>` : `<span class="plain">${escapeHtml(label)}</span>`}<span class="${ok ? "verified" : "unverified"}">${ok ? "verificado" : ok === false ? "aún no existe en GitHub" : "sin verificar"}</span></div>`;
  if (a.commits.length) parts.push(`<div class="results-group"><h5>Commits</h5>${a.commits.map((c) => row(c.sha.slice(0, 10), c.url, c.verified)).join("")}</div>`);
  if (a.branches.length) parts.push(`<div class="results-group"><h5>Ramas</h5>${a.branches.map((b) => row(b.name, b.url, b.verified)).join("")}</div>`);
  if (a.urls.length) parts.push(`<div class="results-group"><h5>Enlaces mencionados</h5>${a.urls.map((u) => `<div class="link-row"><a href="${escapeHtml(u)}" target="_blank" rel="noopener noreferrer">${escapeHtml(u.replace("https://github.com/", ""))}</a></div>`).join("")}</div>`);
  if (d.record.length) parts.push(`<div class="results-group"><h5>Registro en GitHub</h5>${d.record.map((r) => `<div class="link-row"><a href="${escapeHtml(r.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(r.path.replace("conversations/", ""))}</a></div>`).join("")}</div>`);
  return parts.join("") || '<p class="hint">Todavía no hay commits ni ramas en esta misión.</p>';
}

// ---------- director change ----------
function confirmDialog(title, text, ok) {
  return new Promise((resolve) => {
    const dialog = $("confirm");
    $("confirm-title").textContent = title; $("confirm-text").textContent = text; $("confirm-ok").textContent = ok;
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true });
    dialog.showModal();
  });
}
document.addEventListener("submit", async (event) => {
  if (event.target.id !== "director-form") return;
  event.preventDefault();
  const to = $("director-select").value;
  if (!to || !(await confirmDialog(`Cambiar el director a ${name(to)}`, `${name(to)} coordinará las próximas misiones. Las que están en curso siguen con su director actual.`, "Cambiar director"))) return;
  try {
    await api("POST", "/api/chat/director", { director: to, expected_revision: S.overview.revision });
    notify(`Director: ${name(to)}`);
  } catch (e) { notify(e.status === 409 ? "El director cambió desde otra sesión. Se actualizó la lista." : e.message, true); }
  await refreshOverview();
});
function notify(text, bad = false) {
  const n = $("notice");
  n.textContent = text; n.className = "notice" + (bad ? " bad" : ""); n.hidden = false; S.noticeSticky = true;
  clearTimeout(notify.t);
  notify.t = setTimeout(() => { S.noticeSticky = false; renderRoute(); if (!$("notice").textContent.includes("sin ")) $("notice").hidden = true; }, 5000);
}

// ---------- roadmap ----------
// GitHub issue text is untrusted: everything below is built with textContent, never innerHTML.
const RM = { data: null, busy: false, result: null, error: "", token: 0, visit: 0 };
const RM_STATE = {
  no_binding: ["Sin repositorio", "", "Esta conversación es anterior a los proyectos: no tiene repositorio vinculado, así que no hay roadmap que leer."],
  unlinked: ["Sin vincular", "", "Forge lee los issues, pero esta conversación todavía no está ligada a una misión de autoridad."],
  in_sync: ["Al día", "ok", "Los requisitos coinciden con lo que revisaste."],
  stale: ["Lectura desactualizada", "warn", "La última lectura no pudo completarse; se muestran los últimos datos conocidos."],
  source_changed: ["Requisitos cambiaron", "bad", ""], plan_changed: ["El plan cambió", "bad", ""],
  sync_unverifiable: ["Lectura no verificable", "bad", ""], evidence_missing: ["Falta evidencia", "bad", ""],
  evidence_corrupt: ["Evidencia ilegible", "bad", ""], binding_mismatch: ["Repositorio distinto", "bad", ""],
  authority_missing: ["Misión de autoridad ausente", "bad", ""],
};
const RM_ERRORS = {
  not_configured: "GitHub no está configurado en el controlador: no se leyó nada. Falta la GitHub App de solo lectura (FORGE_GITHUB_READ_CONFIG). Hasta entonces solo verás la última evidencia guardada, si existe.",
  config_error: "La configuración de la GitHub App falló o es insegura. No se leyó nada.",
  rate_limited: "GitHub limitó las lecturas.", denied: "GitHub rechazó el acceso de lectura a este repositorio.",
  not_found: "GitHub no encontró el repositorio o el issue con este acceso.", redirected: "GitHub redirigió la petición (¿repositorio renombrado?). No se siguió.",
  unavailable: "No se pudo contactar a GitHub.", invalid: "GitHub devolvió datos no válidos.", too_large: "El backlog es demasiado grande para leerlo completo.",
  rejected: "Los datos leídos no coinciden con el repositorio o alcance revisado.", in_progress: "Ya hay una actualización en curso.", error: "La sincronización falló.",
};
const rmEl = (tag, className, text) => { const node = document.createElement(tag); if (className) node.className = className; if (text !== undefined) node.textContent = text; return node; };
const ISSUE_URL = /^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/issues\/\d+$/;
const shortHash = (value) => (typeof value === "string" ? value.slice(0, 12) : "—");
function ageText(seconds) {
  if (seconds == null) return "sin lectura";
  if (seconds < 60) return "hace unos segundos";
  if (seconds < 3600) return `hace ${Math.floor(seconds / 60)} min`;
  if (seconds < 86400) return `hace ${Math.floor(seconds / 3600)} h`;
  return `hace ${Math.floor(seconds / 86400)} d`;
}
function metaRow(dl, label, value, mono = false) {
  dl.append(rmEl("dt", "", label), rmEl("dd", mono ? "mono" : "", value));
}
function renderRoadmap() {
  const block = $("roadmap-block"), root = $("roadmap"), open = $("roadmap-open"), alert = $("roadmap-alert");
  const d = RM.data;
  const visible = Boolean(S.id && S.detail && S.detail.id === S.id);
  open.hidden = !visible; block.hidden = !visible;
  alert.hidden = !(d && d.hold);
  open.setAttribute("aria-label", d && d.hold ? "Roadmap de GitHub: trabajo nuevo detenido" : "Roadmap de GitHub");
  if (!visible) return;
  const focused = ["roadmap-sync", "roadmap-link-open", "roadmap-revalidate"].find((id) => document.activeElement && document.activeElement.id === id);
  root.replaceChildren();
  const card = rmEl("div", "rm-card");
  root.append(card);
  if (!d) { card.append(rmEl("p", "rm-note", RM.error || "Cargando el roadmap…")); return; }
  let [label, tone, explain] = RM_STATE[d.state] || [d.state, "", ""];
  const fresh = d.freshness || {};
  if (d.state === "in_sync" && d.checkout_pending) {
    label = "Checkout pendiente"; tone = "warn"; explain = "";
  } else if (d.state === "in_sync" && (fresh.stale || !d.configured)) {
    // Never headline "up to date" while the evidence is old or cannot be refreshed.
    label = fresh.stale ? "Al día, con evidencia antigua" : "Al día, sin lectura posible"; tone = "warn";
    explain = "Coincide con lo que revisaste, pero no se puede confirmar que GitHub siga igual.";
  } else if (d.state === "unlinked" && !d.configured) explain = "GitHub no está configurado: Forge no puede leer los issues todavía.";
  const status = rmEl("div", "rm-status");
  status.append(rmEl("span", "rm-chip " + tone, label));
  if (d.hold) status.append(rmEl("span", "rm-chip bad", "Trabajo nuevo detenido"));
  card.append(status);
  if (explain) card.append(rmEl("p", "rm-note", explain));
  if (d.hold) {
    const hold = rmEl("div", "rm-hold");
    hold.append(rmEl("b", "", "Por qué se detuvo"));
    const list = rmEl("ul");
    d.reasons.forEach((reason) => list.append(rmEl("li", "", reason)));
    hold.append(list, rmEl("p", "rm-note", "Esto solo impide empezar trabajo nuevo. Revisa los cambios y decide en la misión de autoridad; este panel no aprueba requisitos."));
    card.append(hold);
  }
  if (!d.bound) return;
  const meta = rmEl("dl", "rm-meta");
  metaRow(meta, "Repositorio", d.repository);
  metaRow(meta, "Evidencia", d.evidence ? `${ageText(fresh.age_seconds)} · ${d.evidence.issue_count} issues` : "ninguna todavía");
  metaRow(meta, "Última lectura OK", fresh.last_success_at ? `${ageText(Math.max(0, Date.now() / 1000 - fresh.last_success_at))}` : "nunca");
  if (d.scope && (d.scope.numbers || d.scope.milestone)) metaRow(meta, "Alcance", d.scope.numbers ? "issues " + d.scope.numbers.map((n) => "#" + n).join(", ") : "hito " + d.scope.milestone);
  metaRow(meta, "Umbral de antigüedad", fresh.max_age_config_invalid ? "valor inválido (apagado)" : fresh.max_age_seconds ? `${Math.round(fresh.max_age_seconds / 60)} min` : "apagado");
  card.append(meta);
  if (fresh.stale) card.append(rmEl("p", "rm-note warn", "La evidencia es más antigua que el umbral configurado. Actualiza antes de fiarte de ella."));
  if (!d.configured && !(d.sync && d.sync.status === "not_configured")) card.append(rmEl("p", "rm-note warn", RM_ERRORS.not_configured));
  if (d.evidence_unreadable) card.append(rmEl("p", "rm-note bad", "La evidencia guardada es ilegible."));
  if (d.sync && d.sync.status !== "ok") {
    const when = ageText(Math.max(0, Date.now() / 1000 - d.sync.attempted_at));
    card.append(rmEl("p", "rm-note " + (["rate_limited", "unavailable", "in_progress"].includes(d.sync.status) ? "warn" : "bad"),
      `Último intento (${when}): ${RM_ERRORS[d.sync.status] || "La lectura falló."}`));
  }
  if (d.sync && d.sync.status === "rate_limited" && d.sync.retry_at) card.append(rmEl("p", "rm-note warn", `Cuota de GitHub agotada; no se reintenta hasta ${clock(d.sync.retry_at * 1000)}.`));

  const issues = rmEl("ul", "rm-issues");
  issues.setAttribute("aria-label", "Issues leídos de GitHub");
  d.issues.forEach((issue) => {
    const row = rmEl("li", "rm-issue");
    if (ISSUE_URL.test(issue.url)) {
      const link = rmEl("a", "", "#" + issue.number);
      link.href = issue.url; link.target = "_blank"; link.rel = "noopener noreferrer";
      row.append(link);
    } else row.append(rmEl("span", "", "#" + issue.number));
    row.append(rmEl("span", "rm-tag" + (issue.state === "closed" ? " closed" : ""), issue.state === "closed" ? "cerrado" : "abierto"));
    row.append(rmEl("span", "title", issue.title));
    const tags = rmEl("div", "rm-tags");
    if (issue.new) tags.append(rmEl("span", "rm-tag new", "nuevo desde tu revisión"));
    if (issue.changed_fields.length) tags.append(rmEl("span", "rm-tag changed", "cambió: " + issue.changed_fields.map((f) => ({ title: "título", body: "texto", state: "estado" }[f] || f)).join(", ")));
    if (tags.children.length) row.append(tags);
    issues.append(row);
  });
  if (d.removed.length) {
    const row = rmEl("li", "rm-issue");
    row.append(rmEl("span", "title", "Quitados desde tu revisión: " + d.removed.map((n) => "#" + n).join(", ")));
    issues.append(row);
  }
  if (!issues.children.length) issues.append(rmEl("li", "rm-note", "Todavía no se ha leído ningún issue."));
  card.append(issues);

  if (d.link) {
    const link = rmEl("dl", "rm-meta");
    metaRow(link, "Vinculada a", d.link.authority_mission_id, true);
    metaRow(link, "Versión del plan", String(d.link.plan_version));
    metaRow(link, "Plan", shortHash(d.link.plan_hash), true);
    metaRow(link, "Requisitos revisados", shortHash(d.link.approved_hash), true);
    metaRow(link, "Repositorio del plan", d.link.plan_repository || "no declarado (vínculo anterior)");
    if (d.link.repository_verification === "verified" && d.link.checkout_observation) {
      metaRow(link, "Checkout observado", shortHash(d.link.checkout_observation.head), true);
      metaRow(link, "Observado por el supervisor", full(d.link.checkout_observation.observed_at * 1000));
    } else {
      metaRow(link, "Verificación", d.link.repository_verification === "declared"
        ? "Declarado en el plan. No verificado con Git."
        : "Sin prueba: el propietario lo reconoció (vínculo anterior).");
    }
    card.append(link, rmEl("p", "rm-note", "El vínculo es inmutable. Vinculada no significa autorizada: la autorización y la ejecución siguen en la misión de autoridad."));
  }
  if (RM.result) { card.append(rmEl("p", "rm-result " + RM.result.tone, RM.result.text)); announce(RM.result.text); }
  const actions = rmEl("div", "rm-actions");
  const sync = rmEl("button", "primary", RM.busy ? "Actualizando…" : "Actualizar desde GitHub");
  sync.type = "button"; sync.id = "roadmap-sync"; sync.disabled = RM.busy; sync.setAttribute("aria-busy", String(RM.busy));
  sync.addEventListener("click", syncRoadmap);
  actions.append(sync);
  if (!d.link) {
    const link = rmEl("button", "ghost", "Vincular con una misión…");
    link.type = "button"; link.id = "roadmap-link-open";
    link.disabled = RM.busy || RL.opening || !d.evidence || !(d.sync && d.sync.status === "ok");
    link.addEventListener("click", openRoadmapLink);
    actions.append(link);
  }
  if (d.revalidation) {
    const candidate = d.revalidation;
    const facts = rmEl("dl", "rm-meta");
    metaRow(facts, "Plan vigente", `v${candidate.version} · ${shortHash(candidate.plan_hash)}`, true);
    metaRow(facts, "Repositorio vigente", candidate.repository || "sin declarar");
    if (d.evidence) metaRow(facts, "Snapshot por revisar", shortHash(d.evidence.snapshot_hash), true);
    const blocker = candidate.blocker || (d.freshness?.stale || d.sync?.status !== "ok"
      ? "Actualiza desde GitHub antes de revalidar." : "");
    card.append(facts, rmEl("p", "rm-note", blocker || "Revisa los cambios en los issues antes de confirmar el vínculo. Autorizar la ejecución es un paso aparte."));
    const validate = rmEl("button", "ghost", `Confirmar revalidación del plan v${candidate.version}`);
    validate.type = "button"; validate.id = "roadmap-revalidate";
    validate.disabled = RM.busy || Boolean(blocker) || !d.evidence;
    validate.addEventListener("click", () => revalidateRoadmap(d));
    actions.append(validate);
  }
  card.append(actions, rmEl("p", "hint", "Leer o vincular nunca autoriza ni inicia trabajo."));
  if (focused && $(focused)) $(focused).focus({ preventScroll: true });
}
function announce(text) { $("roadmap-live").textContent = text; }
async function loadRoadmap() {
  const id = S.id, ticket = ++RM.token;
  if (!id) { RM.data = null; renderRoadmap(); return; }
  try {
    const data = await api("GET", `/api/chat/missions/${encodeURIComponent(id)}/roadmap`);
    if (S.id !== id || ticket !== RM.token) return;
    RM.data = data; RM.error = "";
  } catch (e) {
    if (S.id !== id || ticket !== RM.token) return;
    RM.data = null; RM.error = e.status === 401 ? "Sesión expirada." : "No se pudo cargar el roadmap: " + e.message;
  }
  renderRoadmap();
}
async function syncRoadmap() {
  if (RM.busy || !S.id) return;
  const id = S.id;
  RM.busy = true; RM.result = null; RM.token += 1; renderRoadmap();
  try {
    const out = await api("POST", `/api/chat/missions/${encodeURIComponent(id)}/roadmap/sync`, {});
    if (S.id !== id) return;
    RM.token += 1; RM.data = out.preview || RM.data;
    if (out.synced) RM.result = { tone: "ok", text: `Leído de GitHub: ${RM.data.evidence ? RM.data.evidence.issue_count : 0} issues.` };
    else {
      let text = RM_ERRORS[out.error] || "No se pudo actualizar.";
      if (out.error === "rate_limited" && out.retry_after) text += ` Reintenta en ${Math.ceil(out.retry_after / 60)} min.`;
      RM.result = { tone: "bad", text: text + (out.error === "not_configured" ? "" : " No se perdió ninguna evidencia previa.") };
    }
  } catch (e) {
    if (S.id === id && e.status !== 401) RM.result = { tone: "bad", text: e.status === 409 ? e.message : "No se pudo contactar al controlador: " + e.message };
  } finally {
    if (S.id === id) { RM.busy = false; renderRoadmap(); }
  }
}

async function revalidateRoadmap(view) {
  if (RM.busy || RM.data !== view || view.mission_id !== S.id) return;
  const id = S.id, visit = RM.visit, candidate = view.revalidation;
  RM.busy = true; RM.result = null; RM.token += 1; renderRoadmap();
  try {
    const out = await api("POST", `/api/chat/missions/${encodeURIComponent(id)}/roadmap/revalidate`, {
      chat_mission_id: id, authority_mission_id: view.link.authority_mission_id,
      snapshot_hash: view.evidence.snapshot_hash, version: candidate.version,
      plan_hash: candidate.plan_hash, scope_key: candidate.scope_key, confirm_revalidation: true,
    });
    if (RM.visit !== visit) return;
    RM.token += 1; RM.data = out.preview;
    RM.result = { tone: "ok", text: "Vínculo revalidado. La autorización de ejecución sigue pendiente." };
  } catch (e) {
    if (RM.visit === visit && e.status !== 401) {
      RM.result = { tone: "bad", text: e.status === 409 ? e.message : "No se pudo revalidar el vínculo." };
      await loadRoadmap();
    }
  } finally {
    if (RM.visit === visit) { RM.busy = false; renderRoadmap(); }
  }
}


// The link dialog belongs to ONE conversation: RL.id is fixed when it opens and every later step checks it.
const RL = { options: null, id: null, busy: false, opening: false, ticket: 0 };
function linkPicked() {
  const o = RL.options;
  return o && o.can_link ? o.candidates.find((c) => c.id === $("roadmap-authority").value && !c.link_blocker) : null;
}
function linkFacts() {
  const dl = $("roadmap-link-facts"), o = RL.options, picked = linkPicked();
  dl.replaceChildren();
  const locked = RL.busy || !(o && o.can_link);
  $("roadmap-ack").disabled = locked; $("roadmap-authority").disabled = locked || !(o && o.candidates.some((c) => !c.link_blocker));
  $("roadmap-link-submit").disabled = !(picked && $("roadmap-ack").checked) || RL.busy;
  if (!picked) return;
  metaRow(dl, "Misión", picked.id, true); metaRow(dl, "Título", picked.title); metaRow(dl, "Proyecto", picked.project);
  metaRow(dl, "Repositorio de esta conversación", o.repository);
  metaRow(dl, "Repositorio declarado en el plan", picked.repository || "—");
  metaRow(dl, "Verificación", "Declarado en el plan. No verificado con Git.");
  metaRow(dl, "Versión del plan", String(picked.version)); metaRow(dl, "Plan", picked.plan_hash, true);
  metaRow(dl, "Requisitos (snapshot)", o.evidence.snapshot_hash, true);
  metaRow(dl, "Alcance", o.scope && o.scope.numbers ? "issues " + o.scope.numbers.map((n) => "#" + n).join(", ") : o.scope && o.scope.milestone ? "hito " + o.scope.milestone : "todos los issues");
  metaRow(dl, "Autorizada ahora", picked.authorized ? "sí (no cambia)" : "no (no cambia)");
}
async function loadLinkOptions(id) {
  const ticket = ++RL.ticket;
  const options = await api("GET", `/api/chat/missions/${encodeURIComponent(id)}/roadmap/link-options`);
  if (RL.id !== id || S.id !== id || ticket !== RL.ticket) return false;
  RL.options = options;
  const select = $("roadmap-authority");
  select.replaceChildren(...options.candidates.map((c) => {
    const option = rmEl("option", "", `${c.id} · ${c.title}${c.link_blocker ? " — no vinculable" : ""}`);
    option.value = c.id; option.disabled = Boolean(c.link_blocker); return option;
  }));
  const eligible = options.candidates.find((c) => !c.link_blocker);
  if (eligible) select.value = eligible.id;
  $("roadmap-ack").checked = false;
  const empty = $("roadmap-link-empty");
  empty.hidden = options.can_link && Boolean(eligible) && !options.candidates_truncated;
  empty.textContent = options.blockers.length ? options.blockers[0]
    : !options.candidates.length ? "No hay misiones de autoridad abiertas y sin vincular. Créalas primero en Equipo/autonomía."
    : !eligible ? "Ninguna misión declara el repositorio de esta conversación (" + options.repository + "). Versiona el plan con «repository» y vuelve a abrir esta ventana."
    : options.candidates_truncated ? "Hay más misiones abiertas de las que caben en la lista; solo se muestran las más recientes." : "";
  $("roadmap-ack-text").textContent = `Entiendo que ${options.repository} está declarado en el plan, no verificado con Git.`;
  linkFacts();
  return true;
}
function closeRoadmapLink() {
  RL.id = null; RL.options = null; RL.busy = false; RL.opening = false; RL.ticket += 1;
  $("roadmap-link-submit").textContent = "Vincular";
  const dialog = $("roadmap-link");
  if (dialog.open) dialog.close();
}
async function openRoadmapLink() {
  if (RL.opening || RL.busy || !S.id) return;
  const id = S.id;
  RL.id = id; RL.opening = true; renderRoadmap();
  $("roadmap-link-error").hidden = true;
  const request = loadLinkOptions(id), ticket = RL.ticket;
  try {
    if (!(await request)) return;
    $("roadmap-link-warnings").replaceChildren(...[
      "Vincular no autoriza, no crea ni cambia el plan, no inicia agentes y no levanta bloqueos.",
      "El vínculo es permanente: esta conversación no podrá ligarse a otra misión. Si te equivocas, cancela la misión de autoridad y empieza una conversación nueva.",
      "Después, cualquier cambio en los requisitos de GitHub o en el plan detendrá el trabajo nuevo hasta que lo revises.",
      "El plan declara el mismo repositorio, pero Forge no ha comprobado el checkout ni su remoto Git.",
    ].map((text) => rmEl("li", "", text)));
    if (RL.id === id && S.id === id) { RL.opening = false; $("roadmap-link").showModal(); }
  } catch (e) {
    if (ticket !== RL.ticket) return;
    if (S.id === id) { RM.result = { tone: "bad", text: "No se pudo preparar el vínculo: " + e.message }; }
    RL.id = null;
  } finally { if (ticket === RL.ticket) { RL.opening = false; renderRoadmap(); } }
}
$("roadmap-authority").addEventListener("change", linkFacts);
$("roadmap-ack").addEventListener("change", linkFacts);
$("roadmap-link-cancel").addEventListener("click", closeRoadmapLink);
$("roadmap-link").addEventListener("cancel", (event) => { event.preventDefault(); closeRoadmapLink(); });
$("roadmap-link-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const o = RL.options, picked = linkPicked(), id = RL.id, ticket = RL.ticket;
  if (RL.busy || !picked || !id || id !== S.id || !$("roadmap-ack").checked) return;
  RL.busy = true; linkFacts();
  const submit = $("roadmap-link-submit"); submit.textContent = "Vinculando…";
  try {
    const out = await api("POST", `/api/chat/missions/${encodeURIComponent(id)}/roadmap/link`, {
      chat_mission_id: id, authority_mission_id: picked.id, snapshot_hash: o.evidence.snapshot_hash,
      version: picked.version, plan_hash: picked.plan_hash, scope_key: o.scope_key,
      acknowledge_declared_only: true });
    if (ticket !== RL.ticket) return;
    RM.token += 1; RM.data = out.preview; RM.result = { tone: "ok", text: `Vinculada a ${picked.id}. No se autorizó ni se inició nada.` };
    closeRoadmapLink();
    renderRoadmap();
  } catch (e) {
    if (ticket !== RL.ticket) return;
    if (e.status === 401) { closeRoadmapLink(); return; }
    const error = $("roadmap-link-error");
    error.textContent = e.message; error.hidden = false;
    RL.busy = false; submit.textContent = "Vincular";
    if (e.status === 409) {
      const refresh = loadLinkOptions(id), refreshTicket = RL.ticket;
      try { if (await refresh) loadRoadmap(); } catch { if (refreshTicket === RL.ticket) linkFacts(); }
    }
    else linkFacts();
  }
});
$("roadmap-open").addEventListener("click", () => {
  S.panelOpen = true; renderPanel(); $("roadmap-open").setAttribute("aria-expanded", "true");
  if (window.matchMedia("(max-width: 1180px)").matches) $("scrim").hidden = false;
  loadRoadmap();
  requestAnimationFrame(() => $("roadmap-block").scrollIntoView({ block: "start" }));
});

// ---------- halt / retry ----------
$("halt").addEventListener("click", async () => {
  if (!(await confirmDialog("Detener la misión", "Se cancela el trabajo en curso y no se delegará nada más. Puedes continuar escribiendo un mensaje.", "Detener"))) return;
  try { await api("POST", `/api/chat/missions/${encodeURIComponent(S.id)}/halt`, {}); notify("Misión detenida"); } catch (e) { notify(e.message, true); }
  await refreshDetail();
});
$("retry").addEventListener("click", async () => {
  const last = S.detail && [...S.detail.messages].reverse().find((m) => m.author === "owner");
  if (!last) return;
  if (await confirmDialog("Reintentar", "Se enviará de nuevo tu último mensaje a esta misma conversación.", "Reintentar")) send(last.text);
});
function openDelegationRetry(jobId, slot) {
  const director = S.overview?.director;
  const agents = S.overview?.agents.filter((a) => a.name !== director && a.state !== "not_configured") || [];
  const dialog = $("delegation-retry");
  const select = $("delegation-recipient");
  select.replaceChildren(new Option("Elige un ejecutor", ""), ...agents.map((a) => new Option(name(a.name), a.name)));
  $("delegation-task").value = "";
  $("delegation-error").hidden = true;
  dialog.dataset.mission = S.id;
  dialog.dataset.job = jobId;
  dialog.dataset.slot = slot;
  dialog.showModal();
}

$("delegation-cancel").addEventListener("click", () => $("delegation-retry").close());
$("delegation-retry-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const dialog = $("delegation-retry");
  const button = $("delegation-submit");
  if (button.disabled) return;
  const { mission, job, slot } = dialog.dataset;
  const text = $("delegation-task").value.trim();
  const error = $("delegation-error");
  if (!text || [...text].length > 3000) {
    error.textContent = "Escribe una tarea de 1 a 3.000 caracteres.";
    error.hidden = false;
    return;
  }
  button.disabled = true;
  error.hidden = true;
  try {
    await api("POST", `/api/chat/missions/${encodeURIComponent(mission)}/retry-delegation`,
      { job_id: job, slot: Number(slot), to: $("delegation-recipient").value, text });
    dialog.close();
    notify("Delegación aceptada");
    await refreshDetail();
  } catch (e) {
    error.textContent = e.message;
    error.hidden = false;
  } finally {
    button.disabled = false;
  }
});

$("reconcile").addEventListener("click", async () => {
  const id = S.id;
  const job = S.detail?.reconciliation_job;
  if (!id || !job || !(await confirmDialog("Conciliar misión",
    "Confirma después de revisar los commits, ramas y PR del trabajo interrumpido. Los trabajos que esperan se descartarán. Podrás continuar con una nueva instrucción.", "Confirmar revisión"))) return;
  try {
    await api("POST", `/api/chat/missions/${encodeURIComponent(id)}/reconcile`, { job_id: job });
    notify("Misión conciliada. Escribe cómo continuar.");
  } catch (e) { notify(e.message, true); }
  await refreshDetail();
});

// ---------- repository selector ----------
function renderRepositories() {
  const select = $("repository");
  if (!S.overview) return;
  const repos = S.overview.repositories || [];
  const bound = S.detail && S.detail.id === S.id ? S.detail.repository : null;
  const selected = bound || S.selectedRepo || S.overview.default_repository || repos[0];
  const choices = selected && !repos.includes(selected) ? [selected, ...repos] : repos;
  select.innerHTML = choices.map((name) => `<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`).join("");
  if (selected) select.value = selected;
  select.disabled = Boolean(S.id);
  select.title = S.id ? "El repositorio de una misión no se puede cambiar" : "Selecciona el repositorio antes de enviar";
}
$("repository").addEventListener("change", (e) => { S.selectedRepo = e.target.value; });

// ---------- composer ----------
const input = $("input");
// On phones Enter adds a new line, so the keyboard key must not claim to send.
if (window.matchMedia("(pointer: coarse)").matches) input.setAttribute("enterkeyhint", "enter");
function autosize() { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 220) + "px"; }
function updateSend() {
  const count = Array.from(input.value).length;
  const tooLong = count > MAX_MESSAGE_CHARS || utf8Size(input.value) > MAX_MESSAGE_BYTES;
  $("send").disabled = !input.value.trim() || tooLong;
  const size = $("message-size");
  size.hidden = count <= 6000;
  size.textContent = `${count.toLocaleString("es-MX")} / ${MAX_MESSAGE_CHARS.toLocaleString("es-MX")} caracteres${tooLong ? " · Reduce el texto antes de enviar; el borrador se conserva." : ""}`;
  size.classList.toggle("bad", tooLong);
}
input.addEventListener("input", () => { autosize(); updateSend(); S.drafts[S.id || ""] = input.value; });
input.addEventListener("keydown", (event) => {
  const touch = window.matchMedia("(pointer: coarse)").matches;
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && !touch) { event.preventDefault(); $("composer").requestSubmit(); }
});
$("composer").addEventListener("submit", (event) => {
  event.preventDefault();
  const text = input.value;
  if (!text.trim()) return;
  if (Array.from(text).length > MAX_MESSAGE_CHARS || utf8Size(text) > MAX_MESSAGE_BYTES) { notify("Mensaje demasiado largo: conserva y reduce el borrador.", true); return; }
  // A new mission must name its repository; keep the draft instead of failing after it is cleared.
  if (!S.id && !$("repository").value) { notify("Elige un proyecto antes de enviar.", true); return; }
  const draftKey = S.id || "";
  S.drafts[draftKey] = text;  // retain until the server accepts the exact content
  input.value = ""; autosize(); updateSend();
  send(text, draftKey);
});

async function post(entry) {
  const body = { text: entry.text, client_id: entry.clientId, client_at: entry.clientAt };
  if (!entry.mission) body.repository = entry.repository;
  const path = entry.mission ? `/api/chat/missions/${encodeURIComponent(entry.mission)}/messages` : "/api/chat/missions";
  return api("POST", path, body);
}
async function send(text, draftKey = S.id || "") {
  const entry = { clientId: uuid(), clientAt: new Date().toISOString(), text, status: "sending",
                  draftKey, mission: S.id, repository: $("repository").value, error: "" };
  entry.expected = await ownerMessageId(entry.clientId);
  S.pending.push(entry);
  renderThread({ force: true });
  await deliver(entry);
}
async function deliver(entry) {
  entry.status = "sending";
  try {
    const reply = await post(entry);
    entry.status = "sent";
    if (S.drafts[entry.draftKey] === entry.text) delete S.drafts[entry.draftKey];
    // A failed send may have restored this draft; clear it only when that same retry is accepted.
    if ((S.id || "") === entry.draftKey && input.value === entry.text) {
      input.value = ""; autosize(); updateSend();
    }
    if (!entry.mission) {
      entry.mission = reply.mission_id;
      location.hash = `#/m/${encodeURIComponent(reply.mission_id)}`;
    }
    await refreshDetail(); await refreshMissions();
  } catch (e) {
    entry.status = "failed"; entry.error = e.message;
    if (S.drafts[entry.draftKey] === entry.text && (S.id || "") === entry.draftKey && !input.value) {
      input.value = entry.text; autosize(); updateSend();
    }
  }
  renderThread({ force: true });
}
function resend(clientId) {
  const entry = S.pending.find((p) => p.clientId === clientId);
  if (entry) { renderThread({ force: true }); deliver(entry); }
}

// ---------- data ----------
async function refreshOverview() {
  try {
    S.overview = await api("GET", "/api/chat/state");
    $("agent-config").hidden = !S.overview.agent_config;
    renderRepositories(); renderRoute(); renderPanel(); renderHeader();
    if (!S.id) renderThread();
  } catch { /* keep last */ }
}
async function refreshMissions() {
  const mine = ++seq;
  try {
    const data = await api("GET", "/api/chat/missions?q=" + encodeURIComponent(S.search));
    if (mine <= seq) { S.missions = data.missions; renderMissions(); }
  } catch { /* keep last */ }
}
async function refreshDetail() {
  if (!S.id) { renderHeader(); renderPanel(); return; }
  const id = S.id;
  try {
    const detail = await api("GET", `/api/chat/missions/${encodeURIComponent(id)}`);
    if (id !== S.id) return;
    S.missingId = null;
    const changed = !S.detail || S.detail.id !== id || S.detail.version !== detail.version || S.detail.state !== detail.state;
    S.detail = detail;
    // owner messages that reached the controller are real now: drop their optimistic copies
    S.pending = S.pending.filter((p) => !(p.mission === id && p.status === "sent" && detail.messages.some((m) => m.id === p.expected || (p.expected === null && m.author === "owner" && m.text === p.text))));
    renderRepositories();
    renderHeader(); renderPanel();
    if (changed) renderThread();
  } catch (e) {
    if (e.status === 404 && id === S.id) { S.detail = null; S.missingId = id; renderHeader(); renderThread(); }
  }
}

function ensureLoop() { if (!S.looping) { S.looping = true; loop(); } }
async function loop() {
  loopCount += 1;
  if (!document.hidden && !$("app").hidden) {
    const active = S.detail && S.detail.id === S.id && (ACTIVE.has(S.detail.state) || S.pending.some((p) => p.status !== "failed"));
    if (S.id && (active || loopCount % 4 === 0)) await refreshDetail();
    if (loopCount % 3 === 0) await refreshMissions();
    if (loopCount % 6 === 0) await refreshOverview();
    if (loopCount % 40 === 0 && S.id && !RM.busy && !RL.id) { await loadRoadmap(); }
    if (loopCount % 20 === 0) document.querySelectorAll("time[data-t]").forEach((t) => { t.textContent = clock(t.dataset.t); });
  }
  setTimeout(loop, 1500);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden && !$("app").hidden) { refreshDetail(); refreshMissions(); refreshOverview(); } });

// ---------- navigation ----------
function currentId() {
  const m = location.hash.match(/^#\/m\/(.+)$/);
  return m ? decodeURIComponent(m[1]) : null;
}
async function route() {
  S.drafts[S.id || ""] = input.value;
  S.id = currentId();
  S.detail = null; S.missingId = null;
  input.value = S.drafts[S.id || ""] || ""; autosize(); updateSend();
  closeDrawers();
  closeRoadmapLink();
  RM.data = null; RM.result = null; RM.error = ""; RM.busy = false; RM.token += 1; RM.visit += 1;
  renderMissions(); renderHeader(); renderRepositories(); renderThread({ force: true }); renderRoadmap();
  await refreshDetail();
  loadRoadmap();
  scrollToBottom();
  if (matchMedia("(pointer: fine)").matches) input.focus();
}
window.addEventListener("hashchange", route);

function closeDrawers() {
  $("sidebar").classList.remove("open");
  $("scrim").hidden = true;
  if (window.matchMedia("(max-width: 1180px)").matches) { S.panelOpen = false; renderPanel(); }
}
$("menu").addEventListener("click", () => { $("sidebar").classList.add("open"); $("scrim").hidden = false; });
$("scrim").addEventListener("click", closeDrawers);
$("info").addEventListener("click", () => {
  S.panelOpen = !S.panelOpen;
  renderPanel();
  if (S.panelOpen) {
    // Prevent restored drawer scroll from hiding Equipo and its close control.
    const sheetBody = $("panel-body");
    if (sheetBody) {
      sheetBody.style.scrollBehavior = "auto";
      sheetBody.scrollTop = 0;
      requestAnimationFrame(() => { if (S.panelOpen) sheetBody.scrollTop = 0; });
    }
  }
  if (window.matchMedia("(max-width: 1180px)").matches) $("scrim").hidden = !S.panelOpen;
});
$("panel-close").addEventListener("click", () => { S.panelOpen = false; $("scrim").hidden = true; renderPanel(); });
document.addEventListener("keydown", (event) => { if (event.key === "Escape" && !document.querySelector("dialog[open]")) closeDrawers(); });
let searchTimer;
$("search").addEventListener("input", (event) => { clearTimeout(searchTimer); searchTimer = setTimeout(() => { S.search = event.target.value.trim(); refreshMissions(); }, 220); });

// Keep the iPhone web app at 1x scale. One-finger page and sheet scrolling remain enabled.
document.addEventListener("gesturestart", (event) => event.preventDefault(), { passive: false });
document.addEventListener("gesturechange", (event) => event.preventDefault(), { passive: false });

// Use the CSS dynamic viewport while the keyboard is closed. Applying visualViewport.height
// unconditionally can subtract iOS browser chrome twice and lift the whole chat/composer.
if (window.visualViewport) {
  const fit = () => {
    const vv = window.visualViewport;
    const keyboardOpen = document.activeElement === input && window.innerHeight - vv.height > 120;
    const root = document.documentElement.style;
    root.setProperty("--app-h", keyboardOpen ? vv.height + "px" : "100dvh");
    root.setProperty("--app-top", keyboardOpen ? vv.offsetTop + "px" : "0px");
    root.setProperty("--composer-safe-b", keyboardOpen ? "0px" : "var(--safe-b)");
    if (keyboardOpen) scrollToBottom();
  };
  window.visualViewport.addEventListener("resize", fit);
  window.visualViewport.addEventListener("scroll", fit);
  input.addEventListener("focus", fit);
  input.addEventListener("blur", fit);
  fit();
}

async function start() {
  $("login").hidden = true;
  $("app").hidden = false;
  await Promise.all([refreshOverview(), refreshMissions()]);
  await route();
  ensureLoop();
}
(async () => {
  const session = await fetch("/api/chat/session", { credentials: "same-origin", cache: "no-store" }).then((r) => r.json()).catch(() => ({}));
  if (!session.authenticated) { showLogin(); return; }
  await start();
})();
