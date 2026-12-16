'use strict';
const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const labels = {queued:'En cola',running:'En curso',succeeded:'Terminado',failed:'Error',cancelled:'Cancelado',interrupted:'Revisar'};
const toolLabel = t => t === 'system.info' ? 'Información del equipo' : t === 'python.run' ? 'Python' : t.replace('profile:', 'Perfil · ');
const computeLabel = mode => mode === 'gpu' ? 'GPU' : mode === 'cpu' ? 'CPU' : 'Según herramienta';
const supportsCompute = (n, t, m) => (n.info.compute_modes?.[t] || []).includes(m);
function computeResources(n) {
  const gpus = n.info.gpus || [];
  const gpuReady = n.grants.some(t=>supportsCompute(n,t,'gpu'));
  const cpu = `<button class="compute-option" data-compute="cpu" data-node="${esc(n.id)}"><span class="resource-icon">▦</span><span><strong>CPU</strong><small>${n.info.cpu_count ? esc(n.info.cpu_count)+' procesadores lógicos' : 'Por detectar'}</small></span><span class="resource-arrow">↗</span></button>`;
  const gpuInfo=gpus.map(g=>esc(g.name)+(g.memory_mb!=null?' · '+(g.memory_mb/1024).toFixed(1)+' GB VRAM':'')).join(' / ');
  const gpu = gpus.length && gpuReady ? `<button class="compute-option gpu" data-compute="gpu" data-node="${esc(n.id)}"><span class="resource-icon">◈</span><span><strong>GPU</strong><small>${gpuInfo}</small></span><span class="resource-arrow">↗</span></button>` : `<div class="compute-option unavailable"><span class="resource-icon">◈</span><span><strong>GPU</strong><small>${gpus.length?gpuInfo+' · habilita una herramienta GPU':'Sin GPU NVIDIA reportada'}</small></span></div>`;
  return `<div class="compute-resources">${cpu}${gpu}</div>`;
}
let state = {nodes:[],jobs:[],url:''}, currentView = 'jobs', filter = 'all', currentJob = null, pairedConfig = null, timer = null;
let refreshing = false, toastTimer, focusedMission = null;
// --- Mobile interaction: refreshes, dialogs and keyboard without blocking scroll.
// Rewriting identical markup every 3 s cancels iOS momentum scrolling, drops focus and
// re-announces live regions, so unchanged sections are left untouched.
const renderedMarkup = new WeakMap();
function setHTML(element, markup) {
  if (renderedMarkup.get(element) === markup) return false;
  element.innerHTML = markup; renderedMarkup.set(element, markup); return true;
}
function setText(element, text) { text = String(text); if (element.textContent !== text) element.textContent = text; }
function setFlag(element, property, value) { if (element[property] !== value) element[property] = value; }
// Passive observers only: they never cancel touches or wheel. Momentum
// after the finger lifts keeps emitting scroll events, so a plain tap adds no delay.
let touchActive = false, touchStartedAt = 0, lastScrollAt = 0, renderTimer = null;
function userScrolling(now = Date.now()) {
  return (touchActive && now - touchStartedAt < 15000) || now - lastScrollAt < 600;
}
function scheduleRender() {
  if (renderTimer !== null) return;
  const attempt = () => {
    if (userScrolling()) { renderTimer = setTimeout(attempt, 250); return; }
    renderTimer = null; render();
  };
  attempt();
}
document.addEventListener('touchstart', () => { touchActive = true; touchStartedAt = Date.now(); }, {passive:true, capture:true});
for (const type of ['touchend', 'touchcancel'])
  document.addEventListener(type, e => { if (!e.touches || !e.touches.length) touchActive = false; }, {passive:true, capture:true});
