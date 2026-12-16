'use strict';
// Roadmap panel of the real Forge Chat frontend against in-process fake gateway replies.
// Never opens a tunnel, never talks to GitHub or a controller.
const {chromium}=require('playwright-core');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const URI=process.env.FORGE_CHAT_TEST_URL || 'http://127.0.0.1:18791/';
const SHOTS=process.env.FORGE_CHAT_SHOTS || '';
const chrome=process.env.CHROME_BIN ||
 ['/usr/bin/google-chrome','/usr/bin/google-chrome-stable','/usr/bin/chromium'].find(fs.existsSync);
if (!chrome) throw new Error('Chrome is missing');

const stamp=new Date().toISOString();
const state={director:'claude',revision:3,autonomous:false,agent_config:false,
  agents:[{name:'claude',state:'available',roles:['director','worker']},{name:'codex',state:'available',roles:['director','worker']}],
  repositories:['example-org/client-ops'],default_repository:'example-org/client-ops'};
const mission={id:'chat-m4',title:'M4 de CLIENT',repository:'example-org/client-ops',state:'completed',label:'Completada',
  agent:null,version:1,messages:[{id:'o1',author:'owner',text:'Termina M4',kind:'message',at:stamp,to:['claude']}],
  jobs:[],artifacts:{commits:[],branches:[],urls:[]},record:[]};
const mission5={...mission,id:'chat-m5',title:'Otra conversación',repository:'example-org/otro-repo'};
const HASH_A='a'.repeat(64), HASH_P='9f'.repeat(32), HASH_S='5c'.repeat(32);
const XSS='<img src=x onerror="window.__xss=1"><b>M4</b>';
const issue=(n,extra={})=>({number:n,url:`https://github.com/example-org/client-ops/issues/${n}`,title:`Milestone ${n}`,
  state:'open',updated_at:'2026-11-22T12:00:00Z',body_chars:40,new:false,changed_fields:[],...extra});
const base={mission_id:'chat-m4',bound:true,repository:'example-org/client-ops',configured:true,state:'unlinked',hold:false,
  reasons:[],codes:[],linked:false,authority_mission_id:null,evidence:{snapshot_hash:HASH_S,observed_at:Date.now()/1000-300,issue_count:2},
  evidence_unreadable:false,issues:[issue(11),issue(12)],removed:[],
  freshness:{age_seconds:300,max_age_seconds:null,max_age_config_invalid:false,stale:null,last_success_at:Date.now()/1000-300},
  sync:{status:'ok',detail:'snapshot recorded',attempted_at:Date.now()/1000-300,retry_at:null},scope:null,link:null};
const options={mission_id:'chat-m4',can_link:true,blockers:[],repository:base.repository,repository_verification:'declared',
  evidence:base.evidence,scope:null,scope_key:null,candidates_truncated:false,candidates:[
    {id:'m4',project:'client',title:'Plan M4',version:2,plan_hash:HASH_P,status:'idle',authorized:false,repository:'example-org/client-ops',link_blocker:null},
    {id:'other',project:'client',title:'Otro plan',version:1,plan_hash:HASH_A,status:'idle',authorized:true,repository:'example-org/client-ops',link_blocker:null},
    {id:'foreign',project:'x',title:'Plan ajeno',version:1,plan_hash:HASH_A,status:'idle',authorized:false,repository:'someone/else',link_blocker:'El plan declara otro repositorio: someone/else'},
    {id:'legacy',project:'x',title:'Plan sin repo',version:1,plan_hash:HASH_A,status:'idle',authorized:false,repository:null,link_blocker:'El plan no declara su repositorio: versiónalo con «repository».'}]};
const reply=(route,obj,status=200)=>route.fulfill({status,contentType:'application/json',body:JSON.stringify(obj)});

