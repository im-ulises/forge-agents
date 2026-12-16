'use strict';
// Installed-iPhone behavior: refreshes, scroll, dialogs/keyboard and zoom.
// Simulated here; real WebKit and a physical installed app must still be checked.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const read = name => fs.readFileSync(path.resolve(__dirname, '../static', name), 'utf8');
const js = read('app.js'), css = read('style.css'), html = read('index.html');
const block = js.slice(js.indexOf('// --- Mobile interaction'), js.indexOf('// --- End mobile interaction.'));
const gestures = js.slice(js.indexOf('// --- Installed app gestures'), js.indexOf('// --- End installed app gestures.'));

function load({mobile = true} = {}) {
  const listeners = [], timers = [], frames = [], scrolls = [], styles = new Map();
  const env = {now:1000, openDialogs:0, renders:0, view:'jobs'};
  const viewport = {scale:1, height:800, offsetTop:0};
  const window = {innerHeight:800, scrollX:0, scrollY:0, visualViewport:viewport,
    matchMedia:() => ({matches:mobile}),
    scrollTo(x, y) { scrolls.push([x, y]); this.scrollX = x; this.scrollY = y; }};
  const context = vm.createContext({
    window, WeakMap, Math,
    Date:{now:() => env.now},
    setTimeout:(fn, ms) => { timers.push({fn, ms}); return timers.length; },
    requestAnimationFrame:fn => frames.push(fn),
    render:() => { env.renders++; },
    document:{
      addEventListener:(type, fn, options) => listeners.push({type, fn, options}),
      querySelector:selector => selector === 'dialog[open]' && env.openDialogs ? {} : null,
      documentElement:{style:{setProperty:(k, v) => styles.set(k, v), removeProperty:k => styles.delete(k)}},
    },
  });
  Object.defineProperty(context, 'currentView', {get:() => env.view});
  vm.runInContext(block, context);
  const fire = (type, event = {}) => listeners.filter(l => l.type === type).forEach(l => l.fn(event));
  const runTimers = () => { const due = timers.splice(0); due.forEach(t => t.fn()); return due.length; };
  const runFrames = () => frames.splice(0).forEach(fn => fn());
  return {context, env, window, viewport, listeners, fire, runTimers, runFrames, scrolls, styles};
}

test('identical markup is not written again; changes are', () => {
  const {context} = load();
  let writes = 0, value = '';
  const el = {get innerHTML() { return value; }, set innerHTML(v) { writes++; value = v; }};
  assert.equal(context.setHTML(el, '<p>a</p>'), true);
  assert.equal(context.setHTML(el, '<p>a</p>'), false);
  assert.equal(writes, 1);
  assert.equal(context.setHTML(el, '<p>b</p>'), true);
  assert.equal(writes, 2);
  let text = 'x', textWrites = 0;
  const node = {get textContent() { return text; }, set textContent(v) { textWrites++; text = v; }};
  context.setText(node, 'x'); context.setText(node, 'y');
  assert.equal(textWrites, 1);
});

test('the 3 s refresh waits while a finger or momentum is scrolling, then renders once', () => {
  const t = load();
  t.context.scheduleRender();
  assert.equal(t.env.renders, 1, 'idle page renders immediately');
  t.fire('touchstart');
  t.context.scheduleRender(); t.context.scheduleRender();
  assert.equal(t.env.renders, 1, 'no DOM replacement under the finger');
  t.env.now += 250; t.runTimers();
  assert.equal(t.env.renders, 1);
  t.fire('touchend', {touches:[]});
  t.fire('scroll'); // momentum after lifting the finger
  t.env.now += 250; t.runTimers();
  assert.equal(t.env.renders, 1, 'still settling');
  t.env.now += 700; t.runTimers();
  assert.equal(t.env.renders, 2, 'one render with the latest state');
  assert.equal(t.runTimers(), 0, 'no timer left behind');
});

test('a plain tap does not delay the refresh; a stuck touch cannot block it forever', () => {
  const t = load();
  t.fire('touchstart'); t.fire('touchend', {touches:[]});
  t.context.scheduleRender();
  assert.equal(t.env.renders, 1);
  t.fire('touchstart');
  t.context.scheduleRender();
  t.env.now += 16000; t.runTimers();
  assert.equal(t.env.renders, 2, 'touchend lost by the browser: render resumes');
  // A second finger still on screen keeps the touch active.
  const u = load();
  u.fire('touchstart'); u.fire('touchend', {touches:[{}]});
  u.context.scheduleRender();
  assert.equal(u.env.renders, 0);
});

