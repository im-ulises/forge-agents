'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

function boot() {
  const handlers = {};
  const calls = {notifications: [], openings: []};
  const self = {
    location: {origin: 'https://forgelink.example.test'},
    addEventListener: (name, callback) => { handlers[name] = callback; },
    skipWaiting: () => Promise.resolve(),
    clients: {
      claim: () => Promise.resolve(),
      openWindow: destination => {
        calls.openings.push(destination);
        return Promise.resolve();
      }
    },
    registration: {
      showNotification: (title, options) => {
        calls.notifications.push({title, options});
        return Promise.resolve();
      }
    }
  };
  const source = fs.readFileSync(path.resolve(__dirname, '../static/sw.js'), 'utf8');
  vm.runInNewContext(source, {self, URL});
  return {handlers, calls};
}

async function push(handlers, data) {
  let promise;
  handlers.push({data: {json: () => data}, waitUntil: p => { promise = p; }});
  await promise;
}

async function click(handlers, notification) {
  let promise;
  let closed = false;
  handlers.notificationclick({
    notification: {data: notification, close: () => { closed = true; }},
    waitUntil: p => { promise = p; }
  });
  await promise;
  assert.equal(closed, true);
}

test('trusted push preserves topic, safe relative destination and fixed metadata', async () => {
  const {handlers, calls} = boot();
  await push(handlers, {title:'Misión completada',body:'Forge / run-1',tag:'abc.123',
    url:'/#mision=forge/run-1'});
  assert.equal(calls.notifications.length, 1);
  const n = calls.notifications[0];
  assert.equal(n.title, 'Misión completada');
  assert.equal(n.options.tag, 'abc.123');
  assert.equal(n.options.data.url, '/#mision=forge/run-1');
  await click(handlers, n.options.data);
  assert.deepEqual(calls.openings, ['/#mision=forge/run-1']);
});

test('untrusted push URL never opens an external origin', async () => {
  for (const url of ['https://evil.example/x', '//evil.example/path', '/\\\\evil.example',
                    '/foo\nbar', 'javascript:alert(1)', null]) {
    const {handlers, calls} = boot();
    await push(handlers, {title:'Alerta',body:'Acción',tag:'bad tag',url});
    assert.equal(calls.notifications[0].options.data.url, '/');
    assert.equal(calls.notifications[0].options.tag, 'forge-link-activity');
    await click(handlers, {url});
    assert.deepEqual(calls.openings, ['/']);
  }
});

test('quota reset notification opens the subscription countdown screen', async () => {
  const {handlers, calls} = boot();
  await push(handlers, {title:'Cuota restablecida',body:'Codex',tag:'quota-reset-123',url:'/#suscripciones'});
  await click(handlers, calls.notifications[0].options.data);
  assert.deepEqual(calls.openings, ['/#suscripciones']);
});

test('malformed push falls back without throwing or leaking private contents', async () => {
  const {handlers, calls} = boot();
  let promise;
  handlers.push({data:{json:()=>{throw Error('invalid-json')}},waitUntil:p=>{promise=p;}});
  await promise;
  assert.equal(calls.notifications[0].title, 'Forge Link');
  assert.equal(calls.notifications[0].options.data.url, '/');
});