async function open(browser,width,script){
  const mobile=width<900;
  const ctx=await browser.newContext({viewport:{width,height:844},isMobile:mobile,hasTouch:mobile,deviceScaleFactor:2});
  const page=await ctx.newPage();
  const errors=[],calls=[];
  await page.route("**/*", route => new URL(route.request().url()).origin === new URL(URI).origin
    ? route.fallback() : route.abort());
  page.on('pageerror',e=>errors.push(e.message));
  const world={preview:structuredClone(base),options:structuredClone(options),sync:null,link:null,revalidation:null,syncStatus:200,linkStatus:200,
    gate:{},optionsStatus:200,mission:mission};
  Object.assign(world,script||{});
  await page.route('**/api/chat/**',async route=>{
    const req=route.request(),p=new URL(req.url()).pathname,m=req.method();
    if(p==='/api/chat/session')return reply(route,{authenticated:true});
    calls.push([m,p,m==='POST'?req.postDataJSON():null]);
    if(world.gate[p])await world.gate[p];
    if(p==='/api/chat/state')return reply(route,state);
    if(p==='/api/chat/missions')return reply(route,{missions:[mission,mission5].map(x=>({id:x.id,title:x.title,repository:x.repository,updated:stamp,label:x.label,state:x.state,agent:null}))});
    if(p==='/api/chat/missions/chat-m4')return reply(route,world.mission);
    if(p==='/api/chat/missions/chat-m5')return reply(route,mission5);
    if(p==='/api/chat/missions/chat-m5/roadmap')return reply(route,{...structuredClone(base),mission_id:'chat-m5',state:'no_binding',bound:false,evidence:null,issues:[]});
    if(p==='/api/chat/missions/chat-m4/roadmap')return reply(route,world.preview);
    if(p==='/api/chat/missions/chat-m4/roadmap/link-options'){
      if(world.optionsStatus!==200)return reply(route,{error:'Inicia sesión'},world.optionsStatus);
      return reply(route,world.options);
    }
    if(p==='/api/chat/missions/chat-m4/roadmap/sync'){
      if(world.syncStatus!==200)return reply(route,{error:'Inicia sesión'},world.syncStatus);
      return reply(route,world.sync||{synced:true,preview:world.preview});
    }
    if(p==='/api/chat/missions/chat-m4/roadmap/revalidate'){
      return reply(route,world.revalidation);
    }
    if(p==='/api/chat/missions/chat-m4/roadmap/link'){
      if(world.linkStatus!==200)return reply(route,{error:world.linkError||'conflicto'},world.linkStatus);
      return reply(route,world.link);
    }
    return reply(route,{error:'No encontrado'},404);
  });
  await page.goto(URI+'#/m/chat-m4', {waitUntil:'domcontentloaded'});
  await page.waitForSelector('#roadmap-open:not([hidden])');
  return {ctx,page,errors,calls,world};
}
async function openPanel(page){
  await page.click('#roadmap-open');
  await page.waitForSelector('#roadmap .rm-card');
}
const noOverflow=async(page)=>assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth),'horizontal overflow');
const roadmapCalls=(calls)=>calls.filter(c=>c[1].includes('/roadmap'));

