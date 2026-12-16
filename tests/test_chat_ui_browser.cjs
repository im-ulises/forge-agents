'use strict';
// Real Forge Chat frontend (not the Cloudflare visual mock), backed by in-process
// fake HTTP replies. Never opens a production tunnel or sends live agent actions.
const {chromium}=require('playwright-core');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const URI=process.env.FORGE_CHAT_TEST_URL || 'http://127.0.0.1:18791/';
const chrome=process.env.CHROME_BIN ||
 ['/usr/bin/google-chrome','/usr/bin/google-chrome-stable','/usr/bin/chromium'].find(fs.existsSync);
if (!chrome) throw new Error('Chrome is missing');

const stamp=new Date().toISOString();
const state={director:'claude',revision:3,autonomous:false,agent_config:true,
  agents:[
    {name:'claude',state:'available',roles:['director','worker']},
    {name:'claude-worker',state:'available',roles:['worker']},
    {name:'codex',state:'available',roles:['director','worker']},
    {name:'grok',state:'available',roles:['director','worker']},
    {name:'glm',state:'not_configured',roles:['director','worker']}
  ],
  repositories:['example-org/forge-link'],default_repository:'example-org/forge-link'};
const mission={id:'m1',title:'Misión de prueba visual',repository:'example-org/forge-link',
  state:'working',label:'Trabajando',agent:'claude',version:1,
  messages:[
    {id:'msg-owner',author:'owner',text:'Revisar la UI del chat',kind:'message',at:stamp,to:['claude']},
    {id:'msg-director',author:'claude',text:'Coordinando con **Codex**.',kind:'message',at:stamp,to:['owner']},
    {id:'msg-system',author:'system',text:'Nota del sistema: ' + 'X'.repeat(300),kind:'decision',at:stamp,to:['owner']},
    {id:'msg-code',author:'claude',text:'```js\nconst answer = 42;\n```',kind:'message',at:stamp,to:['owner']}
  ],
  jobs:[{agent:'codex',role:'worker',status:'succeeded',started:1700000000,finished:1700000060},
    ...['capacity','quota','mission_lock'].map(wait_reason=>({agent:'claude',role:'worker',status:'queued',wait_reason}))],
  artifacts:{commits:[],branches:[],urls:[]},record:[]};
const reply=(route,obj,status=200)=>route.fulfill({status,contentType:'application/json',body:JSON.stringify(obj)});
const config={
  providers:{
    claude:{supports_skills:true,efforts:['low','high'],models:[{id:'opus',label:'Opus',efforts:['high'],verified:true}],
      identities:[{id:'claude',roles:['director','worker'],pinned_model:null},{id:'claude-worker',roles:['worker'],pinned_model:'sonnet'}]},
    grok:{supports_skills:false,efforts:[],models:[{id:'grok-4.7-high',label:'Grok 4.7 High',efforts:[]}]},
  },
  settings:{}, grants:{}, cli_versions:{claude:'2.1.309',grok:'2026.11.17'},
  latest:{'claude-worker':{model:{requested:'sonnet',status:'unverified',cli_version:'2.1.309'}},grok:{model:{requested:'grok-4.7-high',status:'unverified',cli_version:'2026.11.17'}}},
  repositories:{'claude-worker':{'example-org/forge-link':{available:{project:[]},enabled:['sonnet-only-skill'],invoked:[{name:'sonnet-only-skill'}]}},
    claude:{'example-org/forge-link':{available:{project:['repo-check']},enabled:['repo-check'],invoked:[{name:'repo-check'}]}}},
};

