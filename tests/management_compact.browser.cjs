"use strict";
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
const output=process.env.WEBCODEX_UI_EVIDENCE||fs.mkdtempSync(path.join(os.tmpdir(),"webcodex-compact-"));
fs.mkdirSync(output,{recursive:true});
const ORIGIN="http://dashboard-compact.test",now=Date.now()/1000;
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
const attention=t=>unfinished(t)&&(Boolean(t.unanswered_operator_questions)||["waiting_operator","pending_approval","project_changed"].includes(t.state)||(t.liveness?.work?.job_counts?.pending_approval||0)>0||t.jobs.some(j=>j.status==="pending_approval"));
const active=t=>unfinished(t)&&((t.liveness?.work?.job_counts?.queued||0)+(t.liveness?.work?.job_counts?.running||0)>0||t.jobs.some(j=>["queued","running"].includes(j.status))||t.processes.some(p=>p.status==="running"&&t.runner_online&&p.observed_at&&now-p.observed_at<=90));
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
async function scenario(browser,{rows=tasks(25),width=1400,colorScheme="light",markup=html,legacy=[],searchMatch=null}={}){
 const sourceIds=[...new Set(rows.map(t=>t.source_id))];if(!sourceIds.length)sourceIds.push("local");
 const defs=sourceIds.map(id=>({id,label:id==="local"?"ll1":"Windows",runner_labels:{},can_update_tasks:true}));
 const context=await browser.newContext({viewport:{width,height:900},locale:"zh-TW",timezoneId:"Asia/Taipei",hasTouch:width<=760,isMobile:width<=760,colorScheme});
 const page=await context.newPage(),calls=[],errors=[],network=[],holds=[];
 page.setDefaultTimeout(12000);
 page.on("pageerror",error=>errors.push(error.message));
 page.on("request",request=>network.push(request.url()));
 const fixture={tasks:clone(rows),offline:new Set(),legacy:new Set(legacy),archiveErrors:new Set()};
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
  const call={path:p,source,method:request.method(),query:Object.fromEntries(url.searchParams),body:request.postDataJSON(),started:performance.now(),completed:false};calls.push(call);
  const answer=async(data,status=200)=>{
   try{await route.fulfill({json:data,status});}catch(e){if(!/closed|disposed|canceled|cancelled|Invalid|fulfilled|interception/i.test(String(e)))throw e;}
   finally{call.completed=true;call.elapsedMs=performance.now()-call.started;}
  };
  if(p.endsWith("/session"))return answer({authenticated:true,password_enabled:true,owner:"qa-owner"});
  if(p.endsWith("/sources"))return answer({sources:defs,preference_scope:"qa-owner"});
  if(p.endsWith("/connections"))return answer({incidents:[],sources:[],availability:[],observed_at:now});
  if(p.endsWith("/refresh")){
   const h=holds.find(h=>!h.used&&h.predicate(call));if(h){h.used=true;h.call=call;h.markSeen(call);await h.gate;}
   try{return await answer({updates:[],observed_at:now});}finally{if(h)h.completed=true;}
  }
  const archive=/\/tasks\/([^/]+)\/archive$/.exec(p);
  if(archive){
   const item=fixture.tasks.find(t=>t.source_id===source&&t.id===decodeURIComponent(archive[1]));
   const h=holds.find(h=>!h.used&&h.predicate(call));if(h){h.used=true;h.call=call;h.markSeen(call);await h.gate;}
   try{
    if(!item)return answer({error:"合成任務不存在"},404);
    if(fixture.archiveErrors.has(item.id))return answer({error:"合成封存失敗"},503);
    item.archived=Boolean(call.body.archived);item.updated=Date.now()/1000;
    return await answer({task_id:item.id,archived:item.archived,updated:item.updated});
   }finally{if(h)h.completed=true;}
  }
  const pool=clone(fixture.tasks.filter(t=>t.source_id===source));
  if(p.endsWith("/state")){
   const q=(url.searchParams.get("q")||"").trim().toLowerCase(),state=url.searchParams.get("state")||"unfinished",archived=url.searchParams.get("archived")||"active";
   const project=url.searchParams.get("project"),runner=url.searchParams.get("runner"),environment=url.searchParams.get("environment");
   const scoped=pool.filter(t=>(!project||t.project===project)&&(!runner||t.runner===runner)&&(!environment||t.environment_label===environment));
   const ids=url.searchParams.has("ids")?JSON.parse(url.searchParams.get("ids")):null;
   const fields=t=>[t.id,t.title,t.project,t.runner,t.summary].join(" ").toLowerCase();
   const filtered=sortRows(scoped.filter(t=>(!ids||ids.includes(t.id))&&(!q||(searchMatch?searchMatch(t,q):q.split(/\s+/).every(term=>fields(t).includes(term))))&&(archived==="all"||Boolean(t.archived)===(archived==="archived"))&&(state==="all"||state==="unfinished"&&t.status!=="completed"||state==="active"&&active(t)||state==="attention"&&attention(t)||state==="unconfirmed"&&unconfirmed(t)||state==="completed"&&t.status==="completed")),url.searchParams.get("order"));
   const limit=Number(url.searchParams.get("window")||60),offset=Number(url.searchParams.get("offset")||0);
   const counts={unfinished:scoped.filter(unfinished).length,attention:scoped.filter(attention).length,active:scoped.filter(active).length,unconfirmed:scoped.filter(unconfirmed).length};
   const result={tasks:filtered.slice(offset,offset+limit),total_count:filtered.length,next_offset:filtered.length>offset+limit?offset+limit:null,...(!fixture.legacy.has(source)?{scope_counts:counts}:{}),projects:[...new Set(pool.map(t=>t.project))].sort().map(project=>({runner:"local",project,environment_label:source==="local"?"ll1":"Windows"})),runners:[{id:"local",online:true,last_seen:now}],observed_at:now};
   const h=holds.find(h=>!h.used&&h.predicate(call));if(h){h.used=true;h.call=call;h.markSeen(call);await h.gate;}
   try{return await answer(fixture.offline.has(source)?{error:"合成來源離線"}:result,fixture.offline.has(source)?503:200);}finally{if(h)h.completed=true;}
  }
  const match=/\/tasks\/([^/]+)(?:\/(handoff))?$/.exec(p),t=match&&pool.find(t=>t.id===decodeURIComponent(match[1]));
  if(t){
   const data=match[2]?{handoff:{summary:t.summary,plan:t.plan,unread_outputs:[]},continuation_prompt:"Continue "+t.id+" "+t.summary}:{...t,outputs:t.outputs||[],errors:t.errors||[],observed_at:now};
   const h=holds.find(h=>!h.used&&h.predicate(call));if(h){h.used=true;h.call=call;h.markSeen(call);await h.gate;}
   try{return await answer(data);}finally{if(h)h.completed=true;}
  }
  return answer({error:"Unexpected fixture route "+p},404);
 });
 const waitIdle=async()=>page.waitForFunction(()=>!document.getElementById("dashboard")?.hidden&&!document.getElementById("refresh")?.disabled&&!/讀取中/.test(document.getElementById("results")?.textContent||""));
 const rowsNow=()=>page.locator("#tasks .task").evaluateAll(rows=>rows.filter(r=>r.getClientRects().length).map(r=>r.dataset.source+"/"+r.dataset.task));
 const waitRows=async(expected,timeout=12000)=>until(async()=>{const actual=await rowsNow();return JSON.stringify(actual.slice().sort())===JSON.stringify(expected.slice().sort());},"visible task identities did not match "+expected,timeout);
 const change=async(id,value)=>{
  const before=calls.length;
  if(id==="query")await page.locator("#query").fill(value);else await page.locator("#"+id).selectOption(value);
  await until(()=>calls.slice(before).some(c=>c.path.endsWith("/state")&&c.completed),"updated query was not requested");
  await waitIdle();
 };
 const screenshot=name=>page.screenshot({path:path.join(output,name+".png"),fullPage:false,animations:"disabled"});
 const start=async(search="")=>{await page.goto(ORIGIN+"/manage"+search);await waitIdle();};
 const finish=async()=>{
  for(const h of holds)h.release();
  assert.deepEqual(errors,[],"no page runtime errors");
  assert.ok(network.every(url=>url.startsWith(ORIGIN+"/")||url.startsWith("data:")),"only synthetic origin requested");
  assert.ok(calls.filter(c=>c.method!=="GET").every(c=>c.method==="POST"&&/\/(refresh|archive)$/.test(c.path)),"only fixture archive/restore or observation requests");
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
  return{boxes,firstRowHeight:first?.height,firstScreen,rootFont:getComputedStyle(document.documentElement).fontSize,mode:document.getElementById("dashboard").dataset.layout,overflow:document.documentElement.scrollWidth>innerWidth};
 });
}
async function check(name,fn){
 if(process.env.WEBCODEX_CASE&&!process.env.WEBCODEX_CASE.split("|").some(p=>name.includes(p)))return;
 caseName=name;
 try{const result=await fn();checks.push(name);if(result)measurements.push({name,...result});console.log("PASS "+name);}
 catch(error){const f={name,error:String(error.stack||error)};failures.push(f);console.error("FAIL "+name+"\n"+error);if(current){await current.screenshot("failure-"+name.replace(/[^a-zA-Z0-9-]/g,"-")).catch(()=>{});const failed=current;await failed.finish().catch(()=>failed.context.close().catch(()=>{}));current=null;}}
}

