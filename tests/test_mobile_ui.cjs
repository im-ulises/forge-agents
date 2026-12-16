'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.resolve(__dirname, '../static/index.html'), 'utf8');
const css = fs.readFileSync(path.resolve(__dirname, '../static/style.css'), 'utf8');
const js = fs.readFileSync(path.resolve(__dirname, '../static/app.js'), 'utf8');

test('iPhone navigation has exactly three primary destinations', () => {
  const nav = html.match(/<nav class="mobile-tabbar"[^>]*>([\s\S]*?)<\/nav>/);
  assert.ok(nav, 'mobile navigation missing');
  assert.deepEqual([...nav[1].matchAll(/data-view="([^"]+)"/g)].map(m => m[1]), ['jobs','agents','nodes']);
  assert.match(html, /id="mobile-settings"[^>]*data-view="setup"/);
  assert.match(html, /id="mobile-back"[^>]*data-view="nodes"/);
});

test('mobile summary and connectivity use real render state, not demo numbers', () => {
  for (const id of ['mobile-running','mobile-online','mobile-overview-note','mobile-connection-status']) {
    assert.match(html, new RegExp('id="'+id+'"'));
    assert.match(js, new RegExp("'#"+id+"'"));
  }
  assert.match(js, /state\.jobs\.filter\(j=>\['running','queued'\]/);
  assert.match(js, /state\.nodes\.filter\(n=>n\.online\)/);
});

test('new job action uses a vector icon and keeps its accessible name', () => {
  const btn = html.match(/<button[^>]*id="new-job"[^>]*>([\s\S]*?)<\/button>/);
  assert.ok(btn, 'new job button missing');
  assert.match(btn[0], /aria-label="Crear un nuevo trabajo"/);
  assert.match(btn[1], /^Nuevo trabajo\s*<svg[^>]*aria-hidden="true"[^>]*>\s*<path d="[^"]+"\/>\s*<\/svg>$/);
  assert.ok(!btn[1].includes('＋'), 'full-width plus glyph must not be used');
});

test('mobile layout removes redundant home hardware cards but preserves full equipment view', () => {
  assert.match(css, /#jobs-view #node-cards\s*\{display:none\}/);
  assert.match(html, /id="nodes-view"/);
  assert.match(html, /id="nodes-detail"/);
  assert.match(css, /env\(safe-area-inset-bottom\)/);
  assert.match(html, /viewport-fit=cover/);
});

test('navigation switches views, active tab state, settings back affordance', () => {
  const start = js.indexOf('function setView(view) {');
  const end = js.indexOf("\nwindow.matchMedia(", start);
  assert.ok(start >= 0 && end > start, 'setView source not found');
  const elements = new Map();
  const fakeElement = () => ({
    hidden:false,textContent:'',
    attrs:{}, classes:new Set(),
    classList:{toggle(name, flag){this._el.classes[flag?'add':'delete'](name)}},
    setAttribute(name,value){this.attrs[name]=value},
    removeAttribute(name){delete this.attrs[name]}
  });
  function element(selector) {
    if(!elements.has(selector)){
      const el=fakeElement();
      el.classList._el=el;
      elements.set(selector,el);
    }
    return elements.get(selector);
  }
  const buttons=['jobs','agents','nodes'].map(view=>{
    const el=element('nav-'+view);
    el.dataset=view==='agents'?{view,also:'subscriptions'}:{view};
    return el;
  });
  const context=vm.createContext({
    currentView:'jobs',
    document:{body:{dataset:{}},querySelectorAll:()=>buttons},
    $:element,
    window:{matchMedia:()=>({matches:true})}
  });
  vm.runInContext(js.slice(start,end),context);
  vm.runInContext("setView('agents')",context);
  assert.equal(context.document.body.dataset.view,'agents');
  assert.equal(element('#agents-view').hidden,false);
  assert.equal(element('#jobs-view').hidden,true);
  assert.equal(buttons[1].attrs['aria-current'],'page');
  assert.equal(buttons[0].attrs['aria-current'],undefined);
  assert.equal(element('#page-title').textContent,'Misiones');
  vm.runInContext("setView('subscriptions')",context);
  assert.equal(context.document.body.dataset.view,'subscriptions');
  assert.equal(element('#subscriptions-view').hidden,false);
  assert.equal(element('#agents-view').hidden,true);
  assert.equal(buttons[1].attrs['aria-current'],'page', 'Misiones stays current for subscriptions');
  assert.equal(element('#page-title').textContent,'Suscripciones');
  assert.equal(element('#mobile-back').hidden,true);
  assert.equal(element('#mobile-settings').hidden,false);
  vm.runInContext("setView('bogus')",context);
  assert.equal(context.document.body.dataset.view,'subscriptions');
  vm.runInContext("setView('setup')",context);
  assert.equal(element('#mobile-back').hidden,false);
  assert.equal(element('#mobile-settings').hidden,true);
  vm.runInContext("setView('nodes')",context);
  assert.equal(element('#mobile-back').hidden,true);
  assert.equal(element('#mobile-settings').hidden,false);
});

test('mission state is not repeated as the mission title', () => {
  assert.match(js, /esc\(m\.title\|\|m\.mission_id\)/);
  assert.match(js, /job-\$\{esc\(j\.status\)\}/);
});

// CI runs a fixed list of Node test files and .github is outside this change, so the
// Grok card and iPhone interaction suites are also loaded from here.
require('./test_grok_subscriptions.cjs');
require('./test_mobile_interaction.cjs');
