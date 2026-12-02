"use strict";
async function openSettingsFor(page,selector){
  const control=page.locator(selector);
  if(["#workspace-view","#task-order"].includes(selector) && !await control.isVisible()){
    const back=page.locator("#task-list-back");
    if(await back.isVisible())await back.click();
  }
  if(!await control.isVisible())await page.locator("#view-settings-toggle").click();
  await control.waitFor({state:"visible"});
  return control;
}
async function closeSettings(page){
  const dialog=page.locator("#workspace-dialog");
  if(await dialog.count() && await dialog.isVisible())await page.locator("#workspace-close").click();
}
async function selectControl(page,selector,value){
  const control=await openSettingsFor(page,selector);
  await control.selectOption(value);
  await closeSettings(page);
}
// All HTTP requests are intercepted. This suite never contacts a live WebCodex service.
const assert=require("node:assert/strict");
const fs=require("node:fs");
const os=require("node:os");
const path=require("node:path");
const {performance}=require("node:perf_hooks");
const {chromium}=require(process.env.WEBCODEX_PLAYWRIGHT||"playwright");
const root=path.resolve(__dirname,"..");
const html=fs.readFileSync(process.env.WEBCODEX_TEST_HTML||path.join(root,"src/webcodex/management.html"),"utf8");
const baseline=process.env.WEBCODEX_BASELINE_HTML?fs.readFileSync(process.env.WEBCODEX_BASELINE_HTML,"utf8"):null;
const output=process.env.WEBCODEX_UI_EVIDENCE||fs.mkdtempSync(path.join(os.tmpdir(),"webcodex-reliability-"));
fs.mkdirSync(output,{recursive:true});
const ORIGIN="http://dashboard-reliability.test",now=Date.now()/1000;
const checks=[],measurements=[],failures=[];
let current=null,caseName="startup";
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
const cmp=(a,b)=>a<b?-1:a>b?1:0;
const ident=t=>t.source_id+"/"+t.id;
const clone=value=>JSON.parse(JSON.stringify(value));
async function until(fn,message,timeout=12000){
 const started=performance.now();
 for(;;){const value=await fn();if(value)return value;if(performance.now()-started>timeout)throw new Error(message);await sleep(20);}
}
function task(index,extra={}){
 const id=String(index).padStart(3,"0"),source=extra.source_id||"local";
 const plan=[{step:"確認需求",status:"completed"},{step:"執行驗證 "+id,status:"in_progress"},{step:"整理交付",status:"pending"}];
 return {id:"task-"+id,source_id:source,source_label:source==="local"?"ll1":"Windows",environment_label:source==="local"?"ll1":"Windows",runner:"local",project:["alpha","atlas","kaggle","webcodex","proposal"][index%5],title:"任務 "+id+" · "+["建置快取與索引","跨平台執行器回歸","行動工作台改版","資料集評分","模型服務修正"][index%5],summary:"執行驗證，整理可用成果。",status:"active",state:"ready",archived:false,runner_online:true,created_at:now-index*100,started_at:now-index*100,updated:now-index*10,jobs:[],processes:[],unanswered_operator_questions:false,liveness:{observed_at:now,runner_last_seen:now,conversation:{finished_at:now-index*10},work:{running_count:0,pending_count:0}},plan,plan_progress:{completed:1,total:3,current_step:"執行驗證 "+id,reported_at:now-index*10},...extra};
}
const tasks=n=>Array.from({length:n},(_,i)=>task(i+1));
const unfinished=t=>!t.archived&&t.status!=="completed";
const attention=t=>unfinished(t)&&(Boolean(t.unanswered_operator_questions)||["waiting_operator","pending_approval","project_changed"].includes(t.state)||t.jobs.some(j=>j.status==="pending_approval"));
const active=t=>unfinished(t)&&(t.jobs.some(j=>["queued","running"].includes(j.status))||t.processes.some(p=>p.status==="running"&&t.runner_online&&p.observed_at&&now-p.observed_at<=90));
const unconfirmed=t=>unfinished(t)&&t.processes.some(p=>p.status==="running"&&(!t.runner_online||!p.observed_at||now-p.observed_at>90));
function fixture100(){
 const list=tasks(100);
 for(const [index,state] of [[2,"waiting_operator"],[13,"pending_approval"],[42,"waiting_operator"],[70,"pending_approval"],[97,"waiting_operator"]]){
  const t=list[index-1];t.state=state;t.unanswered_operator_questions=state==="waiting_operator";t.jobs=state==="pending_approval"?[{id:"approval-"+index,status:"pending_approval"}]:[];
 }
 list[99].title="Unique Deep Local Target";list[99].project="zz-last-project";
 return list;
}
function sortRows(rows,order){
 const rank=t=>t.archived?4:t.status==="completed"?3:active(t)?0:attention(t)?1:2;
 return rows.sort((a,b)=>{
  const final=(b.created_at||0)-(a.created_at||0)||cmp(ident(a),ident(b));
  if(order==="project")return cmp(a.project.toLowerCase(),b.project.toLowerCase())||cmp(a.title.toLowerCase(),b.title.toLowerCase())||final;
  if(order==="title")return cmp(a.title.toLowerCase(),b.title.toLowerCase())||cmp(a.project.toLowerCase(),b.project.toLowerCase())||final;
  if(order==="created")return final;
  return rank(a)-rank(b)||(b.liveness.conversation.finished_at||b.updated)-(a.liveness.conversation.finished_at||a.updated)||b.updated-a.updated||cmp(ident(a),ident(b));
 });
}
async function scenario(browser,{rows=tasks(25),width=1400,colorScheme="light",markup=html,legacy=[]}={}){
 const sourceIds=[...new Set(rows.map(t=>t.source_id))];if(!sourceIds.length)sourceIds.push("local");
 const defs=sourceIds.map(id=>({id,label:id==="local"?"ll1":"Windows",runner_labels:{},can_update_tasks:true}));
 const context=await browser.newContext({viewport:{width,height:900},locale:"zh-TW",timezoneId:"Asia/Taipei",hasTouch:width===390,isMobile:width===390,colorScheme});
 const page=await context.newPage(),calls=[],errors=[],network=[],holds=[];
 page.setDefaultTimeout(12000);
 page.on("pageerror",error=>errors.push(error.message));
 page.on("request",request=>network.push(request.url()));
 const fixture={tasks:clone(rows),offline:new Set(),legacy:new Set(legacy)};
 const hold=predicate=>{
  let release,markSeen;
  const h={predicate,used:false,released:false,completed:false,seen:new Promise(r=>markSeen=r),gate:new Promise(r=>release=r)};
  h.release=()=>{h.released=true;release();};h.markSeen=markSeen;holds.push(h);return h;
 };
 await page.route("**/*",async route=>{
  const request=route.request(),url=new URL(request.url()),p=url.pathname;
  if(url.origin!==ORIGIN)return route.abort("blockedbyclient");
  if(p==="/manage")return route.fulfill({contentType:"text/html; charset=utf-8",body:markup});
  const source=/\/sources\/([^/]+)\//.exec(p)?.[1]||"local";
  const call={path:p,source,method:request.method(),query:Object.fromEntries(url.searchParams),started:performance.now(),completed:false};calls.push(call);
  const answer=async(data,status=200)=>{
   try{await route.fulfill({json:data,status});}catch(e){if(!/closed|disposed|canceled|cancelled|Invalid|fulfilled|interception/i.test(String(e)))throw e;}
   finally{call.completed=true;call.elapsedMs=performance.now()-call.started;}
  };
  if(p.endsWith("/session"))return answer({authenticated:true,password_enabled:true,owner:"qa-owner"});
  if(p.endsWith("/sources"))return answer({sources:defs,preference_scope:"qa-owner"});
  if(p.endsWith("/connections"))return answer({incidents:[],sources:[],availability:[],observed_at:now});
  if(p.endsWith("/refresh"))return answer({updates:[],observed_at:now});
  const pool=clone(fixture.tasks.filter(t=>t.source_id===source));
  if(p.endsWith("/state")){
   const q=(url.searchParams.get("q")||"").trim().toLowerCase(),state=url.searchParams.get("state")||"unfinished",archived=url.searchParams.get("archived")||"active";
   const project=url.searchParams.get("project"),runner=url.searchParams.get("runner"),environment=url.searchParams.get("environment");
   const scoped=pool.filter(t=>(!project||t.project===project)&&(!runner||t.runner===runner)&&(!environment||t.environment_label===environment));
   const ids=url.searchParams.has("ids")?JSON.parse(url.searchParams.get("ids")):null;
   const fields=t=>[t.id,t.title,t.project,t.runner,t.summary].join(" ").toLowerCase();
   const filtered=sortRows(scoped.filter(t=>(!ids||ids.includes(t.id))&&(!q||q.split(/\s+/).every(term=>fields(t).includes(term)))&&(archived==="all"||Boolean(t.archived)===(archived==="archived"))&&(state==="all"||state==="unfinished"&&t.status!=="completed"||state==="active"&&active(t)||state==="attention"&&attention(t)||state==="unconfirmed"&&unconfirmed(t)||state==="completed"&&t.status==="completed")),url.searchParams.get("order"));
   const limit=Number(url.searchParams.get("window")||60),offset=Number(url.searchParams.get("offset")||0);
   const counts={unfinished:scoped.filter(unfinished).length,attention:scoped.filter(attention).length,active:scoped.filter(active).length,unconfirmed:scoped.filter(unconfirmed).length};
   const result={tasks:filtered.slice(offset,offset+limit),total_count:filtered.length,next_offset:filtered.length>offset+limit?offset+limit:null,...(!fixture.legacy.has(source)?{scope_counts:counts}:{}),projects:[...new Set(pool.map(t=>t.project))].sort().map(project=>({runner:"local",project,environment_label:source==="local"?"ll1":"Windows"})),runners:[{id:"local",online:true,last_seen:now}],observed_at:now};
   const h=holds.find(h=>!h.used&&h.predicate(call));if(h){h.used=true;h.call=call;h.markSeen(call);await h.gate;}
   try{return await answer(fixture.offline.has(source)?{error:"合成來源離線"}:result,fixture.offline.has(source)?503:200);}finally{if(h)h.completed=true;}
  }
  const match=/\/tasks\/([^/]+)(?:\/(handoff))?$/.exec(p),t=match&&pool.find(t=>t.id===decodeURIComponent(match[1]));
  if(t&&match[2])return answer({handoff:{summary:t.summary,plan:t.plan,unread_outputs:[]},continuation_prompt:"Continue "+t.id});
  if(t)return answer({...t,outputs:[],errors:[],observed_at:now});
  return answer({error:"Unexpected fixture route "+p},404);
 });
 const waitIdle=async()=>page.waitForFunction(()=>!document.getElementById("dashboard")?.hidden&&!document.getElementById("refresh")?.disabled&&!/讀取中/.test(document.getElementById("results")?.textContent||""));
 const rowsNow=()=>page.locator("#tasks .task").evaluateAll(rows=>rows.filter(r=>r.getClientRects().length).map(r=>r.dataset.source+"/"+r.dataset.task));
 const waitRows=async(expected,timeout=12000)=>until(async()=>{const actual=await rowsNow();return JSON.stringify(actual.slice().sort())===JSON.stringify(expected.slice().sort());},"visible task identities did not match "+expected,timeout);
 const change=async(id,value)=>{
  const before=calls.length;
  if(id==="query")await page.locator("#query").fill(value);else await selectControl(page,"#"+id,value);
  await until(()=>calls.slice(before).some(c=>c.path.endsWith("/state")&&c.completed),"updated query was not requested");
  await waitIdle();
 };
 const screenshot=name=>page.screenshot({path:path.join(output,name+".png"),fullPage:false,animations:"disabled"});
 const start=async(search="")=>{await page.goto(ORIGIN+"/manage"+search);await waitIdle();};
 const finish=async()=>{
  for(const h of holds)h.release();
  assert.deepEqual(errors,[],"no page runtime errors");
  assert.ok(network.every(url=>url.startsWith(ORIGIN+"/")||url.startsWith("data:")),"only synthetic origin requested");
  assert.ok(calls.filter(c=>c.method!=="GET").every(c=>c.method==="POST"&&c.path.endsWith("/refresh")),"no task mutations");
  await context.close();if(current?.page===page)current=null;
 };
 const s={page,context,fixture,calls,errors,network,hold,start,waitIdle,rowsNow,waitRows,change,screenshot,finish};current=s;return s;
}
async function geometry(page){
 return page.evaluate(()=>{
  const selectors=[".app-header","#sources","#filters","#workspace-bar","#work","#task-list","#query","#project-filter","#source-filter","#state-filter","#layout-mode","#attention-shortcut","#task-order"];
  const boxes=Object.fromEntries(selectors.map(s=>{const e=document.querySelector(s),r=e?.getBoundingClientRect();return[s,r?{x:r.x,y:r.y,width:r.width,height:r.height}:null];}));
  const panel=document.getElementById("task-list").getBoundingClientRect(),head=document.querySelector(".list-heading").getBoundingClientRect();
  const rows=[...document.querySelectorAll("#tasks .task")].filter(e=>e.getClientRects().length),first=rows[0]?.getBoundingClientRect();
  const firstScreen=rows.filter(e=>{const r=e.getBoundingClientRect();return r.top>=head.bottom&&r.bottom<=Math.min(innerHeight,panel.bottom);}).length;
  const firstRowStyle=rows[0]?Object.fromEntries(["fontSize","padding","lineHeight"].map(name=>[name,getComputedStyle(rows[0])[name]])):null;
  return{boxes,firstRowHeight:first?.height,firstRowStyle,firstScreen,rootFont:getComputedStyle(document.documentElement).fontSize,mode:document.getElementById("dashboard").dataset.layout,overflow:document.documentElement.scrollWidth>innerWidth};
 });
}
async function check(name,fn){
 if(process.env.WEBCODEX_CASE&&!process.env.WEBCODEX_CASE.split("|").some(p=>name.includes(p)))return;
 caseName=name;
 try{const result=await fn();checks.push(name);if(result)measurements.push({name,...result});console.log("PASS "+name);}
 catch(error){const f={name,error:String(error.stack||error)};failures.push(f);console.error("FAIL "+name+"\n"+error);if(current){await current.screenshot("failure-"+name.replace(/[^a-zA-Z0-9-]/g,"-")).catch(()=>{});const failed=current;await failed.finish().catch(()=>failed.context.close().catch(()=>{}));current=null;}}
}