const rowFor=(s,id,source="local")=>s.page.locator('.task[data-task="'+id+'"][data-source="'+source+'"]');
const pending=t=>{t.state="waiting_operator";t.unanswered_operator_questions=true;return t;};
const running=t=>{t.state="observing";t.processes=[{process_id:"synthetic-"+t.id,status:"running",observed_at:now}];t.liveness.work.running_count=1;return t;};
async function expose(s,id){
 if(await s.page.locator("#"+id).isVisible())return;
 const toggle=s.page.locator("#view-settings-toggle");
 if(await toggle.count())await toggle.click();
 await s.page.locator("#"+id).waitFor({state:"visible"});
}
async function closeSettings(s){
 const dialog=s.page.locator("#workspace-dialog");
 if(await dialog.count()&&await dialog.isVisible())await s.page.locator("#workspace-close").click();
}
async function choose(s,id,value){
 await expose(s,id);const before=s.calls.length;
 await s.page.locator("#"+id).selectOption(value);
 await closeSettings(s);
 if(id==="layout-mode"){
  await s.page.waitForFunction(mode=>document.getElementById("dashboard").dataset.layout===mode,value);
 }else{
  await until(()=>s.calls.slice(before).some(c=>c.path.endsWith("/state")&&c.completed),"changed filter not loaded");
  await s.waitIdle();
 }
}
async function selectTask(s,id){
 await rowFor(s,id).click();
 await s.page.waitForFunction(id=>document.getElementById("detail").dataset.task===JSON.stringify(["local",id])&&!document.getElementById("detail-loading"),id);
}
async function archiveSettled(s,text){
 await s.page.waitForFunction(text=>document.getElementById("archive-task")?.textContent===text&&!document.getElementById("archive-task").disabled,text);
 await s.waitIdle();
}
async function detailGeometry(s){
 return s.page.evaluate(()=>{
  const box=id=>{const e=document.getElementById(id),r=e.getBoundingClientRect();return{x:r.x,y:r.y,width:r.width,height:r.height,scroll:e.scrollTop};};
  return{work:box("work"),detail:box("detail"),list:box("task-list"),windowY:scrollY,selected:document.getElementById("detail").dataset.task};
 });
}
function sameBox(actual,expected,message){
 for(const field of ["x","y","width","height"])assert.ok(Math.abs(actual[field]-expected[field])<2,message+" "+field+": "+actual[field]+" vs "+expected[field]);
}
async function assertArchiveOnly(s,expected){
 const writes=s.calls.filter(c=>c.path.endsWith("/archive"));
 assert.deepEqual(writes.map(c=>c.body.archived),expected);
 assert.ok(s.calls.every(c=>!/(stop|cancel|terminate|kill|restart)/i.test(c.path)),"no execution lifecycle endpoints");
}
async function snapshotGeometry(browser,width,markup){
 const s=await scenario(browser,{rows:tasks(24),width,markup});await s.start();const g=await geometry(s.page);await s.finish();return g;
}

