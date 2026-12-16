'use strict';
// Subscription cards for Claude, Codex and Grok, rendered from the real app.js source.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.resolve(__dirname, '../static/app.js'), 'utf8');
function slice(from, to) {
  const start = source.indexOf(from), end = source.indexOf(to, start);
  assert.ok(start >= 0 && end > start, 'source not found: ' + from);
  return source.slice(start, end);
}
const NOW = 1_800_000_000;

function load(clock = NOW) {
  const elements = new Map();
  const element = selector => {
    if (!elements.has(selector)) {
      const el = {writes:0, _html:'', textContent:''};
      Object.defineProperty(el, 'innerHTML', {get() { return this._html; }, set(v) { this.writes++; this._html = v; }});
      elements.set(selector, el);
    }
    return elements.get(selector);
  };
  class FakeDate extends Date { static now() { return clock.now * 1000; } }
  clock = typeof clock === 'number' ? {now:clock} : clock;
  const context = vm.createContext({
    Intl, Number, Math, Set, WeakMap, Date:FakeDate, state:{}, resetSeen:null, toast() {},
    $:element, setTimeout() {}, requestAnimationFrame() {}, window:{},
    document:{addEventListener() {}, querySelectorAll:() => [], querySelector:() => null},
  });
  vm.runInContext(source.split('\n')[2] + '\n' +
    slice('// --- Mobile interaction', '// --- End mobile interaction.') +
    slice('function resetCountdown(', '\nlet resetNoticeState') +
    slice('function renderResetHistory()', '\nfunction renderAgents()') +
    ';this.setState=v=>{state=v};', context);
  return {context, element, clock};
}
const card = (provider, value, clock) => load(clock).context.subscriptionCard(provider, value);
const fresh = (extra = {}) => ({connection:'connected', connection_checked_at:NOW - 30, connection_stale:false,
  windows:[], observed_at:null, checked_at:NOW - 30, status:'unsupported', stale:true,
  source:'Grok · estado de sesión del CLI', ...extra});
const noQuota = html => {
  assert.doesNotMatch(html, /<progress/);
  assert.doesNotMatch(html, /% usado|% disponible|Límite: 100 %|0 %/);
  assert.doesNotMatch(html, /data-reset-at|Se restablece|Semanal|5 horas/);
};