test('scroll observers are passive; only submits and installed-app pinch gestures are cancelled', () => {
  const t = load();
  assert.deepEqual(t.listeners.map(l => l.type).sort(), ['scroll', 'touchcancel', 'touchend', 'touchstart']);
  for (const l of t.listeners) assert.equal(l.options.passive, true, l.type);
  // Vertical scrolling is never cancelled from JS: no touchmove or wheel listener anywhere.
  assert.doesNotMatch(js, /addEventListener\(\s*['"](touchmove|wheel|mousewheel|touchstart)['"][^)]*passive:\s*false/);
  assert.doesNotMatch(js, /['"](touchmove|wheel|mousewheel)['"]/);
  // preventDefault: the three form submissions plus the installed-app gesture handler.
  const calls = [...js.matchAll(/preventDefault\(\)/g)].length;
  const submits = [...js.matchAll(/addEventListener\('submit',async e=>\{\s*e\.preventDefault\(\);/g)].length;
  assert.equal(submits, 3);
  assert.equal([...gestures.matchAll(/preventDefault\(\)/g)].length, 1);
  assert.equal(calls, submits + 1);
});

test('an open sheet follows the keyboard; zoomed or closed states keep native behavior', () => {
  const t = load();
  t.context.updateViewportInsets();
  assert.equal(t.styles.size, 0, 'no dialog: nothing set');
  t.env.openDialogs = 1;
  t.viewport.height = 460; t.viewport.offsetTop = 40; // keyboard 300px, page panned 40px
  t.context.updateViewportInsets();
  assert.equal(t.styles.get('--keyboard-inset'), '300px');
  assert.equal(t.styles.get('--visual-height'), '460px');
  t.viewport.scale = 2; t.viewport.height = 400; t.viewport.offsetTop = 0; // pinch-zoom
  t.context.updateViewportInsets();
  assert.equal(t.styles.size, 0, 'a pinch-zoomed page is not repositioned');
  t.viewport.scale = 1; t.viewport.height = 800;
  t.context.updateViewportInsets();
  assert.equal(t.styles.get('--keyboard-inset'), '0px');
  t.env.openDialogs = 0;
  t.context.dialogClosed();
  assert.equal(t.styles.size, 0, 'closing the sheet clears its keyboard offsets');
});

test('closing dialogs returns to the reading position on mobile', () => {
  const t = load();
  const dialog = {showModal() { t.env.openDialogs++; }};
  t.window.scrollY = 640;
  t.context.openDialog(dialog);
  t.window.scrollY = 0; // keyboard / focus restoration moved the page
  t.context.openDialog(dialog); // a second sheet (job → detail) keeps the first position
  t.env.openDialogs = 1; t.context.dialogClosed();
  t.runFrames();
  assert.deepEqual(t.scrolls, [], 'a sheet is still open');
  t.env.openDialogs = 0; t.context.dialogClosed(); t.runFrames();
  assert.deepEqual(t.scrolls, [[0, 640]]);
  // Unchanged position: no scroll call at all.
  t.context.openDialog(dialog); t.env.openDialogs = 0; t.context.dialogClosed(); t.runFrames();
  assert.equal(t.scrolls.length, 1);
  // Action navigated to another view (e.g. job sent → Inicio): do not force the old offset.
  t.window.scrollY = 300; t.context.openDialog(dialog); t.window.scrollY = 0; t.env.view = 'agents';
  t.env.openDialogs = 0; t.context.dialogClosed(); t.runFrames();
  assert.equal(t.scrolls.length, 1);
});

test('desktop dialogs keep the existing free scrolling', () => {
  const t = load({mobile:false});
  t.window.scrollY = 500;
  t.context.openDialog({showModal() { t.env.openDialogs++; }});
  t.window.scrollY = 900;
  t.env.openDialogs = 0; t.context.dialogClosed(); t.runFrames();
  assert.deepEqual(t.scrolls, []);
});

test('the refresh path and every dialog use the scroll-safe helpers', () => {
  const refresh = js.slice(js.indexOf('async function refresh()'), js.indexOf('async function enter()'));
  assert.match(refresh, /scheduleRender\(\)/);
  assert.doesNotMatch(refresh, /\brender\(\)/);
  assert.doesNotMatch(js.replace(/dialog\.showModal\(\)/, ''), /showModal\(/, 'all dialogs open through openDialog');
  for (const id of ['job-dialog', 'node-dialog', 'paired-dialog', 'detail-dialog']) assert.match(js, new RegExp("openDialog\\(\\$\\('#" + id + "'\\)\\)"));
  assert.match(js, /querySelectorAll\('dialog'\)\.forEach\(d=>d\.addEventListener\('close',dialogClosed\)\)/);
  for (const name of ['render', 'renderAgents', 'renderSubscriptions', 'renderResetHistory', 'refreshDetail']) {
    const start = js.search(new RegExp('(async )?function ' + name + '\\('));
    const body = js.slice(start, js.indexOf('\n}', start));
    assert.doesNotMatch(body, /\.innerHTML\s*=/, name + ' rewrites DOM on every refresh');
  }
});

function mediaBlocks(text) {
  const blocks = [];
  for (const match of text.matchAll(/@media\s*([^{]+)\{/g)) {
    let depth = 1, i = match.index + match[0].length;
    for (; depth && i < text.length; i++) depth += text[i] === '{' ? 1 : text[i] === '}' ? -1 : 0;
    blocks.push({query:match[1].trim(), body:text.slice(match.index + match[0].length, i - 1), index:match.index, end:i});
  }
  return blocks;
}

test('form controls are 16px on phones and touch screens so focus does not autozoom', () => {
  const rule = mediaBlocks(css).find(b => /pointer:coarse/.test(b.query) && /max-width:760px/.test(b.query));
  assert.ok(rule, 'anti-autozoom rule missing');
  assert.match(rule.body, /input:not\(\[type=checkbox\]\):not\(\[type=radio\]\),select,textarea\{font-size:16px\}/);
  // Every smaller font-size for controls is declared earlier, so the 16px rule wins.
  for (const m of css.matchAll(/([^{}]*\b(?:input|select|textarea)\b[^{}]*)\{[^}]*font-size:(\d+(?:\.\d+)?)px/g))
    if (Number(m[2]) < 16) assert.ok(m.index < rule.index, m[1].trim() + ' declared after the 16px rule');
  assert.match(html, /id="access-key"/, 'login key input is covered by the global rule');
});

test('page lock exists only while a mobile sheet is open; no sideways scroll', () => {
  const locks = [...css.matchAll(/html:has\(dialog\[open\]\)\{overflow:hidden\}/g)];
  assert.equal(locks.length, 1);
  const owner = mediaBlocks(css).filter(b => b.body.includes('html:has(dialog[open])'));
  assert.equal(owner.length, 1);
  assert.equal(owner[0].query, '(max-width:760px)');
  assert.match(owner[0].body, /\.app-shell,\.login-shell\{overflow-x:clip\}/);
  // hidden would make these scroll containers and break the sticky top bar; clip does not.
  assert.doesNotMatch(css, /(?:^|[},\s])(?:html|body|\.app-shell|main)\s*\{[^}]*overflow(?:-x)?:\s*hidden/);
  assert.match(owner[0].body, /\.form-grid\{grid-template-columns:minmax\(0,1fr\)\}/);
  const sheet = css.match(/ {2}dialog \{[\s\S]*?\n {2}\}/)[0];
  assert.match(sheet, /inset:auto 0 var\(--keyboard-inset,0px\)/);
  assert.match(sheet, /max-height:calc\(var\(--visual-height,100dvh\)/);
  assert.match(sheet, /overflow-x:hidden;overflow-y:auto;overscroll-behavior:contain/);
});

test('bottom bar and content respect the home indicator safe area', () => {
  const bar = css.match(/\.mobile-tabbar \{[\s\S]*?\}/)[0];
  assert.match(bar, /height:calc\(67px \+ env\(safe-area-inset-bottom\)\)/);
  assert.match(bar, /padding:[^;]*env\(safe-area-inset-bottom\)/);
  assert.match(css, /\.app-shell \{padding-bottom:calc\(78px \+ env\(safe-area-inset-bottom\)\);\}/);
  assert.match(html, /viewport-fit=cover/);
});

test('service worker still caches no shell or authenticated data', () => {
  const sw = read('sw.js');
  assert.doesNotMatch(sw, /caches\.|addEventListener\('fetch'/);
});

// --- Installed app (home screen) vs Safari tab / desktop: the owner chose no page zoom
// and no sideways pan in the installed app only. Simulated; not a physical iPhone check.
const SERVED_VIEWPORT = html.match(/<meta name="viewport" content="([^"]+)"/)[1];
function gestureEnv({standalone, displayMode = 'browser', pointer = 'coarse'} = {}) {
  const listeners = [], classes = new Set(), meta = {content:SERVED_VIEWPORT};
  const win = {navigator:standalone === undefined ? {} : {standalone},
    matchMedia:query => ({matches:query === '(display-mode: ' + displayMode + ')' || query === '(pointer: ' + pointer + ')'})};
  const doc = {documentElement:{classList:{add:c => classes.add(c)}},
    querySelector:selector => selector === 'meta[name="viewport"]' ? meta : null,
    addEventListener:(type, fn, options) => listeners.push({type, fn, options})};
  const context = vm.createContext({window:win, document:doc});
  vm.runInContext(gestures, context); // runs lockInstalledZoom() exactly as app.js does on load
  return {context, win, doc, meta, listeners, classes};
}

test('Safari tabs and desktop keep zoom: served viewport and page untouched', () => {
  assert.match(SERVED_VIEWPORT, /width=device-width/);
  assert.match(SERVED_VIEWPORT, /viewport-fit=cover/);
  assert.doesNotMatch(SERVED_VIEWPORT, /user-scalable|maximum-scale|minimum-scale/, 'what Safari gets');
  for (const env of [{standalone:false}, {standalone:undefined, pointer:'fine'},
    {displayMode:'standalone', pointer:'fine'}, {displayMode:'minimal-ui'}, {displayMode:'browser'}]) {
    const t = gestureEnv(env);
    assert.equal(t.context.installedTouchApp(t.win), false, JSON.stringify(env));
    assert.equal(t.meta.content, SERVED_VIEWPORT, 'viewport unchanged ' + JSON.stringify(env));
    assert.equal(t.classes.size, 0);
    assert.deepEqual(t.listeners, [], 'no gesture handler outside the installed app');
  }
});

test('installed iPhone app locks page scale and cancels only pinch/rotate gestures', () => {
  for (const env of [{standalone:true}, {standalone:true, pointer:'fine'},
    {displayMode:'standalone'}, {displayMode:'fullscreen'}]) {
    const t = gestureEnv(env);
    assert.equal(t.context.installedTouchApp(t.win), true, JSON.stringify(env));
    assert.deepEqual([...t.classes], ['installed-app']);
    const parts = t.meta.content.split(',').map(x => x.trim());
    for (const kept of SERVED_VIEWPORT.split(',').map(x => x.trim())) assert.ok(parts.includes(kept), kept + ' kept');
    for (const lock of ['minimum-scale=1', 'maximum-scale=1', 'user-scalable=no']) assert.ok(parts.includes(lock), lock);
    assert.deepEqual(t.listeners.map(l => l.type), ['gesturestart', 'gesturechange']);
    for (const l of t.listeners) {
      assert.equal(l.options.passive, false, 'must be able to cancel ' + l.type);
      let cancelled = 0;
      l.fn({cancelable:true, preventDefault:() => cancelled++});
      assert.equal(cancelled, 1, l.type + ' cancelled');
    }
    // Running it again (e.g. a re-injected script) does not stack viewport locks.
    t.context.lockInstalledZoom(t.win, t.doc);
    assert.equal(t.meta.content.split('user-scalable').length, 2);
  }
});

// Minimal Pointer Events touch-action model (https://www.w3.org/TR/pointerevents3/):
// allowed behaviors are intersected along the element chain.
const BEHAVIORS = ['pan-x', 'pan-y', 'pinch-zoom', 'double-tap-zoom'];
function behaviors(value) {
  const v = value.trim().split(/\s+/);
  if (v[0] === 'auto') return new Set(BEHAVIORS);
  if (v[0] === 'none') return new Set();
  if (v[0] === 'manipulation') return new Set(['pan-x', 'pan-y', 'pinch-zoom']);
  for (const token of v) assert.ok(['pan-x', 'pan-y', 'pinch-zoom'].includes(token), 'unmodelled touch-action ' + value);
  return new Set(v);
}
// Comments blanked out (same offsets) so they are never read as selectors.
const cssCode = css.replace(/\/\*[\s\S]*?\*\//g, c => ' '.repeat(c.length));
const inMedia = index => mediaBlocks(cssCode).find(b => index > b.index && index < b.end);
const touchRules = (() => {
  const rules = [];
  for (const m of cssCode.matchAll(/([^{}]+)\{([^{}]*?touch-action:([^;}]+)[^{}]*)\}/g)) {
    const owner = inMedia(m.index);
    const width = owner && owner.query.match(/^\(max-width:(\d+)px\)$/);
    assert.ok(!owner || width, 'unmodelled media for touch-action: ' + (owner && owner.query));
    for (const selector of m[1].split(',').map(x => x.trim()))
      rules.push({selector, value:m[3], maxWidth:width ? Number(width[1]) : Infinity, order:rules.length});
  }
  return rules;
})();
function touchAction(tag, {installed, width}) {
  let best = null;
  for (const rule of touchRules) {
    if (width > rule.maxWidth) continue;
    let specificity;
    if (rule.selector === 'html.installed-app') { if (!installed || tag !== 'html') continue; specificity = 11; }
    else if (rule.selector === 'html.installed-app *') { if (!installed || tag === 'html') continue; specificity = 11; }
    else if (/^[a-z]+$/.test(rule.selector)) { if (tag !== rule.selector) continue; specificity = 1; }
    else assert.fail('unmodelled touch-action selector ' + rule.selector);
    if (!best || specificity >= best.specificity) best = {specificity, value:rule.value};
  }
  return behaviors(best ? best.value : 'auto');
}
const CHAINS = {
  page:['html', 'body', 'div', 'main', 'div', 'button'],
  tabbar:['html', 'body', 'nav', 'button'],
  login:['html', 'body', 'div', 'form', 'input'],
  'long form sheet':['html', 'body', 'dialog', 'form', 'div', 'div', 'select'],
  'sheet textarea':['html', 'body', 'dialog', 'form', 'div', 'textarea'],
  'job output':['html', 'body', 'dialog', 'pre'],
};
function effective(chain, options) {
  return chain.map(tag => touchAction(tag, options)).reduce((a, b) => new Set([...a].filter(x => b.has(x))));
}

test('installed app: every element pans vertically only, portrait and landscape', () => {
  for (const width of [390, 932]) for (const [name, chain] of Object.entries(CHAINS)) {
    // Every sub-chain (any scroll container up to the target) allows vertical panning only.
    for (let i = 0; i < chain.length; i++)
      assert.deepEqual([...effective(chain.slice(i), {installed:true, width})], ['pan-y'], name + ' @' + width);
  }
});

test('Safari tabs and desktop keep pinch-zoom and normal panning', () => {
  for (const [name, chain] of Object.entries(CHAINS)) {
    const phone = effective(chain, {installed:false, width:390});
    for (const b of ['pan-x', 'pan-y', 'pinch-zoom']) assert.ok(phone.has(b), name + ' phone ' + b);
    assert.deepEqual([...effective(chain, {installed:false, width:1280})].sort(), [...BEHAVIORS].sort(), name + ' desktop');
  }
  assert.doesNotMatch(css, /touch-action:\s*none/);
});

test('installed app clips sideways overflow but keeps vertical scrolling', () => {
  // The landscape dialog fit (min-width:761px) is checked in its own test below.
  const installedRules = [...cssCode.matchAll(/([^{}]*html\.installed-app[^{}]*)\{([^}]*)\}/g)]
    .filter(r => !inMedia(r.index));
  assert.equal(installedRules.length, 2);
  for (const rule of installedRules) {
    assert.doesNotMatch(rule[2], /overflow(-y)?:\s*(hidden|clip)|position:\s*fixed|height:\s*100/, 'no vertical lock');
  }
  const clip = installedRules.find(r => /overflow-x:clip/.test(r[2]));
  assert.ok(clip, 'sideways overflow clipped');
  for (const target of ['html.installed-app', 'html.installed-app .app-shell', 'html.installed-app .login-shell'])
    assert.ok(clip[1].split(',').map(x => x.trim()).includes(target), target);
  assert.match(css, /dialog h2,dialog p\{overflow-wrap:anywhere\}/, 'long titles/hints wrap inside sheets');
});

test('sheet with a long form stays inside the keyboard-reduced viewport', () => {
  const sheet = css.match(/ {2}dialog \{[\s\S]*?\n {2}\}/)[0];
  assert.match(sheet, /max-height:calc\(var\(--visual-height,100dvh\) - 18px - env\(safe-area-inset-top\)\)/);
  assert.match(sheet, /overflow-y:auto/, 'the long form scrolls inside the sheet');
  for (const innerHeight of [667, 844, 932]) for (const keyboard of [0, 260, 336]) for (const share of [0, .5, 1]) {
    for (const safeTop of [0, 47]) {
      const t = load();
      t.window.innerHeight = innerHeight; t.env.openDialogs = 1;
      // iOS shrinks the visual viewport by the keyboard and may pan it down by up to that height.
      t.viewport.height = innerHeight - keyboard; t.viewport.offsetTop = Math.round(keyboard * share);
      t.context.updateViewportInsets();
      const inset = parseFloat(t.styles.get('--keyboard-inset')), visible = parseFloat(t.styles.get('--visual-height'));
      const maxHeight = visible - 18 - safeTop, bottom = innerHeight - inset, top = bottom - maxHeight;
      const label = [innerHeight, keyboard, share, safeTop].join('/');
      assert.ok(bottom <= t.viewport.offsetTop + t.viewport.height, 'submit button not under the keyboard ' + label);
      assert.ok(top >= t.viewport.offsetTop + safeTop, 'sheet top visible ' + label);
      assert.ok(maxHeight > 0, label);
    }
  }
});

// Landscape regression (Codex Chromium repro: 844x390, visual viewport 195 high, layout
// still 390): above 760px the dialog kept the desktop 90vh box and its submit sat under
// the keyboard. Geometry model of the CSS rule; not a physical iPhone check.
const landscapeFit = (() => {
  const owner = mediaBlocks(cssCode).filter(b => /html\.installed-app dialog/.test(b.body));
  assert.equal(owner.length, 1, 'one installed-app dialog fit');
  return owner[0];
})();
function cssLength(expr, vars) {
  let s = expr.replace(/var\((--[\w-]+),([^()]+)\)/g, (_, name, fallback) => name in vars ? vars[name] : fallback)
    .replace(/env\(safe-area-inset-top\)/g, vars.safeTop + 'px')
    .replace(/(\d+(?:\.\d+)?)(?:%|dvh)/g, (_, n) => n / 100 * vars.layout + 'px');
  s = s.replace(/^calc\((.*)\)$/, '$1').replace(/px/g, '');
  assert.match(s, /^[\d.\s+-]+$/, 'unmodelled length ' + expr);
  return Function('return (' + s + ')')();
}

test('installed landscape dialog stays above the keyboard; normal browser untouched', () => {
  assert.equal(landscapeFit.query, '(min-width:761px)', 'complements the ≤760px sheet');
  const rules = [...landscapeFit.body.matchAll(/([^{}]+)\{([^}]*)\}/g)];
  for (const [, selector] of rules) assert.match(selector.trim(), /^html\.installed-app /, 'installed app only');
  const body = rules.map(r => r[2]).join(';');
  const [, insetTop, insetBottom] = body.match(/inset:(calc\([^;]*\)) 0 (var\([^;]*\))/);
  const maxHeight = body.match(/max-height:([^;]+)/)[1];
  assert.doesNotMatch(body, /overflow(-y)?:\s*(hidden|clip)|display:\s*none|height:\s*\d/, 'nothing hidden or cut');
  // Base dialog: centered (UA margin:auto, no author margin) and scrolls vertically.
  assert.match(css, /(?:^|\})dialog\{[^}]*overflow-y:auto/);
  assert.doesNotMatch(cssCode.replace(landscapeFit.body, ''), /(?:^|[}\s,])dialog\s*\{[^}]*margin:(?!0;)/);
  const LONG_FORM = 900; // Nuevo trabajo with code field: taller than any visible area here
  for (const [width, layout] of [[844, 390], [932, 430], [1180, 820]]) {
    assert.ok(width > 760, 'the portrait sheet rule does not apply');
    for (const visible of [layout, Math.round(layout / 2), layout - 160]) for (const share of [0, .5, 1]) {
      for (const safeTop of [0, 24]) {
        const t = load({mobile:false});
        t.window.innerHeight = layout; t.env.openDialogs = 1;
        t.viewport.height = visible; t.viewport.offsetTop = Math.round((layout - visible) * share);
        t.context.updateViewportInsets();
        const vars = {...Object.fromEntries(t.styles), layout, safeTop};
        const top = cssLength(insetTop, vars), bottom = layout - cssLength(insetBottom, vars);
        const h = Math.min(LONG_FORM, cssLength(maxHeight, vars));
        const y = top + (bottom - top - h) / 2; // margin:auto centers within the insets
        const label = [width, layout, visible, share, safeTop].join('/');
        assert.ok(h > 100, 'usable height ' + label);
        assert.ok(y >= t.viewport.offsetTop + safeTop, 'close button visible ' + label);
        assert.ok(y + h <= t.viewport.offsetTop + visible, 'submit above the keyboard ' + label);
      }
    }
  }
  // The exact repro: dialog y 9, bottom 186 inside the 195px visible area (was 370.5).
  const t = load({mobile:false});
  t.window.innerHeight = 390; t.env.openDialogs = 1; t.viewport.height = 195; t.viewport.offsetTop = 0;
  t.context.updateViewportInsets();
  const vars = {...Object.fromEntries(t.styles), layout:390, safeTop:0};
  const h = Math.min(LONG_FORM, cssLength(maxHeight, vars)), top = cssLength(insetTop, vars);
  const y = top + (390 - cssLength(insetBottom, vars) - top - h) / 2;
  assert.deepEqual([y, y + h], [9, 186]);
  // Keyboard closed / no dialog: variables unset, the rule falls back to the full screen.
  assert.equal(cssLength(insetTop, {layout:390, safeTop:0}), 0);
  assert.equal(cssLength(insetBottom, {layout:390, safeTop:0}), 0);
});

// Whole app.js against a recording DOM: polling with identical data must not mutate it.
async function bootApp({installed = false} = {}) {
  const clock = {now:1_800_000_000_000};
  let mutations = [], data;
  const record = (selector, what) => mutations.push(selector + ' ' + what);
  const elements = new Map(), listeners = [], timers = [];
  function element(selector) {
    if (elements.has(selector)) return elements.get(selector);
    // Plain text served in index.html (e.g. the connection label) is the starting content.
    const served = selector.startsWith('#') && html.match(new RegExp('id="' + selector.slice(1) + '"[^>]*>([^<]*)</'));
    let markup = '', text = served ? served[1] : '', hidden = selector === '#app', disabled = false;
    const classes = new Set();
    const textNode = {get textContent() { return text; }, set textContent(v) { record(selector + '>text', 'data'); text = String(v); }};
    const el = {dataset:{}, value:'', open:false, content:SERVED_VIEWPORT, style:{setProperty() {}, removeProperty() {}},
      addEventListener() {}, setAttribute() {}, removeAttribute() {}, reset() {}, close() {}, showModal() {},
      get lastChild() { return textNode; },
      get innerHTML() { return markup; }, set innerHTML(v) { record(selector, 'innerHTML'); markup = v; },
      get textContent() { return text; }, set textContent(v) { record(selector, 'textContent'); text = String(v); },
      get hidden() { return hidden; }, set hidden(v) { record(selector, 'hidden'); hidden = !!v; },
      get disabled() { return disabled; }, set disabled(v) { record(selector, 'disabled'); disabled = !!v; },
      classList:{contains:c => classes.has(c),
        add(c) { record(selector, 'class'); classes.add(c); }, remove(c) { record(selector, 'class'); classes.delete(c); },
        // Spec: toggle(token, force) runs no update steps when the state already matches.
        toggle(c, force) { const want = force === undefined ? !classes.has(c) : !!force;
          if (want !== classes.has(c)) { record(selector, 'class'); want ? classes.add(c) : classes.delete(c); } return want; }}};
    elements.set(selector, el);
    return el;
  }
  class FakeDate extends Date { static now() { return clock.now; } }
  const media = query => query === '(max-width:760px)' || query === '(pointer: coarse)' ||
    (installed && query === '(display-mode: standalone)');
  const window = {navigator:{}, isSecureContext:false, innerHeight:844, scrollX:0, scrollY:0, scrollTo() {},
    matchMedia:query => ({matches:media(query), addEventListener() {}}), addEventListener() {}};
  const context = vm.createContext({
    window, navigator:{}, location:{hash:'', origin:'https://forge.invalid'}, Intl, Date:FakeDate, Math, JSON,
    Number, String, Set, Map, WeakMap, Promise, Error, Object, Array, encodeURIComponent, decodeURIComponent,
    setTimeout:(fn, ms) => { timers.push(fn); return timers.length; }, clearTimeout() {},
    setInterval:() => 1, clearInterval() {}, requestAnimationFrame:fn => timers.push(fn),
    fetch:async path => ({ok:true, status:200, json:async () => JSON.parse(JSON.stringify(path === '/api/state' ? data : {}))}),
    document:{querySelector:element, querySelectorAll:() => [], body:{dataset:{}},
      addEventListener:(type, fn, options) => listeners.push({type, fn, options}),
      documentElement:element(':root')},
  });
  const flush = async () => { for (let i = 0; i < 20; i++) await new Promise(r => setImmediate(r)); };
  return {context, clock, timers, listeners, flush,
    setData(value) { data = value; },
    takeMutations() { const m = mutations; mutations = []; return m; },
    async start(value) { data = value; vm.runInContext(js, context); await flush(); }};
}
const NOW_S = 1_800_000_000;
function pollState() {
  return {url:'', nodes:[{id:'n1', name:'PC', kind:'pc', online:true, paused:false, last_seen:NOW_S - 5,
    info:{os:'Linux', cpu_count:8, ram_gb:16, gpus:[]}, grants:['system.info'], capabilities:['system.info']}],
  jobs:[{id:'j1', title:'Trabajo con un nombre muy largo_sin_espacios_'.repeat(4), type:'system.info', status:'running',
    assigned:'n1', created:NOW_S - 60, compute:'cpu'}],
  subscriptions:{claude:{status:'ok', stale:false, observed_at:NOW_S - 30, windows:[{id:'five_hour', label:'5 horas', used_percent:20, resets_at:NOW_S + 3600}]},
    codex:{status:'ok', stale:false, observed_at:NOW_S - 30, windows:[{id:'primary', label:'5 horas', used_percent:40, resets_at:NOW_S + 7200}]},
    grok:{connection:'connected', connection_checked_at:NOW_S - 30, connection_stale:false, windows:[], observed_at:null, status:'unsupported', stale:true}},
  subscription_resets:[], missions:[{project:'p', mission_id:'m1', title:'Misión', status:'working', agent:'claude', updated_at:NOW_S - 10}],
  agent_events:[{kind:'mission.progress', project:'p', mission_id:'m1', agent:'claude', occurred_at:NOW_S - 10}],
  agents:{claude:{state:'working', since:NOW_S - 100}}, agent_controls:{pause:false, reason:'x'}};
}

test('3 s polls with identical data leave the DOM untouched (browser and installed app)', async () => {
  for (const installed of [false, true]) {
    const app = await bootApp({installed});
    await app.start(pollState());
    assert.ok(app.takeMutations().length > 0, 'first render paints');
    for (let i = 1; i <= 4; i++) {
      app.clock.now += 3000;
      app.setData(pollState());
      await app.context.refresh(); await app.flush();
      assert.deepEqual(app.takeMutations(), [], 'poll ' + i + ' installed=' + installed);
    }
    const changed = pollState(); changed.jobs[0].status = 'succeeded';
    app.setData(changed);
    await app.context.refresh(); await app.flush();
    const writes = app.takeMutations();
    assert.ok(writes.includes('#job-rows innerHTML'), 'real changes are still shown');
    assert.ok(!writes.includes('#subscription-cards innerHTML'), 'unrelated sections untouched');
  }
});

test('a poll arriving mid-swipe paints only after the finger and momentum stop', async () => {
  const app = await bootApp({installed:true});
  await app.start(pollState());
  app.takeMutations();
  const fire = type => app.listeners.filter(l => l.type === type).forEach(l => l.fn({touches:[]}));
  fire('touchstart');
  const changed = pollState(); changed.jobs[0].status = 'succeeded';
  app.setData(changed);
  await app.context.refresh(); await app.flush();
  assert.deepEqual(app.takeMutations().filter(m => m.includes('innerHTML')), [], 'no DOM replaced under the finger');
  fire('touchend'); fire('scroll');
  app.clock.now += 300; app.timers.splice(0).forEach(fn => fn());
  assert.deepEqual(app.takeMutations().filter(m => m.includes('innerHTML')), [], 'momentum still running');
  app.clock.now += 700; app.timers.splice(0).forEach(fn => fn());
  assert.ok(app.takeMutations().includes('#job-rows innerHTML'), 'painted once scrolling settled');
});
