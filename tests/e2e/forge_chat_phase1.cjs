'use strict';
const assert = require('node:assert/strict');
const {chromium, webkit, devices} = require('playwright-core');

async function check(browser, mobile) {
  const context = await browser.newContext(mobile ? devices['iPhone 13'] : {viewport: {width: 1280, height: 850}});
  const url = process.argv[2];
  await context.route('**/*', route => new URL(route.request().url()).origin === url ? route.continue() : route.abort());
  const page = await context.newPage();
  page.setDefaultTimeout(12000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const byId = id => page.locator('#' + id);
  const fontSize = locator => locator.evaluate(el => parseFloat(getComputedStyle(el).fontSize));
  try {
    await page.goto(url);
    await byId('password').waitFor();
    assert.ok(await fontSize(byId('password')) >= 16);
    assert.match(await page.locator('meta[name=viewport]').getAttribute('content'), /width=device-width, initial-scale=1/);
    const login = page.getByRole('button', {name: 'Entrar'});
    assert.equal(await login.evaluate(el => getComputedStyle(el).color),
      await login.evaluate(el => getComputedStyle(el.form).color));
    await byId('password').fill('fixture-password');
    assert.equal(await page.evaluate(() => visualViewport.scale), 1);
    await Promise.all([
      page.waitForResponse(response => response.url().endsWith('/login') && response.ok()),
      login.click()
    ]);
    await byId('repository').waitFor();
    assert.equal(await byId('menu').isVisible(), mobile);
    await byId('repository').selectOption('example/other');
    const message = mobile ? 'Mobile fixture message' : 'Desktop fixture message';
    const input = byId('input');
    assert.ok(await fontSize(input) >= 16);
    assert.ok(await fontSize(byId('repository')) >= 16);
    await input.fill(message);
    assert.equal(await page.evaluate(() => visualViewport.scale), 1);
    const [sent] = await Promise.all([
      page.waitForResponse(response => response.url().endsWith('/api/chat/missions') && response.request().method() === 'POST'),
      byId('send').click()
    ]);
    assert.equal(sent.status(), 200, await sent.text());
    await byId('thread-inner').getByText(message, {exact: true}).waitFor();
    await byId('state-chip').getByText('En cola').waitFor({state: 'attached'});
    assert.match(await byId('subtitle').textContent(), /example\/other/);
    const missionUrl = page.url();
    await byId('new-chat').evaluate(el => el.click());
    await page.waitForURL('**/#/');
    if (mobile) {
      await byId('menu').click();
      assert.ok(await fontSize(byId('search')) >= 16);
    }
    await byId('mission-list').getByText(message, {exact: true}).click();
    await page.waitForURL(missionUrl);
    await byId('thread-inner').getByText(message, {exact: true}).waitFor();

    if (!mobile) {
      await byId('panel').waitFor();
      await byId('info').click();
      await byId('panel').waitFor({state: 'hidden'});
    }
    await byId('info').click();
    await byId('panel').waitFor();
    if (mobile) {
      const panel = await byId('panel').boundingBox();
      const geometry = await page.evaluate(() => ({width: innerWidth, height: innerHeight, scroll: document.documentElement.scrollWidth}));
      assert.ok(panel.x >= 8 && panel.x + panel.width <= geometry.width - 8);
      assert.ok(panel.y >= 8 && panel.y + panel.height <= geometry.height - 8);
      assert.ok(geometry.scroll <= geometry.width + 1);
      const body = byId('panel-body');
      assert.ok(await body.evaluate(el => {
        el.scrollTop = el.scrollHeight;
        return el.scrollTop > 0 && el.parentElement.scrollTop === 0;
      }), 'Team body should scroll independently');
      await byId('panel-close').click();
      await byId('info').click();
      assert.equal(await body.evaluate(el => el.scrollTop), 0);
      await byId('panel-close').click();
    }
    await byId('halt').click();
    const [halted] = await Promise.all([
      page.waitForResponse(response => response.url().endsWith('/halt') && response.ok()),
      byId('confirm-ok').click()
    ]);
    const result = await halted.json();
    assert.equal(result.halted, true);
    assert.equal(result.tasks_dropped, 1);
    await byId('state-chip').getByText('Detenida', {exact: true}).waitFor({state: 'attached'});
    assert.deepEqual(errors, []);
    console.log(`PASS ${browser.browserType().name()} ${mobile ? 'iPhone 13' : '1280px'} login, repo selection, send, history, status, Team, Stop, viewport and focus scale`);
  } finally {
    await context.close();
  }
}

(async () => {
  for (const [engine, mobile] of [[chromium, false], [webkit, true]]) {
    const browser = await engine.launch({
      timeout: 15000,
      executablePath: mobile ? process.env.WEBKIT_BIN : process.env.CHROME_BIN
    });
    try {
      await check(browser, mobile);
    } finally {
      await browser.close();
    }
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