test('three providers render in order without being confused', () => {
  const {context, element} = load();
  context.setState({subscriptions:{
    claude:{status:'ok', stale:false, observed_at:NOW - 10, windows:[{id:'five_hour', label:'5 horas', used_percent:20, resets_at:NOW + 600}], source:'Claude · suscripción'},
    codex:{status:'ok', stale:false, observed_at:NOW - 10, windows:[{id:'primary', label:'5 horas', used_percent:40, resets_at:NOW + 900}], source:'Codex · cuenta de ChatGPT'},
    grok:fresh()}});
  context.renderSubscriptions();
  for (const target of ['#subscription-cards', '#agent-subscriptions']) {
    const html = element(target).innerHTML;
    assert.deepEqual([...html.matchAll(/data-provider="([^"]+)"/g)].map(m => m[1]), ['claude', 'codex', 'grok']);
    assert.deepEqual([...html.matchAll(/<h2>([A-Za-z]+)/g)].map(m => m[1]), ['Claude', 'Codex', 'Grok']);
    const grok = html.slice(html.indexOf('data-provider="grok"'));
    assert.doesNotMatch(grok, /Codex|ChatGPT|Claude/);
    assert.match(grok, /Grok · estado de sesión del CLI/);
  }
});

test('connected Grok without reported quota shows connection and unknown quota, never 0 %', () => {
  const html = card('grok', fresh());
  assert.match(html, /usage-status ">Conectado</);
  assert.match(html, /usage-connection connected">Sesión conectada · comprobada /);
  assert.match(html, /Cuota no informada/);
  assert.match(html, /Cuota sin lectura/);
  assert.doesNotMatch(html, /Leído /, 'a session check is not a quota reading');
  noQuota(html);
});

test('Grok unknown, signed out and old session states are explicit', () => {
  for (const value of [undefined, {}, {connection:'unknown', connection_stale:true}]) {
    const html = card('grok', value);
    assert.match(html, /Sesión sin comprobar/);
    assert.match(html, /Sin datos de sesión ni de cuota/);
    assert.match(html, />Sin datos</);
    noQuota(html);
  }
  const failed = card('grok', {connection:'unknown', connection_checked_at:NOW, connection_stale:false});
  assert.match(failed, /No se pudo comprobar la sesión · comprobada/);
  const out = card('grok', fresh({connection:'auth_required'}));
  assert.match(out, />Sin sesión</);
  assert.match(out, /usage-connection signed-out">Sin sesión iniciada/);
  assert.match(out, /Inicia sesión en Grok/);
  noQuota(out);
  const old = card('grok', fresh({connection_stale:true}));
  assert.match(old, /Sesión conectada en la última comprobación/);
  assert.doesNotMatch(old, />Conectado</, 'an old check is not presented as current');
  noQuota(old);
});

test('authentic Grok windows render with their own reset; plan is never invented', () => {
  const html = card('grok', fresh({status:'ok', stale:false, observed_at:NOW - 5,
    windows:[{id:'primary', label:'5 horas', used_percent:12.5, resets_at:NOW + 3600}]}));
  assert.match(html, /<progress class="usage-progress" max="100" value="12.5"/);
  assert.match(html, /12\.5 % usado/);
  assert.match(html, /87\.5 % disponible/);
  assert.match(html, new RegExp('data-reset-at="' + (NOW + 3600) + '"'));
  assert.match(html, /Sesión conectada/);
  assert.match(html, /Leído /);
  assert.doesNotMatch(html, /subscription-plan/);
  const signedOut = card('grok', fresh({connection:'auth_required', status:'ok', stale:true, observed_at:NOW - 5000,
    windows:[{id:'primary', label:'5 horas', used_percent:12.5, resets_at:null}]}));
  assert.match(signedOut, /Vuelve a iniciar sesión en Grok/);
  assert.match(signedOut, /Lectura anterior/);
});

test('Claude and Codex keep their quota cards and have no session line', () => {
  const codex = card('codex', {status:'ok', stale:false, observed_at:NOW - 5, plan:'plus',
    windows:[{id:'primary', label:'5 horas', used_percent:0, resets_at:NOW + 60}], source:'Codex · cuenta de ChatGPT'});
  assert.match(codex, /0 % usado/, 'a reported 0 % is kept');
  assert.match(codex, /100 % disponible/);
  assert.match(codex, />Actualizado</);
  assert.doesNotMatch(codex, /usage-connection|Grok/);
  const claude = card('claude', undefined);
  assert.match(claude, /Todavía no hay una lectura de esta suscripción/);
  assert.match(claude, />Sin datos</);
  assert.doesNotMatch(claude, /usage-connection|<progress|% usado/);
  assert.match(card('claude', {status:'auth_required', windows:[]}), /necesita autenticarse/);
});

test('provider text is escaped', () => {
  const html = card('grok', fresh({source:'<img src=x onerror=alert(1)>', plan:'<b>x</b>'}));
  assert.doesNotMatch(html, /<img|<b>/);
  assert.match(html, /&lt;img/);
});

test('refreshes with unchanged data do not rewrite cards while countdowns tick', () => {
  const clock = {now:NOW};
  const {context, element} = load(clock);
  const value = {subscriptions:{codex:{status:'ok', stale:false, observed_at:NOW - 5,
    windows:[{id:'primary', label:'5 horas', used_percent:30, resets_at:NOW + 7200}]}, grok:fresh()}};
  context.setState(value);
  context.renderSubscriptions();
  const writes = element('#subscription-cards').writes;
  for (const step of [3, 6, 9]) { clock.now = NOW + step; context.renderSubscriptions(); }
  assert.equal(element('#subscription-cards').writes, writes, 'same data must not replace the DOM');
  assert.equal(element('#agent-subscriptions').writes, 1);
  value.subscriptions.codex.windows[0].used_percent = 31;
  context.renderSubscriptions();
  assert.equal(element('#subscription-cards').writes, writes + 1);
});

test('reset history and toasts name each provider', () => {
  const {context, element} = load();
  context.setState({subscription_resets:[
    {id:'a', provider:'grok', window_id:'primary', confirmed_at:NOW},
    {id:'b', provider:'codex', window_id:'secondary', confirmed_at:NOW},
    {id:'c', provider:'other', window_id:'x', confirmed_at:NOW}]});
  context.renderResetHistory();
  const html = element('#subscription-reset-history').innerHTML;
  assert.match(html, /Grok · ventana principal restablecida/);
  assert.match(html, /Codex · ventana secundaria restablecida/);
  assert.match(html, /Proveedor · Cuota restablecida/);
});