document.addEventListener('scroll', () => { lastScrollAt = Date.now(); }, {passive:true, capture:true});
// The bottom sheet follows the on-screen keyboard (visual viewport). A page pinch-zoomed
// in a Safari tab (scale ≠ 1) keeps the browser's own behavior.
function updateViewportInsets() {
  const vv = window.visualViewport, style = document.documentElement.style;
  if (!vv || !document.querySelector('dialog[open]') || Math.abs(vv.scale - 1) > 0.01) {
    style.removeProperty('--keyboard-inset'); style.removeProperty('--visual-height'); return;
  }
  style.setProperty('--keyboard-inset', Math.max(0, Math.round(window.innerHeight - vv.height - vv.offsetTop)) + 'px');
  style.setProperty('--visual-height', Math.round(vv.height) + 'px');
}
let dialogScroll = null;
function openDialog(dialog) {
  if (!dialogScroll) dialogScroll = {x:window.scrollX, y:window.scrollY, view:currentView};
  dialog.showModal(); updateViewportInsets();
}
function dialogClosed() {
  updateViewportInsets();
  if (document.querySelector('dialog[open]') || !dialogScroll) return;
  const saved = dialogScroll; dialogScroll = null;
  // The page is only locked (CSS) on the mobile layout; there, return to the reading
  // position if focus restoration or the keyboard moved it, unless the view changed.
  if (!window.matchMedia('(max-width:760px)').matches) return;
  requestAnimationFrame(() => {
    if (saved.view === currentView && (Math.abs(window.scrollY - saved.y) > 1 || Math.abs(window.scrollX - saved.x) > 1))
      window.scrollTo(saved.x, saved.y);
  });
}
// --- End mobile interaction.
// --- Installed app gestures: the owner chose no page zoom and no sideways pan in the
// home-screen app. Safari tabs and desktop keep normal zoom. Vertical scrolling is never
// cancelled: CSS (html.installed-app) allows pan-y only, the viewport cannot scale (also
// stops focus autozoom), and Safari's gesturestart/gesturechange, which fire only for
// two-finger pinch or rotate, are cancelled. No touchmove or wheel listener is added.
function installedTouchApp(win = window) {
  const media = query => !!(win.matchMedia && win.matchMedia(query).matches);
  // navigator.standalone is set only by iOS home-screen apps; elsewhere require touch.
  return win.navigator?.standalone === true ||
    ((media('(display-mode: standalone)') || media('(display-mode: fullscreen)')) && media('(pointer: coarse)'));
}
function lockInstalledZoom(win = window, doc = document) {
  if (!installedTouchApp(win)) return false;
  doc.documentElement.classList.add('installed-app');
  const meta = doc.querySelector('meta[name="viewport"]');
  if (meta && !/user-scalable/.test(meta.content))
    meta.content += ', minimum-scale=1, maximum-scale=1, user-scalable=no';
  const cancel = event => { if (event.cancelable !== false) event.preventDefault(); };
  for (const type of ['gesturestart', 'gesturechange']) doc.addEventListener(type, cancel, {passive:false});
  return true;
}
lockInstalledZoom();
// --- End installed app gestures.
// Exact push link format: #mision=<project>/<mission_id>. Reject invalid paths.
function missionFromHash(hash) {
  if (typeof hash !== 'string' || !hash.startsWith('#mision=')) return null;
  let value;
  try { value = decodeURIComponent(hash.slice('#mision='.length)); }
  catch (_) { return null; }
  const names = value.split('/');
  if (names.length !== 2 || names.some(x=>x==='.'||x==='..'||!/^[A-Za-z0-9._:-]{1,100}$/.test(x))) return null;
  return {project:names[0],missionId:names[1]};
}
function sameMission(a, b) {
  return !!a && !!b && a.project===b.project && a.missionId===b.missionId;
}
function missionMarkup(m, linked=false) {
  return '<article class="mission-card'+(linked?' mission-linked':'')+'"><div class="mission-main"><div class="mission-kicker">'+esc(m.project)+'</div>'+
    '<h3>'+esc(m.title||m.mission_id)+'</h3><p>'+esc(m.message||eventNames[m.kind]||'Actualización recibida')+'</p>'+
    '<span class="mission-meta">Agente: '+esc(m.agent)+' · '+timestamp(m.updated_at)+'</span>'+
    (m.technical&&m.technical!==m.status?'<span class="mission-meta">Resultado técnico: '+esc(missionStates[m.technical]||m.technical)+'</span>':'')+
    (m.status==='waiting_quota'&&m.retry_at?'<span class="mission-retry">Próximo intento informado: '+timestamp(m.retry_at)+'</span>':'')+
    '</div><span class="mission-state '+esc(m.status)+'">'+esc(missionStates[m.status]||m.status)+'</span></article>';
}
async function api(path, data) {
  const response = await fetch(path, data === undefined ? {credentials:'same-origin'} : {method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
  const value = await response.json();
  if (!response.ok) {
    if (response.status === 401 && path !== '/api/login') showLogin();
    throw new Error(value.error || 'No se pudo completar la solicitud');
  }
  return value;
}
function toast(text) { $('#toast').textContent=text; $('#toast').hidden=false; clearTimeout(toastTimer); toastTimer=setTimeout(()=>$('#toast').hidden=true,4500); }
function showLogin() { resetNoticeState=null;resetPushDevice=null;resetSeen=null; $('#app').hidden=true; $('#login').hidden=false; if(timer)clearInterval(timer);timer=null;document.querySelectorAll('dialog[open]').forEach(d=>d.close()); }
function badge(j) { return `<span class="badge ${esc(j.status)}">${esc(labels[j.status])}${j.cancel_requested && j.status==='running' ? ' · deteniendo' : ''}</span>`; }
function name(id) { return state.nodes.find(n=>n.id===id)?.name || 'Equipo'; }
function timestamp(ts) { return ts ? new Date(ts*1000).toLocaleString('es-MX',{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'}) : '—'; }
function subtitle(n) {
  if (!n.last_seen) return 'Esperando la primera conexión';
  const i=n.info;
  return [i.os, i.cpu_count ? `${i.cpu_count} CPU` : '', i.ram_gb ? `${i.ram_gb} GB RAM` : ''].filter(Boolean).join(' / ');
}
function nodeCard(n, detailed=false) {
  const active=state.jobs.find(j=>j.assigned===n.id && j.status==='running');
  const queued=state.jobs.filter(j=>j.target===n.id && j.status==='queued').length;
  const connection=n.paused ? 'En pausa' : n.online ? 'Conectado' : 'Sin conexión';
  const tools=n.capabilities.length ? n.capabilities : n.grants;
  return `<article class="node-card"><div class="node-card-top"><span class="machine-icon" aria-hidden="true">${n.kind==='vps'?'▤':'▣'}</span><span class="node-state"><span class="dot ${!n.online || n.paused ? 'off':''}"></span>${connection}</span></div><h2>${esc(n.name)}</h2><div class="node-subtitle">${esc(subtitle(n))}</div>${computeResources(n)}${detailed ? `<dl class="hardware"><div><dt>SISTEMA</dt><dd>${esc(n.info.os || 'Pendiente')}</dd></div><div><dt>PROCESADORES LÓGICOS</dt><dd>${esc(n.info.cpu_count || '—')}</dd></div><div><dt>MEMORIA RAM</dt><dd>${n.info.ram_gb?esc(n.info.ram_gb)+' GB':'—'}</dd></div><div><dt>DISCO LIBRE</dt><dd>${n.info.disk_free_gb?esc(n.info.disk_free_gb)+' GB':'—'}</dd></div><div><dt>GPU DETECTADA</dt><dd>${esc(n.info.gpu || 'Sin GPU reportada')}</dd></div><div><dt>ÚLTIMA SEÑAL</dt><dd>${timestamp(n.last_seen)}</dd></div></dl><div class="tools">${tools.map(t=>`<span class="tool">${esc(toolLabel(t))}</span>`).join('')}</div>`:''}<div class="node-card-footer"><span>${active?'↗ '+esc(active.title):queued?queued+' en cola':n.online?'Disponible para trabajar':'Los trabajos esperan a este equipo'}</span><button class="quiet" data-pause="${esc(n.id)}" data-paused="${n.paused?'0':'1'}">${n.paused?'Reanudar':'Pausar'}</button></div></article>`;
}
function unpairedCard(kind) {
  return `<article class="node-card unpaired"><div class="node-card-top"><span class="machine-icon">${kind==='vps'?'▤':'▣'}</span><span class="node-state">POR CONECTAR</span></div><h2>${kind==='vps'?'Tu VPS de Contabo':'Tu computadora local'}</h2><p>${kind==='vps'?'Agentes, automatización y trabajos que deben seguir encendidos.':'GPU, render y herramientas instaladas en tu escritorio.'}</p><button class="text-link" data-add-kind="${kind}">Conectar ${kind==='vps'?'VPS':'PC'} ↗</button></article>`;
}

const missionStates = {working:'Trabajando',waiting_quota:'Esperando cuota',approval:'Requiere aprobación',completed:'Completada',failed:'Error',paused:'Pausada'};
const eventNames = {
  'mission.started':'Misión iniciada','mission.progress':'Avance','mission.completed':'Misión completada',
  'mission.failed':'Misión fallida','mission.approval_required':'Aprobación pendiente',
  'mission.paused':'Misión pausada','agent.rate_limited':'Límite de uso',
  'agent.resumed':'Agente reanudado','agent.review_requested':'Revisión solicitada',
  'agent.review_completed':'Revisión terminada','agent.context_handoff':'Cambio de contexto',
  'mission.round_started':'Ronda iniciada','mission.corrections_requested':'Correcciones solicitadas',
  'mission.checkpoint':'Checkpoint','agent.working':'Agente trabajando','agent.available':'Agente disponible',
  'agent.waiting_reset':'Esperando restablecimiento','agent.auth_error':'Error de autenticación',
  'agent.intervention_required':'Requiere intervención','agent.attempt_failed':'Intento con error',
  'agent.attempt_interrupted':'Intento interrumpido'
};
const agentStates = {working:'Trabajando',available:'Disponible',waiting_reset:'Esperando restablecimiento',auth_error:'Error de autenticación',intervention_required:'Requiere intervención',unknown:'Sin datos'};
function agentCard(id, a) {
  a = a || {state:'unknown'};
  const label = agentStates[a.state] || 'Sin datos';
  // retry_at is only ever the provider-supplied time; without it the reset time is unknown.
  const quota = a.quota==='waiting_reset' ? (a.retry_at ? 'Restablecimiento informado por el proveedor: '+timestamp(a.retry_at) : 'Hora de restablecimiento desconocida') : 'Cuota: sin datos informados';
  return '<article class="mission-card"><div class="mission-main"><div class="mission-kicker">'+esc(id==='claude'?'CLAUDE':'CODEX')+'</div>'+
    '<h3>'+esc(label)+'</h3><p>'+esc(a.message||'Ningún evento ha informado el estado de este agente.')+'</p>'+
    '<span class="mission-meta">'+(a.since?'Desde '+timestamp(a.since)+(a.mission_id?' · '+esc(a.mission_id):''):'Sin eventos')+'</span>'+
    '<span class="mission-retry">'+esc(quota)+'</span>'+
    (a.session_changed_at?'<span class="mission-meta">Último cambio de sesión: '+timestamp(a.session_changed_at)+'</span>':'')+
    '</div><span class="mission-state '+esc(a.state)+'">'+esc(label)+'</span></article>';
}
function resetCountdown(resetAt, now=Date.now()/1000) {
  if (typeof resetAt!=='number'||!Number.isFinite(resetAt)) return 'Tiempo de restablecimiento no informado';
  const seconds=Math.max(0,Math.ceil(resetAt-now));
  if (!seconds) return 'Restablecimiento pendiente de confirmar';
  const days=Math.floor(seconds/86400), hours=Math.floor(seconds%86400/3600), minutes=Math.floor(seconds%3600/60), rest=seconds%60;
  return ('Faltan '+(days?days+' d ':'')+(days||hours?hours+' h ':'')+(days||hours||minutes?minutes+' min ':'')+(!days?rest+' s':'')).trimEnd();
}
function updateResetCountdowns() {
  document.querySelectorAll('[data-reset-at]').forEach(element=>{
    const text=resetCountdown(Number(element.dataset.resetAt));
    if(element.textContent!==text)element.textContent=text;
  });
}
let resetNoticeState=null, resetPushDevice=null, resetPushBusy=false, resetSeen=null;
function savedResetDevice(value) {
  try { if(value===undefined)return localStorage.getItem('forge-reset-device');
    if(value===null)localStorage.removeItem('forge-reset-device');else localStorage.setItem('forge-reset-device',value);
  } catch (_) { /* Browser storage can be disabled; the next click can re-register. */ }
  return null;
}
function renderResetNotifications() {
  const button=$('#enable-reset-push'), detail=$('#reset-push-status');
  const push=resetNoticeState?.channels?.push, prefs=resetNoticeState?.preferences?.push;
  const supported=window.isSecureContext&&'Notification' in window&&'PushManager' in window&&'serviceWorker' in navigator;
  const configured=!!(resetPushDevice&&prefs?.['subscription.reset']);
  const active=configured&&supported&&Notification.permission==='granted';
  button.disabled=resetPushBusy||(!configured&&(!supported||(resetNoticeState&&!push?.available)));
  button.textContent=resetPushBusy?'Guardando…':configured?'Desactivar en este dispositivo':!resetNoticeState?'Reintentar comprobación':'Activar avisos en este dispositivo';
  detail.textContent=active?'Avisos de restablecimiento activados en este dispositivo.':
    !supported?'Este navegador no permite avisos push. En iPhone, añade Forge Link a la pantalla de inicio y ábrelo desde allí.':
    Notification.permission==='denied'?'Los avisos están bloqueados. Permítelos en los ajustes del navegador y vuelve a activarlos aquí.':
    !resetNoticeState?'No se pudo comprobar el estado de los avisos. Vuelve a intentarlo.':!push?.available?'Los avisos push no están disponibles todavía. Puedes consultar los restablecimientos aquí.':
    'Actívalos para recibir un aviso aunque cierres Forge Link.';
}
async function loadResetNotifications() {
  try {
    resetNoticeState=await api('/api/notifications');
    const id=savedResetDevice()||resetPushDevice?.id;
    const device=(resetNoticeState.subscriptions||[]).find(d=>d.id===id&&!d.revoked_at);
    const registration='serviceWorker' in navigator?await navigator.serviceWorker.getRegistration():null;
    resetPushDevice=device&&registration&&await registration.pushManager.getSubscription()?device:null;
  } catch (_) { resetNoticeState=null;resetPushDevice=null; }
  renderResetNotifications();
}
function vapidBytes(value) {
  const raw=atob(value.replace(/-/g,'+').replace(/_/g,'/').padEnd(Math.ceil(value.length/4)*4,'='));
  return Uint8Array.from(raw,c=>c.charCodeAt(0));
}
async function toggleResetPush() {
  if(resetPushBusy)return;
  if(!resetNoticeState) { await loadResetNotifications(); return; }
  resetPushBusy=true;renderResetNotifications();
  try {
    if(resetPushDevice&&resetNoticeState.preferences?.push?.['subscription.reset']) {
      await api('/api/notifications/push/subscriptions/'+resetPushDevice.id+'/revoke',{});
      savedResetDevice(null);resetPushDevice=null;
      const registration=await navigator.serviceWorker.getRegistration();
      const subscription=registration?await registration.pushManager.getSubscription():null;
      if(subscription)await subscription.unsubscribe();
      toast('Avisos desactivados en este dispositivo.');
    } else {
      // Called directly from the button's click, before any network await.
      const permission=await Notification.requestPermission();
      if(permission!=='granted')throw new Error('No se concedió permiso. Puedes activarlo más tarde desde los ajustes del navegador.');
      const registration=await navigator.serviceWorker.ready;
      let subscription=await registration.pushManager.getSubscription();
      if(!subscription)subscription=await registration.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:vapidBytes(resetNoticeState.channels.push.vapid_public_key)});
      const device=await api('/api/notifications/push/subscriptions',{name:'Avisos de cuotas',subscription:subscription.toJSON()});
      resetPushDevice=device;
      savedResetDevice(device.id);
      await api('/api/notifications/preferences',{push:{'subscription.reset':true}});
      toast('Recibirás un aviso cuando se confirme un restablecimiento.');
    }
  } catch(error) { toast(error.message); }
  finally { resetPushBusy=false;await loadResetNotifications(); }
}
function renderResetHistory() {
  const events=state.subscription_resets||[];
  const names={five_hour:'5 horas',primary:'ventana principal',seven_day:'semanal',secondary:'ventana secundaria',seven_day_opus:'semanal de Opus',seven_day_sonnet:'semanal de Sonnet'};
  const text=e=>providerTitle(e.provider)+' · '+(names[e.window_id]||'Cuota')+' restablecida';
  setHTML($('#subscription-reset-history'),events.length?events.map(e=>'<div class="reset-history-item"><strong>'+esc(text(e))+'</strong><time>'+esc(new Date(e.confirmed_at*1000).toLocaleString('es-MX'))+'</time></div>').join(''):'<p class="usage-reset">Los restablecimientos confirmados aparecerán aquí.</p>');
  if(resetSeen!==null) {
    const unseen=events.filter(e=>!resetSeen.has(e.id));
    if(unseen.length)toast(unseen.map(text).join(' · '));
  }
  resetSeen=new Set(events.map(e=>e.id));
}

// Grok's CLI only says whether a session is signed in: connection is shown apart
// from quota, and its quota stays unknown unless the provider reports windows.
const subscriptionProviders={claude:{title:'Claude'},codex:{title:'Codex'},grok:{title:'Grok',session:true}};
const providerTitle=p=>subscriptionProviders[p]?.title||'Proveedor';
function sessionLine(value, date) {
  const checked=value.connection_checked_at?' · comprobada '+date(value.connection_checked_at):'';
  const fresh=value.connection_stale===false;
  const text=value.connection==='connected'?(fresh?'Sesión conectada':'Sesión conectada en la última comprobación')+checked
    :value.connection==='auth_required'?'Sin sesión iniciada'+checked
    :value.connection_checked_at?'No se pudo comprobar la sesión'+checked:'Sesión sin comprobar';
  const tone=value.connection==='connected'&&fresh?'connected':value.connection==='auth_required'?'signed-out':'unknown';
  return '<p class="usage-connection '+tone+'">'+text+'</p>';
}
function subscriptionCard(provider, subscription) {
  const value=subscription||{}, windows=value.windows||[], stale=value.stale!==false;
  const session=!!subscriptionProviders[provider]?.session, title=providerTitle(provider);
  const connected=session&&value.connection==='connected'&&value.connection_stale===false;
  const format=n=>new Intl.NumberFormat('es-MX',{maximumFractionDigits:1}).format(n);
  const date=ts=>esc(new Date(ts*1000).toLocaleString('es-MX',{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',timeZoneName:'short'}));
  const meters=windows.length?windows.map(w=>{
    const used=typeof w.used_percent==='number'&&Number.isFinite(w.used_percent)&&w.used_percent>=0&&w.used_percent<=100?w.used_percent:null;
    const expired=w.resets_at!=null&&w.resets_at<=Date.now()/1000;
    const old=stale||expired;
    const tone=old?'old':used>=100?'full':used>=80?'high':'';
    const reset=expired?'Ventana terminada · esperando nueva lectura':w.resets_at?'Se restablece '+date(w.resets_at):'Restablecimiento no informado';
    return '<div class="usage-window '+tone+'"><div class="usage-window-heading"><strong>'+esc(w.label)+'</strong><span>'+(used===null?'Sin datos':format(used)+' % usado')+'</span></div>'+
      (used===null?'<div class="usage-track unknown"></div>':'<progress class="usage-progress" max="100" value="'+used+'" aria-label="'+esc(title+' · '+w.label+(old?' · última lectura':'')+' · porcentaje usado')+'">'+format(used)+' %</progress>')+
      // The countdown text is filled by updateResetCountdowns so the markup stays stable between refreshes.
      '<div class="usage-window-meta"><span>'+(used===null?'Consumo desconocido':format(100-used)+' % disponible'+(old?' en la última lectura':''))+'</span><span>Límite: 100 %</span></div><p class="usage-reset">'+reset+'</p>'+(w.resets_at!=null?'<p class="usage-countdown" data-reset-at="'+w.resets_at+'"></p>':'')+'</div>';
  }).join(''):'<div class="usage-empty">'+(session?(value.connection==='auth_required'?'Inicia sesión en '+title+' en el equipo del colector. La cuota sigue sin informarse.':value.connection==='connected'?'Cuota no informada: la sesión no publica uso, límites ni restablecimiento. No se estima ningún porcentaje.':'Sin datos de sesión ni de cuota.')
    :value.status==='auth_required'?'La sesión necesita autenticarse de nuevo en este equipo.':'Todavía no hay una lectura de esta suscripción.')+'</div>';
  const label=!windows.length?(connected?'Conectado':session&&value.connection==='auth_required'?'Sin sesión':'Sin datos'):stale?'Lectura anterior':windows.some(w=>w.resets_at&&w.resets_at<=Date.now()/1000)?'Pendiente de actualizar':'Actualizado';
  return '<article class="subscription-card" data-provider="'+esc(provider)+'"><div class="subscription-heading"><div><span class="mission-kicker">SUSCRIPCIÓN</span><h2>'+esc(title)+(value.plan?' <span class="subscription-plan">'+esc(value.plan)+'</span>':'')+'</h2></div><span class="usage-status '+(stale&&!(connected&&!windows.length)?'old':'')+'">'+label+'</span></div>'+(session?sessionLine(value,date):'')+meters+
    '<footer class="usage-footer"><span>'+esc(value.source||title)+'</span><span>'+(value.observed_at?'Leído '+date(value.observed_at):session?'Cuota sin lectura':'Sin lectura')+'</span></footer>'+
    (windows.length&&(value.status!=='ok'||session&&value.connection==='auth_required')?'<p class="usage-warning">'+(value.status==='auth_required'||session&&value.connection==='auth_required'?'Vuelve a iniciar sesión en '+title+' en este equipo.':'No se pudo actualizar. Se conserva la última lectura.')+'</p>':'')+'</article>';
}
function renderSubscriptions() {
  const subscriptions=state.subscriptions||{};
  const cards=Object.keys(subscriptionProviders).map(p=>subscriptionCard(p,subscriptions[p])).join('');
  setHTML($('#subscription-cards'),cards);
  setHTML($('#agent-subscriptions'),cards);
  updateResetCountdowns();renderResetHistory();
}

function renderAgents() {
  const missions=state.missions||[], events=state.agent_events||[], agents=state.agents||{};
  setHTML($('#agent-status'),agentCard('claude',agents.claude)+agentCard('codex',agents.codex));
  const controls=state.agent_controls||{};
  setFlag($('#agent-pause'),'disabled',!controls.pause);
  $('.agent-controls').classList.toggle('enabled',!!controls.pause);
  setText($('#agent-controls-reason'),controls.reason||'Sin control disponible.');
  setText($('#agent-missions-total'),missions.length);
  setText($('#agent-missions-active'),missions.filter(m=>m.status==='working').length);
  setText($('#agent-missions-quota'),missions.filter(m=>m.status==='waiting_quota').length);
  setText($('#agent-missions-approval'),missions.filter(m=>m.status==='approval').length);
  const route=missionFromHash(location.hash);
  const matched=route&&missions.find(m=>m.project===route.project&&m.mission_id===route.missionId);
  const cached=route&&focusedMission&&sameMission(route,focusedMission)?focusedMission:null;
  setFlag($('#mission-focus'),'hidden',!route);
  if(route) setHTML($('#mission-focus-card'),matched?missionMarkup(matched,true)
    :cached&&cached.mission?missionMarkup(cached.mission,true)
    :'<div class="agent-empty"><p>'+esc(cached&&cached.error?'No se pudo cargar la misión: '+cached.error:'Consultando la misión '+route.project+' / '+route.missionId+'…')+'</p></div>');
  setHTML($('#mission-list'),missions.length?missions.map(m=>missionMarkup(m,!!route&&m.project===route.project&&m.mission_id===route.missionId)).join(''):'<div class="agent-empty"><strong>Todavía no hay misiones registradas.</strong><p>Cuando conectemos el controlador Codex ↔ Claude, sus eventos aparecerán aquí.</p></div>');
  setHTML($('#agent-event-list'),events.length?events.map(e=>
    '<div class="agent-event"><span class="event-dot" aria-hidden="true"></span><div><strong>'+esc(eventNames[e.kind]||e.kind)+'</strong>'+
    '<p>'+esc(e.project)+' · '+esc(e.mission_id)+' · '+esc(e.agent)+(e.message?' — '+esc(e.message):'')+'</p>'+
    '</div><time title="Hora del hecho según la fuente">'+timestamp(e.occurred_at)+'</time></div>'
  ).join(''):'<div class="agent-empty"><p>Sin eventos todavía. No se muestran datos de ejemplo.</p></div>');
}

function updateMobileConnection(connected) {
  const status=$('#mobile-connection-status'), indicator=$('#mobile-connection');
  setText(status,connected?'Conectado':'Sin conexión');
  indicator.classList.toggle('is-offline',!connected);
  $('.mobile-live').classList.toggle('is-offline',!connected);
  setText($('.mobile-live').lastChild,connected?' Actualizado':' Sin conexión');
}
function render() {
  const activeJobs=state.jobs.filter(j=>['running','queued'].includes(j.status));
  const onlineNodes=state.nodes.filter(n=>n.online).length;
  setText($('#mobile-running'),activeJobs.length);
  setText($('#mobile-online'),onlineNodes);
  setText($('#mobile-overview-note'),onlineNodes===0?'Ningún equipo en línea por ahora.':onlineNodes===1?'1 equipo en línea.':onlineNodes+' equipos en línea.');
  setText($('#nav-count'),state.jobs.filter(j=>['running','queued'].includes(j.status)).length);
  setText($('#total-jobs'),state.jobs.length);
  let cards=state.nodes.map(n=>nodeCard(n)).join('');
  for(const kind of ['vps','pc'])if(!state.nodes.some(n=>n.kind===kind))cards+=unpairedCard(kind);
  setHTML($('#node-cards'),cards);
  setHTML($('#nodes-detail'),state.nodes.length ? state.nodes.map(n=>nodeCard(n,true)).join('') : unpairedCard('vps')+unpairedCard('pc'));
  const jobs=state.jobs.filter(j=>filter==='all'||(filter==='active'?['running','queued'].includes(j.status):!['running','queued'].includes(j.status)));
  renderSubscriptions();
  renderAgents();
  setHTML($('#job-rows'),jobs.length?jobs.map(j=>`<button class="job-row job-${esc(j.status)}" data-job="${j.id}"><span><span class="job-title">${esc(j.title)}</span><span class="job-tool">${esc(toolLabel(j.type))} <span class="compute-tag">${computeLabel(j.compute)}</span></span></span><span class="job-target">${esc(j.assigned?name(j.assigned):j.target?name(j.target):'Automático')}</span><span>${badge(j)}</span><span class="job-time">${timestamp(j.created)}</span><span class="arrow">↗</span></button>`).join(''):`<div class="empty-jobs"><div class="empty-symbol">◫</div><h3>${filter==='all'?'Tu siguiente idea empieza aquí.':'No hay trabajos en esta vista.'}</h3><p>${filter==='all'?'Conecta tus equipos y envía tu primer trabajo.':'Los nuevos resultados aparecerán automáticamente.'}</p>${filter==='all'?'<button class="secondary" id="empty-create">Crear un trabajo ↗</button>':''}</div>`);
}
async function refresh() {
  if(refreshing||$('#app').hidden)return;
  refreshing=true;
  try {
    state=await api('/api/state'); scheduleRender();
    $('#connection-dot').classList.toggle('off',false);setText($('#connection-text'),'Controlador conectado');updateMobileConnection(true);
    if(currentJob && $('#detail-dialog').open)await refreshDetail();
  } catch(error) { $('#connection-dot').classList.toggle('off',true);setText($('#connection-text'),'Sin conexión al controlador');updateMobileConnection(false); }
  finally {refreshing=false;}
}
async function enter() {
  state=await api('/api/state'); $('#login').hidden=true;$('#app').hidden=false;render();setView(currentView);updateMobileConnection(true);
  if(timer)clearInterval(timer);timer=setInterval(refresh,3000);
  await applyMissionRoute();
  await loadResetNotifications();
}
async function applyMissionRoute() {
  if (location.hash==='#suscripciones' && !$('#app').hidden) { setView('subscriptions'); return; }
  const route=missionFromHash(location.hash);
  if (!route || $('#app').hidden) { renderAgents(); return; }
  setView('agents');renderAgents();
  $('#mission-focus').scrollIntoView({block:'start'});
  if ((state.missions||[]).some(m=>m.project===route.project&&m.mission_id===route.missionId)) return;
  if (focusedMission && sameMission(route,focusedMission) && focusedMission.mission) return;
  try {
    const result=await api('/api/missions/'+encodeURIComponent(route.project)+'/'+encodeURIComponent(route.missionId));
    if (sameMission(route,missionFromHash(location.hash))) {
      focusedMission={...route,mission:result.mission};renderAgents();
    }
  } catch(error) {
    if (sameMission(route,missionFromHash(location.hash))) {
      focusedMission={...route,error:error.message};renderAgents();
    }
  }
}
window.addEventListener('hashchange',()=>{applyMissionRoute().catch(error=>toast(error.message));});
function setView(view) {
  const views=['jobs','subscriptions','agents','nodes','setup'];
  if(!views.includes(view))return;
  currentView=view;
  document.body.dataset.view=view;
  for(const v of views)$('#'+v+'-view').hidden=v!==view;
  document.querySelectorAll('nav [data-view]').forEach(b=>{
    // Subscriptions is reached from Misiones, so that mobile tab stays current.
    const active=b.dataset.view===view||b.dataset.also===view;
    b.classList.toggle('active',active);
    if(active)b.setAttribute('aria-current','page');
    else b.removeAttribute('aria-current');
  });
  $('#mobile-back').hidden=view!=='setup';
  $('#mobile-settings').hidden=view==='setup';
  const values={subscriptions:['Suscripciones','CLAUDE + CODEX + GROK','Tu uso, a la vista.','Consulta cuánto has usado, cuánto queda y cuándo se restablece cada límite.'],jobs:['Centro de trabajo','CONTROL DE OPERACIONES','Tu capacidad, conectada.','Elige un destino. Pon tus máquinas a trabajar.'],agents:['Agentes IA','CLAUDE + CODEX','Desarrollo bajo control.','Misiones, revisiones, límites y actividad real desde Contabo.'],nodes:['Mis equipos','TU RED DE HERRAMIENTAS','Cada máquina, su fortaleza.','El estado y las herramientas reales de tu taller.'],setup:['Conectar equipo','DEL ESCRITORIO A LA NUBE','Haz más grande tu taller.','Un agente por equipo. Una sola cola de trabajo.']}[view];
  ['breadcrumb','page-eyebrow','page-title','page-description'].forEach((id,i)=>$('#'+id).textContent=values[i]);
  if(window.matchMedia('(max-width:760px)').matches){
    $('#page-title').textContent={jobs:'Inicio',subscriptions:'Suscripciones',agents:'Misiones',nodes:'Equipos',setup:'Ajustes'}[view];
  }
}
window.matchMedia('(max-width:760px)').addEventListener('change',()=>setView(currentView));
function openNode(kind='pc') { $('#node-form').reset();$('#node-kind').value=kind;$('#node-url').value=state.url||location.origin;$('#node-error').textContent='';openDialog($('#node-dialog')); }
function updateTools() {
  const target=$('#job-target').value, previous=$('#job-type').value;
  const nodes=target?state.nodes.filter(n=>n.id===target):state.nodes;
  const tools=[...new Set(nodes.flatMap(n=>n.grants))];
  $('#job-type').innerHTML=tools.length?tools.map(t=>`<option value="${esc(t)}">${esc(toolLabel(t))}</option>`).join(''):'<option value="">Primero conecta un equipo</option>';
  if(tools.includes(previous))$('#job-type').value=previous;
  updatePayload();
}
function updatePayload() {
  const t=$('#job-type').value;
  const gpuOption=$('#job-compute').querySelector('option[value="gpu"]');
  gpuOption.disabled=t==='system.info';
  if(t==='system.info' && $('#job-compute').value==='gpu')$('#job-compute').value='cpu';
  const mode=$('#job-compute').value;
  $('#code-field').hidden=t!=='python.run';$('#payload-field').hidden=!t.startsWith('profile:');
  const nodes=state.nodes.filter(n=>(!$('#job-target').value||n.id===$('#job-target').value)&&n.grants.includes(t));
  const eligible=nodes.filter(n=>supportsCompute(n,t,mode));
  const available=eligible.filter(n=>n.online&&!n.paused&&n.capabilities.includes(t));
  $('#job-routing').textContent=available.length?`${computeLabel(mode)} disponible en: ${available.map(n=>n.name).join(', ')}.`:eligible.length?'El trabajo esperará a que conecte un equipo compatible.':nodes.some(n=>!n.last_seen)?'Falta la primera conexión del equipo para conocer sus recursos.':nodes.length?`Ningún equipo seleccionado tiene ${computeLabel(mode)} habilitada para esta herramienta. Revisa el agente o elige otro destino.`:'Agrega un equipo para empezar.';
  $('#compute-hint').textContent=mode==='gpu'?'Usa tu GPU NVIDIA local. El programa debe admitir CUDA; su modelo y sus datos deben caber en la VRAM disponible. No se usa Modal.':'Usa el procesador de la máquina elegida. Para CUDA, las GPUs quedan ocultas durante este trabajo.';
}
function openJob(target='',compute='cpu') {
  $('#job-form').reset();$('#job-error').textContent='';
  $('#job-target').innerHTML='<option value="">Automático · según herramienta</option>'+state.nodes.map(n=>`<option value="${esc(n.id)}">${esc(n.name)}${n.online?'':' · sin conexión'}</option>`).join('');
  $('#job-target').value=target;
  updateTools();
  $('#job-compute').value=compute;
  if(compute==='gpu'){
    const nodes=target?state.nodes.filter(n=>n.id===target):state.nodes;
    const t=[...new Set(nodes.flatMap(n=>n.grants))].find(t=>nodes.some(n=>supportsCompute(n,t,'gpu')));
    if(t)$('#job-type').value=t;
    else if(nodes.some(n=>n.grants.includes('python.run')))$('#job-type').value='python.run';
  }
  updatePayload();openDialog($('#job-dialog'));
}
async function refreshDetail() {
  const j=await api('/api/jobs/'+currentJob);
  // Unchanged text keeps the reader's scroll inside the output while it refreshes.
  setText($('#detail-title'),j.title);setText($('#detail-type'),toolLabel(j.type).toUpperCase());
  setHTML($('#detail-meta'),badge(j)+`<span>${esc(j.assigned?name(j.assigned):j.target?name(j.target):'Automático')}</span><span class="compute-tag">${computeLabel(j.compute)}</span><span>${timestamp(j.created)}</span>`);
  setText($('#detail-output'),j.output|| (j.status==='queued'?'Esperando un equipo disponible…':'Todavía no hay salida.'));
  setText($('#detail-result'),j.result?JSON.stringify(j.result,null,2):'—');setText($('#detail-error'),j.error||'');
  setFlag($('#cancel-job'),'hidden',!['queued','running'].includes(j.status));setFlag($('#cancel-job'),'disabled',!!j.cancel_requested);
  setText($('#cancel-job'),j.cancel_requested?'Deteniendo…':j.status==='queued'?'Cancelar trabajo':'Detener trabajo');
}
$('#login-form').addEventListener('submit',async e=>{e.preventDefault();const button=e.submitter;button.disabled=true;$('#login-error').textContent='';try{await api('/api/login',{token:$('#access-key').value});$('#access-key').value='';await enter();}catch(error){$('#login-error').textContent=error.message;}finally{button.disabled=false;}});
const logout=async()=>{try{await api('/api/logout',{});showLogin();}catch(e){toast(e.message);}};
$('#logout').addEventListener('click',logout);
$('#mobile-logout').addEventListener('click',logout);
$('#new-job').addEventListener('click',()=>openJob());$('#test-job').addEventListener('click',()=>openJob());$('#pair-node').addEventListener('click',()=>openNode());
$('#job-target').addEventListener('change',updateTools);$('#job-type').addEventListener('change',updatePayload);$('#job-compute').addEventListener('change',updatePayload);
$('#compute-example').addEventListener('click',()=>{
  $('#job-code').value=$('#job-compute').value==='gpu'?`import os\nimport torch\nif not torch.cuda.is_available():\n    raise RuntimeError("Instala PyTorch con CUDA en este equipo")\ndevice = os.environ["FORGE_DEVICE"]\nx = torch.ones((512, 512), device=device)\ny = x @ x\ntorch.cuda.synchronize()\nprint("GPU:", torch.cuda.get_device_name(0))\nprint("Dispositivo:", y.device)\nprint("Resultado:", y[0, 0].item())`:`import os, platform\nprint("Equipo:", platform.node())\nprint("Recurso:", os.environ["FORGE_COMPUTE"])\nprint("Resultado CPU:", sum(i * i for i in range(100000)))`;
});
$('#job-form').addEventListener('submit',async e=>{
  e.preventDefault();$('#job-error').textContent='';const button=e.submitter;button.disabled=true;
  try{
    const type=$('#job-type').value;if(!type)throw new Error('Primero conecta un equipo.');
    const payload=type==='python.run'?{code:$('#job-code').value}:type.startsWith('profile:')?JSON.parse($('#job-payload').value):{};
    await api('/api/jobs',{title:$('#job-title').value,type,compute:$('#job-compute').value,target:$('#job-target').value||null,timeout:Number($('#job-timeout').value),payload});
    $('#job-dialog').close();setView('jobs');await refresh();toast('Trabajo enviado a la cola.');
  }catch(error){$('#job-error').textContent=error.message;}finally{button.disabled=false;}
});
$('#node-form').addEventListener('submit',async e=>{
  e.preventDefault();$('#node-error').textContent='';const button=e.submitter;button.disabled=true;
  try{
    const profiles=$('#node-profiles').value.split(',').map(x=>x.trim()).filter(Boolean);
    if(profiles.some(x=>!/^[a-zA-Z0-9_.-]{1,60}$/.test(x)))throw new Error('Usa letras, números, guion o punto en los nombres de perfil.');
    const grants=['system.info',...($('#node-python').checked?['python.run']:[]),...profiles.map(x=>'profile:'+x)];
    const r=await api('/api/nodes',{name:$('#node-name').value,kind:$('#node-kind').value,url:$('#node-url').value,grants});
    pairedConfig=r.config;$('#node-dialog').close();$('#paired-title').textContent=r.node.name;$('#paired-command').textContent='python forge_link.py worker --config equipo-'+r.node.id.slice(0,6)+'.json';openDialog($('#paired-dialog'));await refresh();
  }catch(error){$('#node-error').textContent=error.message;}finally{button.disabled=false;}
});
$('#download-config').addEventListener('click',()=>{
  if(!pairedConfig)return;const url=URL.createObjectURL(new Blob([JSON.stringify(pairedConfig,null,2)],{type:'application/json'}));
  const a=document.createElement('a');a.href=url;a.download='equipo-'+pairedConfig.node_id.slice(0,6)+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),2000);
});
$('#paired-dialog').addEventListener('close',()=>{pairedConfig=null;});
$('#detail-dialog').addEventListener('close',()=>{currentJob=null;});
document.querySelectorAll('dialog').forEach(d=>d.addEventListener('close',dialogClosed));
if(window.visualViewport)for(const type of ['resize','scroll'])window.visualViewport.addEventListener(type,updateViewportInsets);
$('#cancel-job').addEventListener('click',async()=>{try{await api('/api/jobs/'+currentJob+'/cancel',{});await refreshDetail();await refresh();}catch(e){toast(e.message);}});
document.addEventListener('click',async e=>{
  const el=e.target.closest('button');if(!el)return;
  try{
    if(el.dataset.view)setView(el.dataset.view);
    if(el.dataset.close)$('#'+el.dataset.close).close();
    if(el.dataset.addKind)openNode(el.dataset.addKind);
    if(el.id==='empty-create')openJob();
    if(el.dataset.compute)openJob(el.dataset.node,el.dataset.compute);
    if(el.dataset.filter){filter=el.dataset.filter;document.querySelectorAll('[data-filter]').forEach(b=>b.classList.toggle('selected',b===el));render();}
    if(el.dataset.pause){await api('/api/nodes/'+el.dataset.pause+'/pause',{paused:el.dataset.paused==='1'});await refresh();}
    if(el.dataset.job){currentJob=el.dataset.job;await refreshDetail();openDialog($('#detail-dialog'));}
  }catch(error){toast(error.message);}
});
enter().catch(()=>showLogin());

$('#enable-reset-push').addEventListener('click',toggleResetPush);
setInterval(()=>{if(!$('#app').hidden)updateResetCountdowns();},1000);
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(()=>{});