(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:chrome,args:['--no-sandbox']});
 try{
  for(const width of [320,390,1280]){
   // 1. Unlinked: issues shown as text, untrusted titles and URLs are inert.
   {
    const {ctx,page,errors,calls}=await open(browser,width,{preview:{...structuredClone(base),issues:[
      issue(11,{title:XSS}),issue(12,{url:'javascript:alert(1)'}),issue(13,{state:'closed',url:'https://evil.example/x'})]}});
    await openPanel(page);
    assert.equal((await page.textContent('#roadmap .rm-chip')).trim(),'Sin vincular');
    assert.ok((await page.textContent('#roadmap')).includes(XSS),'title must be literal text');
    assert.equal(await page.locator('#roadmap img, #roadmap b, #roadmap script').count(),0);
    assert.equal(await page.evaluate(()=>window.__xss),undefined);
    const hrefs=await page.locator('#roadmap .rm-issue a').evaluateAll(a=>a.map(x=>x.getAttribute('href')));
    assert.deepEqual(hrefs,['https://github.com/example-org/client-ops/issues/11'],'only verified GitHub issue URLs become links');
    assert.equal(await page.locator('#roadmap .rm-issue a').first().getAttribute('rel'),'noopener noreferrer');
    assert.ok((await page.textContent('#roadmap .hint')).includes('nunca autoriza'));
    await noOverflow(page);
    assert.deepEqual(errors,[]);
    assert.deepEqual(calls.filter(c=>/authorize|dispatch|enqueue|halt|messages/.test(c[1])),[]);
    if(SHOTS&&width===390)await page.screenshot({path:SHOTS+'/roadmap-unlinked-390.png'});
    await ctx.close();
    console.log(`PASS ${width}px unlinked roadmap: issues as inert text, verified URLs only`);
   }
   // 2. not_configured is shown honestly and nothing is pretended.
   {
    const {ctx,page,world}=await open(browser,width,{});
    world.preview.configured=false;
    world.sync={synced:false,error:'not_configured',message:'x',preview:{...world.preview,configured:false}};
    await openPanel(page);
    await page.waitForFunction(()=>(document.querySelector('#roadmap')?.textContent||'').includes('GitHub no está configurado'),null,{timeout:5000});
    assert.ok((await page.textContent('#roadmap')).includes('GitHub no está configurado'));
    const sync=page.locator('#roadmap-sync');
    const box=await sync.boundingBox();
    assert.ok(box.height>=44,`tap target ${box.height}`);
    await sync.click();
    await page.waitForFunction(()=>document.querySelector('#roadmap .rm-result'));
    const result=await page.textContent('#roadmap .rm-result');
    assert.ok(result.includes('no se leyó nada')&&!result.includes('Leído de GitHub'),result);
    assert.equal(await sync.isDisabled(),false,'button usable again after the failure');
    await ctx.close();
    console.log(`PASS ${width}px not_configured is reported without simulating a read`);
   }
   // 3. Sync success/errors are truthful and only call the sync route.
   {
    const {ctx,page,calls,world}=await open(browser,width,{});
    await openPanel(page);
    await page.click('#roadmap-sync');
    await page.waitForFunction(()=>/Leído de GitHub: 2 issues/.test(document.querySelector('#roadmap').textContent));
    assert.deepEqual(calls.filter(c=>c[0]==='POST'&&c[1].includes('/roadmap')).map(c=>c[1].split('/').pop()),['sync']);
    world.sync={synced:false,error:'rate_limited',retry_after:600,preview:world.preview};
    await page.click('#roadmap-sync');
    await page.waitForFunction(()=>/limitó/.test(document.querySelector('#roadmap .rm-result')?.textContent||''));
    assert.ok((await page.textContent('#roadmap .rm-result')).includes('10 min'));
    world.sync={synced:false,error:'denied',preview:world.preview};
    await page.click('#roadmap-sync');
    await page.waitForFunction(()=>/rechazó el acceso/.test(document.querySelector('#roadmap .rm-result')?.textContent||''));
    assert.ok((await page.textContent('#roadmap .rm-result')).includes('No se perdió ninguna evidencia'));
    await ctx.close();
    console.log(`PASS ${width}px sync success, quota and access errors`);
   }
   // 4. Hold, changes and the alert dot; no approve action is offered.
   {
    const hold={...structuredClone(base),state:'source_changed',hold:true,codes:['source_changed'],linked:true,
      reasons:['los requisitos de GitHub cambiaron tras la revisión: añadidos [13], quitados [12], modificados [11]'],
      issues:[issue(11,{changed_fields:['body','state']}),issue(13,{new:true})],removed:[12],
      link:{authority_mission_id:'m4',plan_version:2,plan_hash:HASH_P,approved_hash:HASH_A,audit:[]},authority_mission_id:'m4',
      freshness:{age_seconds:90000,max_age_seconds:3600,max_age_config_invalid:false,stale:true,last_success_at:Date.now()/1000-90000}};
    const {ctx,page}=await open(browser,width,{preview:hold});
    assert.equal(await page.locator('#roadmap-alert').isVisible(),true);
    await openPanel(page);
    const text=await page.textContent('#roadmap');
    for(const needle of ['Requisitos cambiaron','Trabajo nuevo detenido','Por qué se detuvo','cambió: texto, estado','nuevo desde tu revisión','Quitados desde tu revisión: #12','Vinculada a'])assert.ok(text.includes(needle),needle);
    assert.equal(await page.getAttribute('#roadmap-open','aria-label'),'Roadmap de GitHub: trabajo nuevo detenido');
    assert.ok(text.includes('más antigua que el umbral'));
    assert.equal(await page.locator('#roadmap-link-open').count(),0,'already linked: no second link action');
    assert.equal(await page.locator('#roadmap button').filter({hasText:/aprobar|autorizar|ejecutar/i}).count(),0);
    await noOverflow(page);
    if(SHOTS&&width===390)await page.screenshot({path:SHOTS+'/roadmap-hold-390.png'});
    await ctx.close();
    console.log(`PASS ${width}px hold with reasons, changes and staleness; no approval control`);
   }
   {
    const link={authority_mission_id:'m4',plan_version:2,plan_hash:HASH_P,approved_hash:HASH_S,
      plan_repository:base.repository,repository_verification:'declared',audit:[]};
    const declared={...structuredClone(base),state:'in_sync',linked:true,authority_mission_id:'m4',link};
    const verified={...declared,link:{...link,repository_verification:'verified',
      checkout_observation:{head:'abcdef012345'.repeat(3)+'abcd',observed_at:Date.now()/1000,expires_at:Date.now()/1000+900}}};
    const {ctx,page,errors}=await open(browser,width,{preview:verified,sync:{synced:true,preview:declared}});
    await openPanel(page);
    let text=await page.textContent('#roadmap');
    assert.ok(text.includes('Checkout observado'));
    assert.ok(text.includes('abcdef012345'));
    assert.ok(text.includes('Observado por el supervisor'));
    await page.click('#roadmap-sync');
    await page.waitForFunction(()=>document.querySelector('#roadmap').textContent.includes('Declarado en el plan'));
    text=await page.textContent('#roadmap');
    assert.ok(!text.includes('Checkout observado'));
    assert.deepEqual(errors,[]);
    await noOverflow(page);
    await ctx.close();
   }
   {
    const link={authority_mission_id:'m4',plan_version:1,plan_hash:HASH_A,approved_hash:HASH_A,
      plan_repository:base.repository,repository_verification:'declared',audit:[]};
    const condition={version:2,plan_hash:HASH_P,repository:base.repository,blocker:null,scope_key:'scope'};
    const held={...structuredClone(base),state:'plan_changed',hold:true,linked:true,authority_mission_id:'m4',
      link,revalidation:condition};
    const updated={...held,state:'in_sync',hold:true,checkout_pending:true,
      link:{...link,plan_version:2,plan_hash:HASH_P},revalidation:null};
    const {ctx,page,calls,errors,world}=await open(browser,width,{preview:held,revalidation:{linked:true,preview:updated}});
    await openPanel(page);
    assert.ok((await page.textContent('#roadmap')).includes('Snapshot por revisar'));
    await page.click('#roadmap-revalidate');
    await page.waitForFunction(()=>document.querySelector('#roadmap .rm-result')?.textContent.includes('autorización de ejecución sigue pendiente'));
    const writes=calls.filter(c=>c[0]==='POST');
    assert.equal(writes.length,1);
    assert.equal(writes[0][1],'/api/chat/missions/chat-m4/roadmap/revalidate');
    assert.deepEqual(writes[0][2],{chat_mission_id:'chat-m4',authority_mission_id:'m4',snapshot_hash:HASH_S,
      version:2,plan_hash:HASH_P,scope_key:'scope',confirm_revalidation:true});
    assert.equal(await page.textContent('#roadmap .rm-chip'),'Checkout pendiente');

    const navigate=async id=>{
      await page.evaluate(value=>{location.hash='#/m/'+value;}, id);
      await page.waitForFunction(value=>document.querySelector('#title').textContent===value,
        id==='chat-m4' ? mission.title : mission5.title);
    };
    await navigate('chat-m5');
    await navigate('chat-m4');
    await openPanel(page);
    let release;
    const pending=new Promise(resolve=>{release=resolve;});
    const endpoint='/api/chat/missions/chat-m4/roadmap/revalidate';
    world.gate[endpoint]=pending;
    const sent=page.waitForRequest(req=>new URL(req.url()).pathname===endpoint);
    await page.click('#roadmap-revalidate');
    await sent;
    await navigate('chat-m5');
    world.preview={...updated,hold:false,checkout_pending:false};
    await navigate('chat-m4');
    if (!(await page.locator('#roadmap').isVisible())) await openPanel(page);
    await page.waitForFunction(()=>document.querySelector('#roadmap .rm-chip')?.textContent==='Al día');
    const received=page.waitForResponse(response=>new URL(response.url()).pathname===endpoint);
    release();
    await (await received).finished();
    await page.waitForTimeout(100);
    assert.equal(await page.textContent('#roadmap .rm-chip'),'Al día');
    assert.equal(await page.locator('#roadmap .rm-result').count(),0);
    assert.deepEqual(errors,[]);
    await noOverflow(page);
    await ctx.close();
   }
   // 5. Link dialog: facts, warnings, acknowledgement gate, exact POST body, no authorization.
   {
    const linked={...structuredClone(base),state:'in_sync',linked:true,authority_mission_id:'m4',
      link:{authority_mission_id:'m4',plan_version:2,plan_hash:HASH_P,approved_hash:HASH_S,plan_repository:'example-org/client-ops',repository_verification:'declared',audit:[]}};
    const {ctx,page,calls,world}=await open(browser,width,{});
    world.link={linked:true,preview:linked};
    await openPanel(page);
    await page.click('#roadmap-link-open');
    await page.waitForSelector('#roadmap-link[open]');
    const dialog=await page.locator('#roadmap-link').boundingBox();
    assert.ok(dialog.x>=0&&dialog.x+dialog.width<=width,'dialog fits the viewport');
    assert.ok((await page.textContent('#roadmap-link-warnings')).includes('permanente'));
    const facts=await page.textContent('#roadmap-link-facts');
    for(const needle of ['m4','Plan M4','client','example-org/client-ops','Repositorio declarado en el plan','Declarado en el plan. No verificado con Git.','2',HASH_P,HASH_S,'no (no cambia)'])assert.ok(facts.includes(needle),needle);
    assert.ok(!facts.includes('verificado con Git.')||facts.includes('No verificado con Git.'),'never claim verification');
    const disabled=await page.locator('#roadmap-authority option:disabled').evaluateAll(o=>o.map(x=>x.value));
    assert.deepEqual(disabled,['foreign','legacy'],'plans that do not declare this repository cannot be picked');
    assert.equal(await page.inputValue('#roadmap-authority'),'m4');
    const warnings=await page.textContent('#roadmap-link-warnings');
    for(const needle of ['no autoriza','permanente','no ha comprobado el checkout'])assert.ok(warnings.includes(needle),needle);
    assert.equal(await page.locator('#roadmap-link-submit').isDisabled(),true);
    await page.check('#roadmap-ack');
    assert.equal(await page.locator('#roadmap-link-submit').isDisabled(),false);
    await page.selectOption('#roadmap-authority','other');
    assert.ok((await page.textContent('#roadmap-link-facts')).includes('sí (no cambia)'));
    await page.selectOption('#roadmap-authority','m4');
    if(SHOTS&&width===390)await page.screenshot({path:SHOTS+'/roadmap-link-dialog-390.png'});
    await page.click('#roadmap-link-submit');
    await page.waitForFunction(()=>!document.querySelector('#roadmap-link').open);
    const post=calls.filter(c=>c[1].endsWith('/roadmap/link'))[0][2];
    assert.deepEqual(post,{chat_mission_id:'chat-m4',authority_mission_id:'m4',snapshot_hash:HASH_S,version:2,plan_hash:HASH_P,scope_key:null,acknowledge_declared_only:true});
    assert.ok((await page.textContent('#roadmap')).includes('Vinculada a m4. No se autorizó ni se inició nada.'));
    assert.ok((await page.textContent('#roadmap')).includes('Declarado en el plan. No verificado con Git.'));
    assert.equal(await page.locator('#roadmap-link-open').count(),0);
    assert.deepEqual(calls.filter(c=>/authorize|dispatch|enqueue|halt|messages|retry/.test(c[1])),[]);
    if(SHOTS&&width===390)await page.screenshot({path:SHOTS+'/roadmap-linked-390.png'});
    await ctx.close();
    console.log(`PASS ${width}px explicit link flow with acknowledgement and exact body`);
   }
   // 6. Link refusals stay in the dialog; blockers disable linking.
   {
    const {ctx,page,world}=await open(browser,width,{linkStatus:409,linkError:'Los requisitos cambiaron desde que los revisaste. Actualiza y revisa de nuevo.'});
    await openPanel(page);
    await page.click('#roadmap-link-open');
    await page.check('#roadmap-ack');
    await page.click('#roadmap-link-submit');
    await page.waitForSelector('#roadmap-link-error:not([hidden])');
    assert.ok((await page.textContent('#roadmap-link-error')).includes('cambiaron'));
    assert.equal(await page.locator('#roadmap-link').evaluate(d=>d.open),true,'dialog stays open on conflict');
    await page.click('#roadmap-link-cancel');
    world.options={...world.options,can_link:false,blockers:['La última lectura de GitHub no fue exitosa: actualiza antes de vincular.'],candidates:[]};
    await page.click('#roadmap-link-open');
    await page.waitForSelector('#roadmap-link[open]');
    assert.ok((await page.textContent('#roadmap-link-empty')).includes('no fue exitosa'));
    assert.equal(await page.locator('#roadmap-link-submit').isDisabled(),true);
    assert.equal(await page.locator('#roadmap-authority').isDisabled(),true);
    await ctx.close();
    console.log(`PASS ${width}px link conflict and blockers`);
   }
   // 7. Expired session and missing evidence.
   {
    const {ctx,page}=await open(browser,width,{syncStatus:401});
    await openPanel(page);
    await page.click('#roadmap-sync');
    await page.waitForSelector('#login:not([hidden])');
    await ctx.close();
    const second=await open(browser,width,{preview:{...structuredClone(base),evidence:null,issues:[],sync:null,freshness:{age_seconds:null,max_age_seconds:null,max_age_config_invalid:false,stale:null,last_success_at:null}}});
    await openPanel(second.page);
    assert.ok((await second.page.textContent('#roadmap')).includes('Todavía no se ha leído ningún issue'));
    assert.equal(await second.page.locator('#roadmap-link-open').isDisabled(),true,'cannot link without evidence');
    await second.ctx.close();
    console.log(`PASS ${width}px expired session and empty evidence`);
   }

   // 8. Honest headline: never "Al día" with old evidence or without a way to read.
   {
    const inSync={...structuredClone(base),state:'in_sync',linked:true,authority_mission_id:'m4',
      link:{authority_mission_id:'m4',plan_version:2,plan_hash:HASH_P,approved_hash:HASH_S,audit:[]},configured:false,
      freshness:{...base.freshness,stale:true,max_age_seconds:3600}};
    const {ctx,page}=await open(browser,width,{preview:inSync});
    await openPanel(page);
    const chip=(await page.textContent('#roadmap .rm-chip')).trim();
    assert.ok(chip.startsWith('Al día, con evidencia antigua'),chip);
    assert.ok(await page.locator('#roadmap .rm-chip.warn').count()>0&&await page.locator('#roadmap .rm-chip.ok').count()===0);
    await ctx.close();
    console.log(`PASS ${width}px in_sync headline is downgraded for stale evidence`);
   }
   // 9. Link blocked while candidates exist: nothing can be submitted. 401 on link-options.
   {
    const {ctx,page,world}=await open(browser,width,{});
    world.options={...world.options,can_link:false,blockers:['La última lectura de GitHub no fue exitosa: actualiza antes de vincular.']};
    await openPanel(page);
    await page.click('#roadmap-link-open');
    await page.waitForSelector('#roadmap-link[open]');
    assert.equal(await page.locator('#roadmap-ack').isDisabled(),true);
    assert.equal(await page.locator('#roadmap-link-submit').isDisabled(),true);
    await page.keyboard.press('Escape');
    await page.waitForFunction(()=>!document.querySelector('#roadmap-link').open);
    world.options=structuredClone(options);
    await page.click('#roadmap-link-open');
    await page.waitForSelector('#roadmap-link[open]');
    assert.equal(await page.locator('#roadmap-ack').isChecked(),false,'acknowledgement is reset on reopen');
    await page.click('#roadmap-link-cancel');
    world.optionsStatus=401;
    await page.click('#roadmap-link-open');
    await page.waitForSelector('#login:not([hidden])');
    await ctx.close();
    console.log(`PASS ${width}px blocked link cannot be submitted; reopen resets; 401 shows login`);
   }
   // 10. The dialog is bound to its conversation: switching mid-flight never links the other one.
   {
    let release;const gate=new Promise(r=>release=r);
    const {ctx,page,calls,world}=await open(browser,width,{});
    world.gate['/api/chat/missions/chat-m4/roadmap/link-options']=gate;
    await openPanel(page);
    await page.click('#roadmap-link-open');
    await page.evaluate(()=>{location.hash='#/m/chat-m5';});
    await page.waitForFunction(()=>document.getElementById('title').textContent==='Otra conversación');
    release();
    await page.waitForTimeout(300);
    assert.equal(await page.locator('#roadmap-link[open]').count(),0,'dialog must not open for the old conversation');
    assert.deepEqual(calls.filter(c=>c[1].endsWith('/roadmap/link')),[]);
    await ctx.close();
    // A hash change while the dialog is open closes it and clears its state.
    const second=await open(browser,width,{});
    await openPanel(second.page);
    await second.page.click('#roadmap-link-open');
    await second.page.waitForSelector('#roadmap-link[open]');
    await second.page.evaluate(()=>{location.hash='#/m/chat-m5';});
    await second.page.waitForFunction(()=>!document.querySelector('#roadmap-link').open);
    assert.deepEqual(second.calls.filter(c=>c[1].endsWith('/roadmap/link')),[]);
    await second.ctx.close();
    console.log(`PASS ${width}px link dialog is bound to its conversation`);
   }
   // 11. Double submit sends one POST; a sync error from another mission never leaks across.
   {
    let release;const gate=new Promise(r=>release=r);
    const linked={...structuredClone(base),state:'in_sync',linked:true,authority_mission_id:'m4',
      link:{authority_mission_id:'m4',plan_version:2,plan_hash:HASH_P,approved_hash:HASH_S,plan_repository:'example-org/client-ops',repository_verification:'declared',audit:[]}};
    const {ctx,page,calls,world}=await open(browser,width,{});
    world.link={linked:true,preview:linked};
    world.gate['/api/chat/missions/chat-m4/roadmap/link']=gate;
    await openPanel(page);
    await page.click('#roadmap-link-open');
    await page.check('#roadmap-ack');
    await page.click('#roadmap-link-submit');
    assert.equal(await page.locator('#roadmap-ack').isDisabled(),true,'controls locked while the request is in flight');
    await page.dispatchEvent('#roadmap-link-form','submit');
    release();
    await page.waitForFunction(()=>!document.querySelector('#roadmap-link').open);
    assert.equal(calls.filter(c=>c[1].endsWith('/roadmap/link')).length,1);
    await ctx.close();
    const other=await open(browser,width,{syncStatus:200});
    let fail;const hold=new Promise(r=>fail=r);
    other.world.gate['/api/chat/missions/chat-m4/roadmap/sync']=hold;
    other.world.sync={synced:false,error:'denied',preview:other.world.preview};
    await openPanel(other.page);
    await other.page.click('#roadmap-sync');
    await other.page.evaluate(()=>{location.hash='#/m/chat-m5';});
    await other.page.waitForFunction(()=>document.getElementById('title').textContent==='Otra conversación');
    fail();
    await other.page.waitForTimeout(300);
    assert.ok(!(await other.page.textContent('#roadmap')).includes('rechazó el acceso'),'result of another conversation must not show');
    await other.ctx.close();
    console.log(`PASS ${width}px double submit and cross-conversation results`);
   }
   // Ignore a link result when the user has opened a new dialog.
   {
    let release;
    const path='/api/chat/missions/chat-m4/roadmap/link';
    const {ctx,page,world}=await open(browser,width,{});
    world.gate[path]=new Promise(resolve=>{release=resolve;});
    world.link={linked:true,preview:{...structuredClone(base),state:'in_sync',linked:true}};
    await openPanel(page);
    await page.click('#roadmap-link-open');
    await page.waitForSelector('#roadmap-link[open]');
    await page.check('#roadmap-ack');
    const sent=page.waitForRequest(req=>new URL(req.url()).pathname===path);
    await page.click('#roadmap-link-submit');
    await sent;
    await page.evaluate(()=>{location.hash='#/m/chat-m5';});
    await page.waitForFunction(()=>document.getElementById('title').textContent==='Otra conversación');
    await page.evaluate(()=>{location.hash='#/m/chat-m4';});
    await page.waitForFunction(title=>document.getElementById('title').textContent===title,mission.title);
    await openPanel(page);
    await page.click('#roadmap-link-open');
    await page.waitForSelector('#roadmap-link[open]');
    await page.check('#roadmap-ack');
    const received=page.waitForResponse(response=>new URL(response.url()).pathname===path);
    release();
    await (await received).finished();
    await page.waitForTimeout(100);
    assert.equal(await page.locator('#roadmap-link[open]').count(),1);
    assert.equal(await page.locator('#roadmap-ack').isChecked(),true);
    await ctx.close();
    console.log(`PASS ${width}px stale link response leaves the new dialog intact`);
   }
   // 12. Header stays usable at this width even with halt/retry visible.
   {
    const failed={...mission,state:'failed',label:'Fallida'};
    const {ctx,page}=await open(browser,width,{mission:failed});
    await page.waitForSelector('#retry:not([hidden])');
    const {boxes,inner}=await page.evaluate(()=>({inner:window.innerWidth,boxes:[...document.querySelectorAll('.top-actions > :not([hidden])')].map(e=>{const r=e.getBoundingClientRect();return [e.id,r.left,r.right,r.width];})}));
    for(const [id,left,right] of boxes)assert.ok(left>=0&&right<=inner,`${id} clipped (${left}..${right} of ${inner})`);
    const title=await page.evaluate(()=>document.getElementById('title').getBoundingClientRect().width);
    assert.ok(title>=40,`title width ${title}`);
    await ctx.close();
    console.log(`PASS ${width}px header with roadmap button and retry`);
   }

   // 13. No plan declares this repository: nothing can be linked; legacy links show their weaker evidence.
   {
    const {ctx,page,world}=await open(browser,width,{});
    world.options={...structuredClone(options),candidates:options.candidates.filter(c=>c.link_blocker)};
    await openPanel(page);
    await page.click('#roadmap-link-open');
    await page.waitForSelector('#roadmap-link[open]');
    assert.ok((await page.textContent('#roadmap-link-empty')).includes('Ninguna misión declara el repositorio'));
    assert.equal(await page.locator('#roadmap-authority').isDisabled(),true);
    await page.check('#roadmap-ack',{force:true}).catch(()=>{});
    assert.equal(await page.locator('#roadmap-link-submit').isDisabled(),true);
    await page.click('#roadmap-link-cancel');
    await ctx.close();
    const legacy={...structuredClone(base),state:'in_sync',linked:true,authority_mission_id:'m4',
      link:{authority_mission_id:'m4',plan_version:1,plan_hash:HASH_P,approved_hash:HASH_S,plan_repository:null,repository_verification:null,audit:[]}};
    const second=await open(browser,width,{preview:legacy});
    await openPanel(second.page);
    const text=await second.page.textContent('#roadmap');
    assert.ok(text.includes('no declarado (vínculo anterior)')&&text.includes('Sin prueba'));
    assert.ok(!text.includes('Declarado en el plan. No verificado'));
    await second.ctx.close();
    console.log(`PASS ${width}px undeclared/foreign plans are not linkable; legacy links show weaker evidence`);
   }
  }
 } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exit(1);});
