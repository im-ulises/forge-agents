'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// Execute the same parser used by the browser, not a duplicate implementation.
const source = fs.readFileSync(path.resolve(__dirname, '../static/app.js'), 'utf8');
const start = source.indexOf('function missionFromHash(hash) {');
const stop = source.indexOf('\nfunction sameMission(', start);
assert.ok(start >= 0 && stop > start);
const context = vm.createContext({decodeURIComponent});
vm.runInContext(source.slice(start, stop), context);
const parse = hash => JSON.parse(JSON.stringify(vm.runInContext(
  'missionFromHash('+JSON.stringify(hash)+')', context)));

test('push mission fragment resolves to an exact project and mission', () => {
  assert.deepEqual(parse('#mision=forge/mission-notifications'),
                   {project:'forge',missionId:'mission-notifications'});
  assert.deepEqual(parse('#mision=forge%2Fmission%3Aone'),
                   {project:'forge',missionId:'mission:one'});
});
test('invalid, external and malformed mission links are ignored', () => {
  for (const hash of ['', '#mision=../evil', '#mision=forge//evil',
                      '#mision=forge%2F..%2Fevil', '#mision=%GG',
                      '#mision=forge/%3Cscript%3E', '#external=forge/mission',
                      '#mision=https://evil.example']) {
    assert.equal(parse(hash), null, hash);
  }
});
test('route is applied after authenticated enter and on fragment changes', () => {
  assert.match(source, /if\s*\(timer\)clearInterval\(timer\);timer=setInterval\(refresh,3000\);\s*await applyMissionRoute\(\)/);
  assert.match(source, /addEventListener\('hashchange',\(\)=>\{applyMissionRoute\(\)/);
  assert.match(source, /setView\('agents'\);renderAgents\(\)/);
  assert.match(source, /scrollIntoView\(\{block:'start'\}\)/);
});