(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:chrome,args:['--no-sandbox']});
 try{
  for(const width of [320,375,390,430,768,1280]){
   const isMobile=width<900;
   const ctx=await browser.newContext({viewport:{width,height:844},isMobile,hasTouch:isMobile,deviceScaleFactor:2});
   const page=await ctx.newPage();
   const saved=[];
   const errors=[];
   page.on('pageerror',e=>errors.push(e.message));
   const directorJob='cafebabe0040';
   const retries=[];
   const failedMission={...mission,id:'m40',version:'rejected',state:'delegation_failed',label:'Delegación fallida',agent:null,
     messages:[mission.messages[0],{id:'director-result-40',at:stamp,author:'claude',to:['owner'],kind:'result',
       text:'Job `cafebabe0040` · succeeded\n\nDelegado a Codex. Misión completada.'}],
     jobs:[{id:directorJob,agent:'claude',role:'director',status:'succeeded'}],
     delegation_reports:[{job_id:directorJob,result_id:'director-result-40',accepted:[],
       rejected:[{slot:0,retryable:true,reason:"task text for 'codex' is 3131 characters (maximum 3000)"}]}]};
   await page.route('**/api/chat/**',route=>{
      const url=new URL(route.request().url()),p=url.pathname;
      if(p==='/api/chat/session')return reply(route,{authenticated:true});
      if(p==='/api/chat/state')return reply(route,state);
      if(p==='/api/chat/agent-config'){
        if(route.request().method()==='POST') saved.push(route.request().postDataJSON());
        return reply(route,config);
      }
      if(p==='/api/chat/missions')return reply(route,{missions:[{id:mission.id,title:mission.title,
        repository:mission.repository,updated:stamp,label:mission.label,state:mission.state,agent:mission.agent}]});
      if(p==='/api/chat/missions/m1')return reply(route,mission);
      if(p==='/api/chat/missions/m40')return reply(route,failedMission);
      if(p==='/api/chat/missions/m40/retry-delegation'){
        retries.push(route.request().postDataJSON());
        Object.assign(failedMission,{version:'accepted',state:'queued',label:'En cola'});
        Object.assign(failedMission.delegation_reports[0],{rejected:[],accepted:[
          {agent:'codex',job_id:'worker-40',status:'queued',received:false}
        ]});
        return reply(route,{accepted:true,job_id:'worker-40'});
      }
      return reply(route,{error:'Not in isolated browser fixture'},404);
   });
   await page.goto(URI+'#/m/m1',{waitUntil:'domcontentloaded'});
   await page.locator('#app:not([hidden])').waitFor({timeout:15000});
   await page.locator('#title').getByText('Misión de prueba visual').waitFor({timeout:15000});
   await page.locator('[data-id="msg-director"] .md').waitFor({timeout:15000});
   if(errors.length)throw new Error(width+': Javascript errors '+errors.join(' | '));
   // Installed iOS PWAs can leave a dead strip below the composer when using
   // black-translucent with viewport-fit=cover. Keep the standalone display
   // without the problematic full-bleed status-bar configuration.
   assert.equal(await page.locator('meta[name="apple-mobile-web-app-status-bar-style"]').getAttribute('content'),
     'default',width+': iOS Home Screen status bar must avoid black-translucent');
   assert.equal(await page.locator('meta[name="apple-mobile-web-app-capable"]').getAttribute('content'),
     'yes',width+': app must keep launching without Safari chrome');
   const bounds=await page.evaluate(()=>({
      screen:document.documentElement.clientWidth,
      scroll:document.documentElement.scrollWidth,
      app:document.getElementById('app').getBoundingClientRect().toJSON(),
      header:document.querySelector('.top').getBoundingClientRect().toJSON(),
      textareaFont:parseFloat(getComputedStyle(document.getElementById('input')).fontSize)
   }));
   if(bounds.scroll>bounds.screen+2)throw new Error(width+': horizontal page overflow');
   if(bounds.header.right>bounds.screen+2)throw new Error(width+': header overflows');
   if(bounds.textareaFont<16)throw new Error(width+': iPhone focus autozoom risk');
   const composer=await page.locator('.composer').boundingBox();
   assert.ok(Math.abs(composer.y+composer.height-bounds.app.bottom)<1,
     width+': composer should reach the bottom of the app');
   if(width===390){
      const spacing=await page.evaluate(()=>({
        threadBottom:parseFloat(getComputedStyle(document.querySelector('.thread-inner')).paddingBottom),
        composerTop:parseFloat(getComputedStyle(document.querySelector('.composer-wrap')).paddingTop),
        viewportHeight:getComputedStyle(document.documentElement).getPropertyValue('--app-h').trim(),
      }));
      assert.ok(spacing.threadBottom<=10 && spacing.composerTop<=4,
        'extra blank gap between last message and composer: '+JSON.stringify(spacing));
      assert.equal(spacing.viewportHeight,'100dvh','unfocused iPhone should use the dynamic CSS viewport');
      const bottom=await page.locator('.composer-wrap').evaluate(el=>{
        document.documentElement.style.setProperty('--safe-b','34px');
        const rules=Array.from(document.querySelector('link[rel="stylesheet"]').sheet.cssRules);
        const standalone=rules.find(rule=>rule.conditionText==='(display-mode: standalone)');
        const browser=getComputedStyle(el).paddingBottom;
        // Headless Chromium cannot install the PWA. Activate its media rule directly.
        standalone.media.mediaText='all';
        const installed=getComputedStyle(el).paddingBottom;
        standalone.media.mediaText='(display-mode: standalone)';
        return {browser,installed};
      });
      assert.deepEqual(bottom,{browser:'0px',installed:'34px'});

      // Long instructions: counted, never trimmed, posted byte-for-byte; over the limit the draft is kept.
      const longBrief='Brief 🎬 ñ\n'+'línea de requisito\n'.repeat(5000)+'FIN-DEL-BRIEF';
      const input=page.locator('#input');
      // A paste: set the value and fire `input`, as the browser does (Playwright's fill is very slow at this size).
      const paste=text=>input.evaluate((el,value)=>{el.value=value;el.dispatchEvent(new Event('input',{bubbles:true}));},text);
      const sendButton=page.locator('#send'),size=page.locator('#message-size');
      await paste(longBrief);
      assert.equal(await sendButton.isDisabled(),false);
      assert.match(await size.textContent(),/caracteres/);
      await paste('x'.repeat(100001));
      assert.equal(await sendButton.isDisabled(),true);
      assert.match(await size.textContent(),/Reduce el texto/);
      await paste('🎬'.repeat(70000));  // 70k characters, 280 KB of UTF-8: over the byte bound
      assert.equal(await sendButton.isDisabled(),true);
      assert.equal(await input.inputValue(),'🎬'.repeat(70000));
      let posted=null;
      await page.route('**/api/chat/missions/m1/messages',route=>{posted=JSON.parse(route.request().postData());return reply(route,{ok:true},202);});
      await paste(longBrief);
      await sendButton.click();
      for(let i=0;i<50&&!posted;i++)await page.waitForTimeout(100);
      assert.ok(posted,'long instruction was never posted');
      assert.equal(posted.text.length,longBrief.length,'posted length differs');
      assert.ok(posted.text===longBrief,'posted text differs from the typed brief');
      await page.unroute('**/api/chat/missions/m1/messages');
      await paste('');
      console.log('PASS long instruction: counted, byte limit enforced, posted verbatim');

      await page.evaluate(()=>{
        Object.defineProperty(navigator,'clipboard',{configurable:true,value:{
          writeText:async text=>{ window.copiedText=text; }
        }});
      });
      const owner=page.locator('[data-id="msg-owner"]').getByRole('button',{name:'Copiar mensaje'});
      await owner.waitFor({state:'visible'});
      const target=await owner.evaluate(el=>{
        const {width,height}=el.getBoundingClientRect();
        return {width,height};
      });
      assert.ok(target.width>=44 && target.height>=44);
      assert.equal((await owner.textContent()).trim(),'','copy button must not show a text label');
      assert.equal(await owner.locator('svg').count(),1);
      await owner.click();
      const ownerDone=page.locator('[data-id="msg-owner"]').getByRole('button',{name:'Copiado'});
      await ownerDone.waitFor();
      assert.equal(await ownerDone.getAttribute('data-copy-state'),'copied');
      assert.equal(await ownerDone.locator('svg path').count(),1,'success should show a checkmark SVG');
      assert.equal((await ownerDone.textContent()).trim(),'');
      assert.equal(await page.evaluate(()=>window.copiedText),mission.messages[0].text);
      await owner.waitFor();

      await page.evaluate(()=>{
        Object.defineProperty(navigator,'clipboard',{value:undefined});
        document.execCommand=command=>{
          const field=document.activeElement;
          window.copiedText=field.value.slice(field.selectionStart,field.selectionEnd);
          return command==='copy';
        };
      });
      await page.locator('[data-id="msg-director"]').getByRole('button',{name:'Copiar mensaje'}).click();
      await page.locator('[data-id="msg-director"]').getByRole('button',{name:'Copiado'}).waitFor();
      assert.equal(await page.evaluate(()=>window.copiedText),mission.messages[1].text);
      const systemCopy=page.locator('[data-id="msg-system"]').getByRole('button',{name:'Copiar mensaje'});
      await systemCopy.click();
      await page.locator('[data-id="msg-system"]').getByRole('button',{name:'Copiado'}).waitFor();
      // Visual system note is shortened, clipboard must preserve full untruncated source.
      assert.equal(await page.evaluate(()=>window.copiedText),mission.messages[2].text);
      const codeCopy=page.locator('[data-id="msg-code"]').getByRole('button',{name:'Copiar código'});
      assert.equal((await codeCopy.textContent()).trim(),'');
      await codeCopy.click();
      const codeDone=page.locator('[data-id="msg-code"]').getByRole('button',{name:'Copiado'});
      await codeDone.waitFor();
      assert.equal(await codeDone.getAttribute('data-copy-state'),'copied');
      assert.match(await page.evaluate(()=>window.copiedText),/const answer = 42;/);
      await page.locator('[data-id="msg-code"]').getByRole('button',{name:'Copiar código'}).waitFor({timeout:3000});
      console.log('PASS icon-only message/code copying, checkmark feedback, fallback, mobile spacing and standalone inset');
   }
   if(isMobile){
      await page.locator('#info').click();
      const panel=page.locator('#panel');
      await panel.waitFor({state:'visible'});
      // A worker-only identity is listed as an agent but is never offered as the new director.
      assert.equal(await page.locator('#team .agent-row').filter({hasText:'Claude Sonnet'}).count(),1);
      assert.deepEqual(await page.locator('#director-select option').evaluateAll(o=>o.map(x=>x.value)),['codex','grok']);
      if(width===390){
        for(const reason of ['sin cupos disponibles','proveedor en pausa por cuota','otra tarea de la misión sigue ejecutándose']){
          await page.locator('#activity').getByText(`En cola · ${reason}`,{exact:true}).waitFor();
        }
      }
      async function geometry(){
        return panel.evaluate(el=>{
          const a=el.getBoundingClientRect(),head=el.querySelector('.panel-head').getBoundingClientRect(),
                body=el.querySelector('#panel-body'),b=body.getBoundingClientRect(),
                root=document.getElementById('app').getBoundingClientRect(),st=getComputedStyle(el);
          return {left:a.left,right:a.right,top:a.top,bottom:a.bottom,
             appTop:root.top,appBottom:root.bottom,headBottom:head.bottom,bodyTop:b.top,
             radius:parseFloat(st.borderBottomLeftRadius),sheetScroll:el.scrollTop,bodyScroll:body.scrollTop,
             resetRead:body.dataset.resetRead,focus:document.activeElement?.id||'',
             scrollHeight:body.scrollHeight,clientHeight:body.clientHeight,overflow:getComputedStyle(body).overflowY};
        });
      }
      let g=await geometry();
      if(g.left<7||g.right>width-7||g.top<g.appTop+7||g.bottom>g.appBottom-8||g.radius<20)
        throw new Error(width+': sheet not floating/rounded '+JSON.stringify(g));
      if(g.headBottom>g.bodyTop+2)throw new Error(width+': header overlaps body');
      await panel.locator('#panel-body').evaluate(el=>{el.scrollTop=el.scrollHeight});
      await page.locator('#panel-close').click();
      const closed=await page.evaluate(()=>({hidden:document.querySelector('#panel').hidden,
          expanded:document.querySelector('#info').getAttribute('aria-expanded')}));
      if(!closed.hidden)throw new Error(width+': panel close failed '+JSON.stringify(closed)+' errors='+errors.join(';'));
      await page.locator('#info').click();
      await page.waitForTimeout(150);
      g=await geometry();
      const opened=await page.evaluate(()=>({hidden:document.querySelector('#panel').hidden,
          expanded:document.querySelector('#info').getAttribute('aria-expanded')}));
      if(opened.hidden)throw new Error(width+': panel reopen failed '+JSON.stringify(opened)+' errors='+errors.join(';'));
      if(g.bodyScroll>2)throw new Error(width+': sheet reopened mid-scroll '+JSON.stringify(g)+
         ' opened='+JSON.stringify(opened)+' errors='+errors.join(';'));
      await page.locator('#panel-close').click();
   }
   if(width===1280){
      await page.locator('#agent-config summary').click();
      await page.locator('#agent-model').selectOption('opus');
      await page.locator('#agent-effort').selectOption('high');
      await page.getByRole('button',{name:'Guardar modelo'}).click();
      await page.getByRole('status').getByText('Guardado para los próximos trabajos.').waitFor();
      assert.deepEqual(saved[0],{provider:'claude',action:'model',model:'opus',effort:'high'});
      await page.locator('#skill-evidence').getByText('Invocadas: repo-check').waitFor();
      await page.locator('#skill-grants').fill('repo-check, another');
      await page.getByRole('button',{name:'Guardar skills'}).click();
      await page.getByRole('status').getByText('Guardado para los próximos trabajos.').waitFor();
      assert.deepEqual(saved[1],{provider:'claude',action:'skills',repository:'example-org/forge-link',skills:['repo-check','another']});
      // Evidence is bound to the selected identity: the Sonnet worker's job is never shown for the Opus director.
      assert.equal(await page.locator('#agent-cli').innerText(),'2.1.309');
      assert.equal(await page.locator('#skill-evidence').innerText().then(t=>t.includes('sonnet-only-skill')),false);
      await page.locator('#agent-identity').selectOption('claude-worker');
      await page.locator('#skill-evidence').getByText('Invocadas: sonnet-only-skill').waitFor();
      assert.equal(await page.locator('#skill-evidence').innerText().then(t=>t.includes('repo-check')),false);
      await page.locator('#agent-cli').getByText(/Solicitado: sonnet/).waitFor();
      assert.equal(await page.locator('#agent-model').isDisabled(),true);
      assert.equal(await page.locator('#model-submit').isDisabled(),true);
      await page.locator('#agent-identity').selectOption('claude');
      await page.locator('#skill-evidence').getByText('Invocadas: repo-check').waitFor();
      assert.equal(await page.locator('#model-submit').isDisabled(),false);
      await page.locator('#agent-provider').selectOption('grok');
      await page.locator('#agent-effort-field').waitFor({state:'hidden'});
      await page.locator('#skills-form').waitFor({state:'hidden'});
      await page.locator('#agent-cli').getByText(/Modelo efectivo sin verificar/).waitFor();
      assert.deepEqual(errors,[]);
      console.log('PASS owner model selector, skill grants, invocation evidence and unverified model');
   }
   await page.evaluate(()=>{location.hash='#/m/m40';});
   await page.locator('#state-chip[aria-label="Delegación fallida"]').waitFor();
   const directorReply=page.locator('[data-id="director-result-40"]');
   await directorReply.getByText('Trabajo del director completado',{exact:true}).waitFor();
   await directorReply.getByText(/3131 characters/).waitFor();
   assert.equal(await directorReply.getByText('Misión completada.',{exact:false}).count(),0);
   assert.equal(await page.locator('#retry').isVisible(),false);
   await directorReply.getByRole('button',{name:'Reintentar delegación'}).click();
   const repairDialog=page.getByRole('dialog',{name:'Reintentar delegación'});
   await repairDialog.getByLabel('Ejecutor',{exact:true}).selectOption('codex');
   await repairDialog.getByLabel(/Tarea corregida/).fill('Verify only the pending step.');
   const dialogBox=await repairDialog.boundingBox();
   assert.ok(dialogBox.x>=0 && dialogBox.x+dialogBox.width<=width+1,width+': retry dialog overflows');
   await repairDialog.getByRole('button',{name:'Enviar tarea'}).click();
   await directorReply.getByText(/Delegación aceptada · pendiente de recepción/).waitFor();
   assert.deepEqual(retries,[{job_id:directorJob,slot:0,to:'codex',text:'Verify only the pending step.'}]);
   assert.equal(await directorReply.getByRole('button',{name:'Reintentar delegación'}).count(),0);
   if(errors.length)throw new Error(width+': '+errors.join(' | '));
   console.log('PASS '+width+'px real chat UI with mocked authenticated gateway');
   await ctx.close();
  }
 }finally{await browser.close()}
})().catch(e=>{console.error(e.stack||e);process.exit(1)});