(async()=>{
 const browser=await chromium.launch({headless:true,...(process.env.WEBCODEX_CHROMIUM?{executablePath:process.env.WEBCODEX_CHROMIUM}:{}),args:["--no-sandbox","--disable-dev-shm-usage","--disable-gpu","--disable-background-networking","--renderer-process-limit=2"]});
 try{
  for(const width of [1400,1920,390,320]){
   await check("compact-first-screen-"+width,async()=>{
    const before=baseline?await snapshotGeometry(browser,width,baseline):null;
    const s=await scenario(browser,{rows:tasks(24),width});await s.start();
    const g=await geometry(s.page),limit=width<=760?165:160;
    await s.screenshot("compact-"+width);
    assert.equal(g.rootFont,"14.4px");assert.equal(g.overflow,false);
    assert.ok(g.boxes["#work"].y<=limit,"task workspace must begin by "+limit+"px; measured "+g.boxes["#work"].y);
    if(before){
     assert.ok(g.boxes["#work"].y<=before.boxes["#work"].y-(width<=760?100:20),"more vertical room than previous release");
     assert.ok(g.firstScreen>=before.firstScreen,"first-screen task count cannot regress");
    }
    assert.equal(await s.page.locator("#saved-views").isVisible(),false,"saved filters are secondary controls");
    if(width<=760){
     const controls=await s.page.locator("#filters input,#filters button,.list-heading select").evaluateAll(nodes=>nodes.filter(e=>e.getClientRects().length).map(e=>({id:e.id,width:e.getBoundingClientRect().width,height:e.getBoundingClientRect().height})));
     for(const c of controls){assert.ok(c.height>=44,c.id+" touch height "+c.height);assert.ok(c.width>=44,c.id+" touch width "+c.width);}
     assert.equal(await s.page.locator("#project-filter").isVisible(),false);
    }
    await s.finish();return{before,after:g};
   });
  }
  for(const width of [390,320]){
   await check("mobile-summary-first-screen-"+width,async()=>{
    const row=task(1,{title:"付款頁面手機版修正",summary:"付款頁面已完成。\n\n[查看成果](https://results.test/payment)"});
    const s=await scenario(browser,{rows:[row],width});await s.page.setViewportSize({width,height:844});await s.start();await selectTask(s,"task-001");
    const metrics=await s.page.evaluate(()=>{
     const box=e=>{const r=e.getBoundingClientRect();return {x:r.x,y:r.y,width:r.width,height:r.height,bottom:r.bottom};};
     return {summary:box(document.querySelector("#task-summary")),overview:[...document.querySelectorAll(".overview>div")].map(box),actions:[...document.querySelectorAll(".detail-actions button")].filter(e=>e.getClientRects().length).map(e=>({id:e.id,...box(e)})),overflow:document.documentElement.scrollWidth>innerWidth};
    });
    assert.ok(metrics.summary.y<=540,"summary content appears in the first screen: "+JSON.stringify(metrics));
    assert.ok(Math.abs(metrics.overview[0].y-metrics.overview[1].y)<1,"timestamps share one row");
    assert.ok(Math.abs(metrics.overview[2].y-metrics.overview[3].y)<1,"location and project share one row");
    assert.equal(metrics.overflow,false);for(const action of metrics.actions)assert.ok(action.height>=44,action.id+" remains touch sized");
    assert.equal(await s.page.locator("#detail .overview>div").count(),4,"all task metadata remains available");
    await s.screenshot("mobile-summary-"+width);await s.finish();return metrics;
   });
  }
  for(const width of [1400,390]){
   await check("pending-action-copy-and-mobile-sort-"+width,async()=>{
    const data=[
     task(1,{state:"waiting_operator",unanswered_operator_questions:1,pending_questions:[{id:"question-price",question:"售價使用 980 元？",created:now}]}),
     task(2,{source_id:"windows",state:"pending_approval",jobs:[{job_id:"approval-orders",tool:"update_orders",status:"pending_approval",updated:now}]})
    ];
    const s=await scenario(browser,{rows:data,width});await s.start();
    for(const order of ["project","activity","created","title"]){
     await s.change("task-order",order);
     const measured=await s.page.locator("#task-order").evaluate(el=>{
      const css=getComputedStyle(el),canvas=document.createElement("canvas"),ctx=canvas.getContext("2d");ctx.font=css.font;
      return {label:el.selectedOptions[0].textContent,text:ctx.measureText(el.selectedOptions[0].textContent).width,space:el.clientWidth-parseFloat(css.paddingLeft)-parseFloat(css.paddingRight)};
     });
     assert.ok(!measured.label.includes("來源"),"source grouping does not consume the sort label");
     assert.ok(measured.text<=measured.space+1,"selected sort label fits: "+JSON.stringify(measured));
    }
    await s.page.evaluate(()=>Object.defineProperty(navigator,"clipboard",{configurable:true,value:{writeText:async text=>{window.__copiedPending=text;}}}));
    for(const [id,source,label,question,eventId] of [
     ["task-001","local","複製回覆指令","售價使用 980 元？","question-price"],
     ["task-002","windows","複製核准指令","update_orders","approval-orders"]
    ]){
     await rowFor(s,id,source).click();await s.page.locator("#copy-prompt").waitFor({state:"visible"});
     assert.equal(await s.page.locator("#copy-prompt").innerText(),label);
     await s.page.locator("#copy-prompt").click();
     await until(()=>s.page.evaluate(id=>window.__copiedPending?.includes("task_id: "+id),id),"task-specific pending prompt was copied");
     const text=await s.page.evaluate(()=>window.__copiedPending);
     assert.ok(text.includes(question));assert.ok(text.includes(eventId));
     assert.match(await s.page.locator("#navigation-notice").innerText(),/貼回 ChatGPT/);
     await s.page.locator(width<500?"#task-list-back":"#close-detail").click();
    }
    await s.finish();
   });
   await check("server-unicode-search-and-failed-query-"+width,async()=>{
    const data=[task(1,{title:"Straße"}),task(2,{title:"ΟΣ"}),task(3,{title:"Independent task"})];
    const searchMatch=(t,q)=>q==="strasse"?t.id==="task-001":q==="οσ"?t.id==="task-002":[t.id,t.title,t.project,t.summary].join(" ").toLowerCase().includes(q);
    const s=await scenario(browser,{rows:data,width,searchMatch});await s.start("?q=STRASSE");
    await s.waitRows(["local/task-001"]);
    await s.change("query","οσ");await s.waitRows(["local/task-002"]);
    s.fixture.offline.add("local");await s.change("query","no-match");await s.waitRows([]);
    assert.match(await s.page.locator("#results").innerText(),/待更新/);
    s.fixture.offline.delete("local");await s.change("query","STRASSE");await s.waitRows(["local/task-001"]);
    await s.finish();
   });
   await check("pending-work-beyond-detail-page-"+width,async()=>{
    const pendingRows=Array.from({length:100},(_,i)=>({job_id:"queued-"+i,tool:"exec_command",status:"queued"}));
    const approvalRows=Array.from({length:100},(_,i)=>({job_id:"approval-"+i,tool:"exec_command",status:"pending_approval"}));
    const data=[
     task(1,{state:"observing",jobs:pendingRows,liveness:{observed_at:now,runner_last_seen:now,work:{running_count:0,pending_count:101,job_counts:{queued:100,running:0,pending_approval:1}}}}),
     task(2,{state:"observing",jobs:approvalRows,liveness:{observed_at:now,runner_last_seen:now,work:{running_count:0,pending_count:101,job_counts:{queued:1,running:0,pending_approval:100}}}}),
     task(3,{state:"observing",jobs:[],liveness:{observed_at:now,runner_last_seen:now,work:{running_count:0,pending_count:1,job_counts:{queued:0,running:1,pending_approval:0}}}})
    ];
    const s=await scenario(browser,{rows:data,width});await s.start("?state=active&layout=dense");
    await s.waitRows(["local/task-001","local/task-002","local/task-003"]);
    assert.match(await rowFor(s,"task-003").innerText(),/執行中/);
    await choose(s,"state-filter","attention");await s.waitRows(["local/task-001","local/task-002"]);
    assert.equal(await rowFor(s,"task-001").locator(".attention-event").count(),1,"approval outside detail page has a readable pending event");
    await s.page.locator("#attention-unread").check();await s.waitRows(["local/task-001","local/task-002"]);
    assert.match(await s.page.locator("#attention-shortcut").innerText(),/2/);
    await s.finish();
   });
   await check("completed-process-exit-outcomes-"+width,async()=>{
    const outputs=[
     {process_id:"failed-import",status:"completed",display_status:"completed",exit_code:1,observed_at:now,output:"Invalid date; import stopped."},
     {process_id:"successful-build",status:"completed",display_status:"completed",exit_code:0,observed_at:now,output:"Build completed."}
    ];
    const s=await scenario(browser,{rows:[task(1,{outputs,processes:outputs})],width});await s.start();
    await rowFor(s,"task-001").click();await s.page.locator("#executions > summary").click();
    const failed=s.page.locator(".process").filter({hasText:"failed-import"}),success=s.page.locator(".process").filter({hasText:"successful-build"});
    assert.match(await failed.locator("summary").innerText(),/失敗 · exit 1/);
    assert.match(await success.locator("summary").innerText(),/已完成 · exit 0/);
    await s.page.locator("#log-errors").click();assert.equal(await failed.getAttribute("open"),"");
    assert.equal(await success.getAttribute("open"),null);
    await s.finish();
   });
   await check("settings-keyboard-and-saved-filters-"+width,async()=>{
    const s=await scenario(browser,{rows:tasks(24),width});await s.start();
    await s.page.locator("#view-settings-toggle").click();
    await s.page.locator("#workspace-dialog").waitFor({state:"visible"});
    assert.equal(await s.page.locator("#saved-views").isVisible(),true);
    if(width<=760){
     const touch=await s.page.locator("#workspace-dialog button,#workspace-dialog select").evaluateAll(nodes=>nodes.filter(e=>e.getClientRects().length).map(e=>({id:e.id,height:e.getBoundingClientRect().height})));
     for(const c of touch)assert.ok(c.height>=44,c.id+" dialog touch height "+c.height);
    }
    await s.page.keyboard.press("Escape");
    assert.equal(await s.page.locator("#workspace-dialog").isVisible(),false);
    assert.equal(await s.page.locator("#view-settings-toggle").evaluate(e=>e===document.activeElement),true,"Escape returns focus");
    await s.change("query","任務 012");await s.waitRows(["local/task-012"]);
    await expose(s,"save-view");await s.page.locator("#save-view").click();
    await s.page.locator("#view-name").fill("待辦檢查");await s.page.locator("#view-submit").click();
    await closeSettings(s);
    await s.change("query","任務 018");await s.waitRows(["local/task-018"]);
    await expose(s,"saved-views");await s.page.locator("#saved-views").selectOption({label:"待辦檢查"});await closeSettings(s);
    await s.waitRows(["local/task-012"]);
    assert.equal(await s.page.locator("#query").inputValue(),"任務 012");
    await s.page.reload();await s.waitIdle();await expose(s,"saved-views");
    assert.equal(await s.page.locator("#saved-views option").filter({hasText:"待辦檢查"}).count(),1);
    await closeSettings(s);await s.finish();
   });
   for(const layout of ["overview","dense"]){
    await check("archive-keeps-detail-and-restores-"+layout+"-"+width,async()=>{
     const data=tasks(48);running(data[12]);data[12].plan=Array.from({length:45},(_,i)=>({step:"驗證步驟 "+i,status:"pending"}));
     const s=await scenario(browser,{rows:data,width});await s.start();await choose(s,"layout-mode",layout);
     await selectTask(s,"task-013");
     const id=JSON.stringify(["local","task-013"]),h=s.hold(c=>c.path.endsWith("/archive"));
     const before=await detailGeometry(s);
     await s.page.locator("#archive-task").click();await h.seen;
     assert.equal(await s.page.locator("#archive-task").isDisabled(),true);
     await s.page.locator("#detail").evaluate(e=>e.scrollTop=180);
     const reading=await detailGeometry(s);
     h.release();await archiveSettled(s,"還原");
     const after=await detailGeometry(s);sameBox(after.work,before.work,"workspace stable after archive");sameBox(after.detail,before.detail,"detail stable after archive");
     assert.equal(after.selected,id);assert.equal(after.windowY,reading.windowY);
     assert.ok(Math.abs(after.detail.scroll-reading.detail.scroll)<2,"reading position preserved while archive completes");
     assert.equal(new URL(s.page.url()).searchParams.get("task"),"task-013");
     assert.equal(await rowFor(s,"task-013").count(),0);
     assert.equal(s.fixture.tasks[12].processes[0].status,"running","archive does not stop work");
     await s.screenshot("archived-"+layout+"-"+width);
     await s.page.locator("#archive-task").click();await archiveSettled(s,"封存");
     assert.equal((await detailGeometry(s)).selected,id);
     assert.equal(await rowFor(s,"task-013").count(),1);
     await assertArchiveOnly(s,[true,false]);
     await s.page.locator(width<=760?"#task-list-back":"#close-detail").click();
     assert.equal(await s.page.locator("#task-list").isVisible(),true);
     const g=await geometry(s.page);assert.equal(g.overflow,false);
     await s.finish();return{before,after};
    });
   }
   await check("archive-error-keeps-selection-"+width,async()=>{
    const s=await scenario(browser,{rows:tasks(24),width});await s.start();await selectTask(s,"task-012");const before=await detailGeometry(s);
    s.fixture.archiveErrors.add("task-012");await s.page.locator("#archive-task").click();
    await s.page.locator("#detail .offline").filter({hasText:"封存失敗"}).waitFor();
    await s.page.waitForFunction(()=>!document.getElementById("archive-task").disabled);
    const after=await detailGeometry(s);assert.equal(after.selected,before.selected);sameBox(after.detail,before.detail,"failed archive keeps detail");
    assert.equal(await rowFor(s,"task-012").count(),1);assert.equal(s.fixture.tasks[11].archived,false);
    s.fixture.archiveErrors.clear();await s.page.locator("#archive-task").click();await archiveSettled(s,"還原");
    await assertArchiveOnly(s,[true,true]);await s.finish();
   });
   for(const entry of ["shortcut","state-filter"]){
    await check("collapsed-attention-"+entry+"-"+width,async()=>{
     const data=tasks(24);pending(data[1]);pending(data[6]);pending(data[11]);
     const s=await scenario(browser,{rows:data,width});await s.start();await choose(s,"layout-mode","overview");
     const target=rowFor(s,"task-002"),group=s.page.locator(".project-group").filter({has:target});
     await group.locator(".group-heading").click();assert.equal(await target.isVisible(),false);
     if(entry==="shortcut"){await s.page.locator("#attention-shortcut").click();await s.waitRows(["local/task-002","local/task-007","local/task-012"]);}
     else{await choose(s,"state-filter","attention");await s.waitRows(["local/task-002","local/task-007","local/task-012"]);}
     assert.equal(await target.isVisible(),true);
     await selectTask(s,"task-002");await s.page.locator(width<=760?"#task-list-back":"#close-detail").click();
     if(entry==="shortcut")await choose(s,"workspace-view","all");else await choose(s,"state-filter","unfinished");
     await until(async()=>await s.page.locator("#tasks .task").count()===24,"all tasks returned");
     assert.equal(await group.locator(".group-heading").getAttribute("aria-expanded"),"false","original collapse preference retained");
     await s.finish();
    });
   }
   await check("stale-execution-counts-match-filters-"+width,async()=>{
    const data=tasks(24);running(data[0]);
    const s=await scenario(browser,{rows:data,width});await s.start();await choose(s,"layout-mode","focus");
    const card=state=>s.page.locator('.summary-card[data-state="'+state+'"]');
    s.fixture.offline.add("local");await s.page.locator("#refresh").click();await s.waitIdle();
    await until(async()=>/待更新/.test(await rowFor(s,"task-001").innerText()),"stale row not shown");
    assert.match(await card("active").textContent(),/^0\+/);assert.match(await card("unconfirmed").textContent(),/^1\+/);
    await choose(s,"state-filter","active");await s.waitRows([]);
    await choose(s,"state-filter","unconfirmed");await s.waitRows(["local/task-001"]);
    await s.screenshot("stale-counts-"+width);await s.finish();
   });
   await check("slow-observation-does-not-block-catalog-"+width,async()=>{
    const data=tasks(24);running(data[0]);const s=await scenario(browser,{rows:data,width});await s.start();
    const h=s.hold(c=>c.path.endsWith("/refresh")),t=s.fixture.tasks[0];t.processes=[];t.liveness.work.running_count=0;pending(t);
    const before=s.calls.length;await s.page.locator("#refresh").click();await h.seen;
    await until(async()=>/等待回覆/.test(await rowFor(s,"task-001").innerText()),"catalog blocked by held observation",3500);
    assert.ok(s.calls.slice(before).some(c=>c.path.endsWith("/state")&&c.completed));
    assert.equal(await s.page.locator("#refresh").isDisabled(),false);assert.match(await s.page.locator("#attention-shortcut").innerText(),/1/);
    assert.equal(h.released,false);await s.screenshot("held-observation-"+width);
    h.release();await s.waitIdle();await s.finish();
   });
  }
  await check("archive-late-response-keeps-new-selection",async()=>{
   const s=await scenario(browser,{rows:tasks(24)});await s.start();await selectTask(s,"task-012");
   const h=s.hold(c=>c.path.endsWith("/archive"));await s.page.locator("#archive-task").click();await h.seen;
   await selectTask(s,"task-013");const before=await detailGeometry(s);h.release();
   await until(()=>h.completed,"archive response unfinished");await s.waitIdle();
   assert.equal((await detailGeometry(s)).selected,before.selected);assert.equal(await s.page.locator("#archive-task").textContent(),"封存");
   assert.equal(await rowFor(s,"task-012").count(),0);await assertArchiveOnly(s,[true]);await s.finish();
  });
  await check("archive-fences-old-detail",async()=>{
   const s=await scenario(browser,{rows:tasks(24)});await s.start();await selectTask(s,"task-012");
   const h=s.hold(c=>c.path.endsWith("/tasks/task-012"));await s.page.locator("#refresh").click();await h.seen;
   await s.page.locator("#archive-task").click();
   await until(()=>s.fixture.tasks[11].archived,"archive mutation missing");
   await until(async()=>await s.page.locator("#archive-task").textContent()==="還原","archive detail not retained");
   h.release();await archiveSettled(s,"還原");
   assert.equal(await rowFor(s,"task-012").count(),0);assert.equal(await s.page.locator("#copy-prompt").isDisabled(),true);
   await s.finish();
  });
  await check("archive-restore-fences-old-handoff",async()=>{
   const data=tasks(24);data[11].summary="舊交接快照";const s=await scenario(browser,{rows:data});await s.start();await selectTask(s,"task-012");
   const h=s.hold(c=>c.path.endsWith("/tasks/task-012/handoff"));
   await s.page.locator("#handoff > summary").click();await h.seen;
   s.fixture.tasks[11].summary="更新後交接";
   await s.page.locator("#archive-task").click();await archiveSettled(s,"還原");
   await s.page.locator("#archive-task").click();await archiveSettled(s,"封存");
   h.release();await until(()=>h.completed,"old handoff not released");
   await until(async()=>await s.page.locator("#handoff-summary").count()&&/更新後交接/.test(await s.page.locator("#handoff-summary").innerText()),"restored detail did not load current handoff");
   assert.doesNotMatch(await s.page.locator("#handoff-summary").innerText(),/舊交接快照/);
   assert.equal(await s.page.locator("#copy-prompt").isEnabled(),true);
   await assertArchiveOnly(s,[true,false]);await s.finish();
  });
  await check("archive-last-task-remains-restorable",async()=>{
   const s=await scenario(browser,{rows:[task(1)]});await s.start();await selectTask(s,"task-001");
   await s.page.locator("#archive-task").click();await archiveSettled(s,"還原");
   assert.equal(await s.page.locator("#tasks .task").count(),0);assert.equal(await s.page.locator("#detail h2").innerText(),s.fixture.tasks[0].title);
   await s.page.locator("#archive-task").click();await archiveSettled(s,"封存");assert.equal(await s.page.locator("#tasks .task").count(),1);
   await s.finish();
  });
 }finally{
  await browser.close();fs.writeFileSync(path.join(output,"compact.json"),JSON.stringify({checks,measurements,failures},null,2));
 }
 console.log("COMPACT_DONE "+checks.length+" passed; "+failures.length+" failed");process.exitCode=failures.length?1:0;
})().catch(error=>{console.error(error.stack||error);process.exitCode=1;});
