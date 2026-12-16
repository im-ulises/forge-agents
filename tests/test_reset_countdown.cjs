'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source=fs.readFileSync(require('node:path').resolve(__dirname,'../static/app.js'),'utf8');
const start=source.indexOf('function resetCountdown(');
const stop=source.indexOf('\nfunction updateResetCountdowns',start);
const context=vm.createContext({Date,Number,Math});
vm.runInContext(source.slice(start,stop),context);
const countdown=(reset,now)=>context.resetCountdown(reset,now);
test('countdown shows days, hours, minutes and seconds without rounding early',()=>{
  assert.equal(countdown(1000+2*86400+3*3600+14*60,1000),'Faltan 2 d 3 h 14 min');
  assert.equal(countdown(1000+3*3600+8*60+4,1000),'Faltan 3 h 8 min 4 s');
  assert.equal(countdown(1001,1000.1),'Faltan 1 s');
});
test('expired and unknown clocks never claim that quota reset',()=>{
  assert.equal(countdown(999,1000),'Restablecimiento pendiente de confirmar');
  assert.equal(countdown(1000,1000),'Restablecimiento pendiente de confirmar');
  for(const value of [null,undefined,NaN,Infinity,'1000'])
    assert.equal(countdown(value,1000),'Tiempo de restablecimiento no informado');
});
test('live tick updates text with current time without polling provider or notifying',()=>{
  const begin=source.indexOf('function updateResetCountdowns()');
  const end=source.indexOf('\nlet resetNoticeState',begin);
  const element={dataset:{resetAt:'1010'},textContent:''};
  const clock={now:()=>1000000};
  const ctx=vm.createContext({document:{querySelectorAll:()=>[element]},Number,Math,Date:clock});
  vm.runInContext(source.slice(start,stop)+source.slice(begin,end),ctx);
  ctx.updateResetCountdowns();assert.equal(element.textContent,'Faltan 10 s');
  clock.now=()=>1010000;ctx.updateResetCountdowns();
  assert.equal(element.textContent,'Restablecimiento pendiente de confirmar');
});