(async()=>{
 const browser=await chromium.launch({headless:true,...(process.env.WEBCODEX_CHROMIUM?{executablePath:process.env.WEBCODEX_CHROMIUM}:{}),args:["--no-sandbox","--disable-dev-shm-usage","--disable-gpu","--disable-background-networking","--renderer-process-limit=2"]});
 try{
  for(const width of [1400,390]){
   for(const count of [1,10,11,50,51,100,101]){
    await check("scale-"+count+"-"+width,async()=>{
     const s=await scenario(browser,{rows:tasks(count),width});await s.start();
     const expected=count<=10?"focus":count<=50?"overview":"dense";
     await s.page.waitForFunction(mode=>document.getElementById("dashboard").dataset.layout===mode,expected);
     const g=await geometry(s.page);assert.equal(g.overflow,false);assert.equal(g.rootFont,"14.4px");
     if(count===100)await s.screenshot("scale-100-"+width);
     await s.finish();return g;
    });
   }
   await check("attention-shortcut-clears-unrelated-query-"+width,async()=>{
    const s=await scenario(browser,{rows:fixture100(),width});await s.start();
    await s.change("query","Unique Deep Local Target");await s.waitRows(["local/task-100"]);
    assert.match(await s.page.locator("#attention-shortcut").innerText(),/5/);
    await s.page.locator("#attention-shortcut").click();
    await s.waitRows([2,13,42,70,97].map(i=>"local/task-"+String(i).padStart(3,"0")));
    assert.equal(await s.page.locator("#query").inputValue(),"");
    assert.equal(await s.page.locator("#workspace-view").inputValue(),"attention");
    await s.screenshot("attention-queue-"+width);
    const project=JSON.stringify(["local","local","kaggle"]);
    await s.change("project-filter",project);await s.change("query","task-007");await s.waitRows([]);
    assert.match(await s.page.locator("#attention-shortcut").innerText(),/3/);
    await s.page.locator("#attention-shortcut").click();
    await s.waitRows([2,42,97].map(i=>"local/task-"+String(i).padStart(3,"0")));
    assert.equal(await s.page.locator("#project-filter").inputValue(),project,"shortcut retains displayed project scope");
    await s.finish();
   });
   await check("offline-source-keeps-attention-and-known-counts-"+width,async()=>{
    const data=[...tasks(51),...tasks(50).map(t=>task(Number(t.id.slice(-3)),{source_id:"windows"}))];
    for(const t of data.filter(t=>t.source_id==="local"&&["task-002","task-013"].includes(t.id)||t.source_id==="windows"&&t.id==="task-042")){t.state="waiting_operator";t.unanswered_operator_questions=true;}
    const s=await scenario(browser,{rows:data,width});await s.start();await s.page.locator("#attention-shortcut").click();
    const expected=["local/task-002","local/task-013","windows/task-042"];await s.waitRows(expected);
    s.fixture.offline.add("windows");await s.page.locator("#refresh").click();await s.waitIdle();await s.waitRows(expected);
    assert.match(await s.page.locator("#attention-shortcut").innerText(),/3/);
    const stale=s.page.locator('.task[data-source="windows"][data-task="task-042"]');
    assert.match(await stale.innerText(),/待更新/);
    const tag=stale.locator(".task-stale");assert.equal(await tag.isVisible(),true);
    await s.screenshot("offline-attention-"+width);
    s.fixture.offline.delete("windows");
    const resolved=s.fixture.tasks.find(t=>t.source_id==="windows"&&t.id==="task-042");
    resolved.state="ready";resolved.unanswered_operator_questions=false;
    await s.page.locator("#refresh").click();await s.waitIdle();await s.waitRows(["local/task-002","local/task-013"]);
    assert.match(await s.page.locator("#attention-shortcut").innerText(),/2/,"fresh resolved attention replaces stale cached item");
    await s.change("source-filter",JSON.stringify(["local","ll1"]));await s.waitRows(["local/task-002","local/task-013"]);
    assert.match(await s.page.locator("#attention-shortcut").innerText(),/2/);
    await s.finish();
   });
   await check("slow-source-independent-deep-query-"+width,async()=>{
    const s=await scenario(browser,{rows:[...fixture100(),task(1,{source_id:"windows"})],width});await s.start();
    assert.equal((await s.rowsNow()).includes("local/task-100"),false,"target is outside initial loaded page");
    const held=s.hold(c=>c.source==="windows"&&c.path.endsWith("/state"));
    await s.page.locator("#refresh").click();await until(()=>held.used,"held source request was intercepted");
    const countDuring=await s.page.locator("#attention-shortcut").innerText();assert.match(countDuring,/5/);
    const callStart=s.calls.length,start=performance.now();
    await selectControl(s.page,"#source-filter",JSON.stringify(["local","ll1"]));
    await s.page.locator("#query").fill("Unique Deep Local Target");
    await s.waitRows(["local/task-100"],3000);
    const rowMs=performance.now()-start;
    assert.ok(s.calls.slice(callStart).some(c=>c.source==="local"&&c.query.q==="Unique Deep Local Target"),"healthy source received the new search");
    assert.equal(held.released,false);
    await s.page.locator('.task[data-source="local"][data-task="task-100"]').click();
    await s.page.locator("#detail h2").filter({hasText:"Unique Deep Local Target"}).waitFor();
    await s.page.locator("#steps").getByText("執行驗證 100",{exact:false}).waitFor();
    const openMs=performance.now()-start;assert.ok(openMs<3000,"known task query and readable detail under 3 seconds: "+openMs);
    await s.page.clock.install();await s.page.clock.fastForward(30000);
    assert.equal(held.released,false,"Windows response held through 30 seconds of browser time");
    assert.equal(await s.page.locator("#detail h2").innerText(),"Unique Deep Local Target");
    await s.screenshot("slow-source-healthy-query-"+width);
    held.release();await until(()=>held.completed,"held request finished");
    await s.finish();return{rowMs:Math.round(rowMs),openMs:Math.round(openMs),heldBrowserTimeMs:30000};
   });
   await check("legacy-source-counts-select-dense-"+width,async()=>{
    const s=await scenario(browser,{rows:[...tasks(51),...tasks(50).map((t,i)=>task(i+1,{source_id:"windows"}))],legacy:["windows"],width});await s.start();
    await s.page.waitForFunction(()=>document.getElementById("dashboard").dataset.layout==="dense");
    assert.doesNotMatch(await s.page.locator("#attention-shortcut").innerText(),/—/);
    await s.change("query","task-050");assert.equal(await s.page.locator("#dashboard").getAttribute("data-layout"),"dense");
    await s.screenshot("legacy-source-"+width);await s.finish();
   });
   await check("automatic-poll-keeps-focused-identity-and-anchor-"+width,async()=>{
    const s=await scenario(browser,{rows:tasks(100),width});await s.start("?order=activity");
    const target=s.page.locator('.task[data-source="local"][data-task="task-022"]');
    await target.scrollIntoViewIfNeeded();await target.focus();
    const locate=()=>s.page.evaluate(()=>{const e=document.activeElement,r=e.getBoundingClientRect(),h=document.querySelector(".list-heading").getBoundingClientRect();return{id:e.dataset.source+"/"+e.dataset.task,offset:r.top-h.bottom};});
    const before=await locate();
    s.fixture.tasks[0].liveness.conversation.finished_at=now-9999;s.fixture.tasks[0].updated=now-9999;
    await s.page.clock.install();
    for(let i=0;i<3;i++){
     const n=s.calls.length;await s.page.clock.fastForward(10000);
     await until(()=>s.calls.slice(n).some(c=>c.path.endsWith("/state")&&c.completed),"automatic poll requested and finished");
     const after=await locate();assert.equal(after.id,before.id);
     assert.ok(Math.abs(after.offset-before.offset)<=1,"focused task reading position moved "+(after.offset-before.offset)+" px");
    }
    await s.screenshot("automatic-focus-"+width);await s.finish();
   });
   await check("per-source-pagination-keeps-order-and-reading-anchor-"+width,async()=>{
    const data=[...tasks(80).map((t,i)=>({...t,title:"A"+String(i+1).padStart(3,"0")})),...tasks(21).map((t,i)=>task(i+1,{source_id:"windows",title:"B"+String(i+1).padStart(3,"0")}))];
    const s=await scenario(browser,{rows:data,width});await s.start("?order=title");
    assert.equal(await s.page.locator("#task-order option:checked").textContent(),"任務名稱","selected sort label stays compact");
    assert.match(await s.page.locator("#task-order").getAttribute("title"),/各來源內/,"sort control discloses per-source ordering");
    const remote=s.page.locator('.task[data-source="windows"]');
    const before=await remote.evaluateAll(rows=>rows.map(r=>r.dataset.task));
    assert.deepEqual(before,Array.from({length:21},(_,i)=>"task-"+String(i+1).padStart(3,"0")));
    await s.page.locator("#more").click();await s.page.waitForFunction(()=>document.querySelectorAll("#tasks .task").length===101);
    const after=await remote.evaluateAll(rows=>rows.map(r=>r.dataset.task));
    assert.deepEqual(after,before);
    const local=await s.page.locator('.task[data-source="local"]').evaluateAll(rows=>rows.map(r=>r.querySelector("strong").textContent));
    assert.deepEqual(local,Array.from({length:80},(_,i)=>"A"+String(i+1).padStart(3,"0")));
    const all=await s.rowsNow();assert.equal(new Set(all).size,101);
    assert.ok(all.slice(0,80).every(id=>id.startsWith("local/")));assert.ok(all.slice(80).every(id=>id.startsWith("windows/")));
    const first=remote.first();await first.scrollIntoViewIfNeeded();await first.focus();
    const position=()=>first.evaluate(e=>e.getBoundingClientRect().top-document.querySelector(".list-heading").getBoundingClientRect().bottom);
    const anchor=await position();s.fixture.tasks.push(task(81,{title:"A081"}));
    await s.page.clock.install();await s.page.clock.fastForward(10000);
    await until(async()=>(await s.rowsNow()).length===102,"background insertion is visible");
    const moved=(await position())-anchor;assert.ok(Math.abs(moved)<=1,"Windows reading anchor moved "+moved+" px");
    assert.equal(await first.evaluate(e=>document.activeElement===e),true);
    await s.screenshot("source-pagination-"+width);await s.finish();return{remoteFirst:before[0],remoteCount:after.length,allCount:102,anchorChangePx:moved};
   });
   await check("dense-plan-progress-and-long-title-identity-"+width,async()=>{
    const data=tasks(51),prefix="很長但相同的跨平台任務名稱，包含相同的客戶、專案、流程與執行內容，需要從分支辨認 ";
    for(let i=0;i<8;i++){
     const complete=i===0?7:i===1?1:i;
     data[i].title=prefix+"分支 "+(i+1);data[i].plan=Array.from({length:8},(_,j)=>({step:"階段 "+(j+1),status:j<complete?"completed":j===complete?"in_progress":"pending"}));
     data[i].plan_progress={completed:complete,total:8,current_step:"階段 "+(complete+1),reported_at:now-i*10};
    }
    data[8].plan=[];data[8].plan_progress=null;
    const s=await scenario(browser,{rows:data,width});await s.start();
    await s.change("query",prefix);
    assert.equal((await s.rowsNow()).length,8);
    for(let i=1;i<=8;i++){
     const row=s.page.locator('.task[data-task="task-'+String(i).padStart(3,"0")+'"]');
     assert.equal(await row.locator(".task-id").isVisible(),true);
     const id=await row.locator(".task-id").innerText();assert.ok(id.includes(String(i).padStart(3,"0")));
     const clipped=await row.locator(".task-id").evaluate(e=>{const r=e.getBoundingClientRect(),p=e.closest(".task").getBoundingClientRect();return e.scrollWidth>e.clientWidth+1||r.left<p.left||r.right>p.right;});assert.equal(clipped,false,"visible task ID unclipped");
    }
    assert.match(await s.page.locator('.task[data-task="task-001"] .task-progress').innerText(),/7\/8/);
    assert.match(await s.page.locator('.task[data-task="task-002"] .task-progress').innerText(),/1\/8/);
    await s.screenshot("progress-long-titles-"+width);
    await s.change("query","task-009");assert.match(await s.page.locator(".task-progress").innerText(),/未回報/);
    await s.change("query","task-001");
    await s.page.locator('.task[data-task="task-001"]').click();await s.page.locator("#steps .current").waitFor();
    if(await s.page.locator("#close-detail").isVisible())await s.page.locator("#close-detail").click();else await s.page.locator("#task-list-back").click();
    const fresh=s.fixture.tasks.find(t=>t.id==="task-001");
    fresh.plan=[];fresh.plan_progress=null;
    await s.page.locator("#refresh").click();
    await s.page.waitForFunction(()=>document.querySelector('.task[data-task="task-001"] .task-progress')?.textContent.includes("未回報"));
    fresh.plan=Array.from({length:8},(_,i)=>({step:"新階段 "+(i+1),status:i===0?"completed":i===1?"in_progress":"pending"}));
    fresh.plan_progress={completed:1,total:8,current_step:"新階段 2",reported_at:now+1};
    await s.page.locator("#refresh").click();
    await s.page.waitForFunction(()=>document.querySelector('.task[data-task="task-001"] .task-progress')?.textContent.includes("1/8"));
    assert.doesNotMatch(await s.page.locator('.task[data-task="task-001"] .task-progress').innerText(),/7\/8/);
    await s.finish();
   });
   for(let trial=1;trial<=3;trial++)await check("timed-100-task-attention-and-known-task-"+width+"-trial-"+trial,async()=>{
    const data=fixture100(),s=await scenario(browser,{rows:data,width});await s.start();
    const expected=[2,13,42,70,97].map(i=>"local/task-"+String(i).padStart(3,"0"));
    const start=performance.now();await s.page.locator("#attention-shortcut").click();await s.waitRows(expected);
    const reasons=await s.page.locator("#tasks .task .status").allTextContents();
    assert.equal(reasons.length,5);assert.ok(reasons.every(t=>/等待回覆|等待核准/.test(t)));
    const attentionMs=performance.now()-start;assert.ok(attentionMs<10000,"attention task IDs and reasons readable within 10 seconds");
    await s.screenshot("timed-attention-"+width);
    await s.change("workspace-view","all");
    const searchStart=performance.now();await s.page.locator("#query").fill("Unique Deep Local Target");await s.waitRows(["local/task-100"],3000);
    await s.page.locator('.task[data-task="task-100"]').click();await s.page.locator("#detail h2").filter({hasText:"Unique Deep Local Target"}).waitFor();
    await s.page.locator("#steps").getByText("執行驗證 100",{exact:false}).waitFor();
    const knownTaskMs=performance.now()-searchStart;assert.ok(knownTaskMs<3000,"query to target detail readable within 3 seconds");
    await s.screenshot("timed-known-task-"+width);await s.finish();
    return{taskCount:100,attentionCount:5,attentionMs:Math.round(attentionMs),knownTaskMs:Math.round(knownTaskMs),syntheticApi:true,waits:"observable rendered states; no fixed test sleep included"};
   });
   for(const colorScheme of ["light","dark"]){
    if(baseline)await check("geometry-preserved-"+width+"-"+colorScheme,async()=>{
     const data=fixture100(),a=await scenario(browser,{rows:data,width,colorScheme,markup:baseline});await a.start();const before=await geometry(a.page);await a.screenshot("baseline-"+width+"-"+colorScheme);await a.finish();
     const b=await scenario(browser,{rows:data,width,colorScheme});await b.start();const after=await geometry(b.page);
     assert.equal(after.mode,before.mode,"same automatic layout");
     assert.deepEqual(after.firstRowStyle,before.firstRowStyle,"task typography and padding are unchanged");
     for(const property of ["x","width"])assert.ok(Math.abs(before.boxes["#work"][property]-after.boxes["#work"][property])<=1,"workspace "+property+" preserved");
     assert.ok(after.boxes["#work"].y<=before.boxes["#work"].y-(width===390?100:20),"compact controls reclaim vertical content space");
     assert.equal(after.rootFont,before.rootFont);assert.equal(after.overflow,false);
     assert.ok(after.firstRowHeight<=before.firstRowHeight+1,"task row did not grow");
     assert.ok(after.firstScreen>=before.firstScreen,"first-screen information density preserved");
     await b.screenshot("current-"+width+"-"+colorScheme);await b.finish();return{before,after};
    });
   }
  }
  await check("superseded-source-query-response-is-ignored",async()=>{
   const data=tasks(100);data[79].title="Old query target";data[99].title="New query target";
   const s=await scenario(browser,{rows:data});await s.start();
   const held=s.hold(c=>c.query.q==="Old query target");
   await s.page.locator("#query").fill("Old query target");await until(()=>held.used,"held source request was intercepted");
   const begin=s.calls.length;await s.page.locator("#query").fill("New query target");await s.waitRows(["local/task-100"],3000);
   await until(()=>s.calls.slice(begin).some(c=>c.query.q==="New query target"&&c.completed),"new request completes while previous held",3000);
   assert.equal(held.released,false);
   held.release();await until(()=>held.completed,"superseded response completed");
   await s.waitRows(["local/task-100"]);assert.equal(await s.page.locator("#query").inputValue(),"New query target");
   await s.finish();
  });
  await check("pending-source-poll-does-not-erase-known-attention",async()=>{
   const data=[task(1,{state:"waiting_operator",unanswered_operator_questions:true}),task(2,{source_id:"windows"})],s=await scenario(browser,{rows:data});await s.start();
   const before=await s.page.locator("#attention-shortcut").innerText(),h=s.hold(c=>c.source==="windows");
   await s.page.locator("#refresh").click();await until(()=>h.used,"held source request was intercepted");
   assert.equal(await s.page.locator("#attention-shortcut").innerText(),before);
   await s.screenshot("count-during-poll");h.release();await s.waitIdle();assert.equal(await s.page.locator("#attention-shortcut").innerText(),before);await s.finish();
  });

  await check("attention-cache-survives-query-then-source-outage",async()=>{
   const remote=task(1,{source_id:"windows",state:"waiting_operator",unanswered_operator_questions:true});
   const s=await scenario(browser,{rows:[...fixture100(),remote]});await s.start();
   await s.page.locator("#attention-shortcut").click();await s.waitRows([...fixture100().filter(attention).map(ident),"windows/task-001"]);
   await s.change("workspace-view","all");await s.change("query","Unique Deep Local Target");await s.waitRows(["local/task-100"]);
   s.fixture.offline.add("windows");await s.page.locator("#refresh").click();await s.waitIdle();
   const remoteProject=JSON.stringify(["windows","local","atlas"]);
   await s.change("project-filter",remoteProject);await s.waitRows([]);
   assert.match(await s.page.locator("#attention-shortcut").innerText(),/1/,"known waiting cache counted in changed offline project scope");
   await s.page.locator("#attention-shortcut").click();await s.waitRows(["windows/task-001"]);
   assert.match(await s.page.locator('.task[data-source="windows"] .task-stale').innerText(),/待更新/);
   await s.change("project-filter","");await s.waitRows([...fixture100().filter(attention).map(ident),"windows/task-001"]);
   assert.match(await s.page.locator("#attention-shortcut").innerText(),/6/);
   await s.finish();
  });
  await check("initial-slow-source-does-not-stop-healthy-polling",async()=>{
   const s=await scenario(browser,{rows:[...fixture100(),task(1,{source_id:"windows"})]});
   const h=s.hold(c=>c.source==="windows");await s.page.goto(ORIGIN+"/manage");await until(()=>h.used,"held source request was intercepted");
   await until(async()=>(await s.rowsNow()).some(id=>id.startsWith("local/")),"healthy source displayed before first Windows result");
   const n=s.calls.length;await s.page.clock.install();await s.page.clock.fastForward(30000);
   await until(()=>s.calls.slice(n).some(c=>c.source==="local"&&c.path.endsWith("/state")&&c.completed),"healthy automatic polling starts while other source initial request pending");
   assert.equal(h.released,false);assert.match(await s.page.locator("#attention-shortcut").innerText(),/5/);
   h.release();await until(()=>h.completed,"initial held source finished");await s.finish();
  });

 }finally{await browser.close();}
 const report={checks,measurements,failures,environment:{origin:ORIGIN,desktop:"1400x900",mobile:"390x900",api:"fully intercepted synthetic data",browserFallback:"Browser access requires the originating browser context",timestamp:new Date().toISOString()}};
 fs.writeFileSync(path.join(output,"reliability.json"),JSON.stringify(report,null,2));
 console.log(JSON.stringify({checks:checks.length,failures:failures.length,output}));
 if(failures.length)process.exitCode=1;
})().catch(error=>{console.error(error);process.exitCode=1;});
