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
const assert=require("node:assert/strict");
const fs=require("node:fs");
const os=require("node:os");
const path=require("node:path");
const {chromium}=require(process.env.WEBCODEX_PLAYWRIGHT || "playwright");
async function clickSettingsControl(page,selector){
  const control=await openSettingsFor(page,selector);
  await control.click();
  if(!await page.locator("#view-dialog").isVisible())await closeSettings(page);
}
const ORIGIN="http://dashboard-scale.test";
const root=path.resolve(__dirname,"..");
const html=fs.readFileSync(process.env.WEBCODEX_TEST_HTML||path.join(root,"src/webcodex/management.html"),"utf8");
const output=process.env.WEBCODEX_UI_EVIDENCE||fs.mkdtempSync(path.join(os.tmpdir(),"webcodex-dashboard-"));
fs.mkdirSync(output,{recursive:true});
const checks=[],measurements=[];
let activePage,activeDebug,activeCase="startup";
const now=Date.now()/1000;
const identity=t=>t.source_id+"/"+t.id;
const compare=(a,b)=>a<b?-1:a>b?1:0;
const pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function stablePaint(page){
  await page.evaluate(async()=>{
    await document.fonts.ready;
    await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
    await Promise.all(document.getAnimations().filter(a=>a.effect?.getComputedTiming().iterations!==Infinity).map(a=>a.finished.catch(()=>{})));
  });
}

function makeTask(index,options={}){
  const number=String(index).padStart(3,"0"),source=options.source_id||"local";
  return {id:"task-"+number,source_id:source,source_label:source==="local"?"ll1":"Windows",
    environment_label:source==="local"?"ll1":"Windows",runner:"local",
    project:["webcodex","kanso","kaggle"][index%3],
    title:"任務 "+number+" · "+["儀表板回歸","行動介面改善","CUDA 搜尋"][index%3],
    summary:"已完成本輪檢查，下一步整理可用成果。",status:"active",state:"ready",
    archived:false,runner_online:true,created_at:now-index*100,started_at:now-index*100,updated:now-index*10,
    jobs:[],processes:[],unanswered_operator_questions:false,
    liveness:{observed_at:now,runner_last_seen:now,conversation:{finished_at:now-index*10},work:{running_count:0,pending_count:0}},
    ...options};
}
const makeTasks=(count,options={})=>Array.from({length:count},(_,i)=>makeTask(i+1,options));
const unfinished=t=>!t.archived&&t.status!=="completed";
const attention=t=>unfinished(t)&&(Boolean(t.unanswered_operator_questions)||["waiting_operator","pending_approval","project_changed"].includes(t.state)||t.jobs.some(j=>j.status==="pending_approval"));
const running=t=>unfinished(t)&&(t.jobs.some(j=>["queued","running"].includes(j.status))||t.processes.some(p=>p.status==="running"&&t.runner_online&&p.observed_at&&now-p.observed_at<=90));
const unconfirmed=t=>unfinished(t)&&t.processes.some(p=>p.status==="running"&&(!t.runner_online||!p.observed_at||now-p.observed_at>90));
function sortRows(rows,order){
  const priority=t=>t.archived?4:t.status==="completed"?3:running(t)?0:attention(t)?1:2;
  return rows.sort((a,b)=>{
    const final=(b.created_at||0)-(a.created_at||0)||compare(identity(a),identity(b));
    if(order==="project")return compare(a.project.toLowerCase(),b.project.toLowerCase())||compare(a.title.toLowerCase(),b.title.toLowerCase())||final;
    if(order==="title")return compare(a.title.toLowerCase(),b.title.toLowerCase())||compare(a.project.toLowerCase(),b.project.toLowerCase())||final;
    if(order==="created")return final;
    return priority(a)-priority(b)||(b.liveness.conversation.finished_at||b.updated)-(a.liveness.conversation.finished_at||a.updated)||b.updated-a.updated||compare(identity(a),identity(b));
  });
}
async function scenario(browser,{tasks=makeTasks(24),width=1400,touch=false,colorScheme="light",sources,metadata=true,heldSource,detailErrors={}}={}){
  const sourceIds=sources||[...new Set(tasks.map(t=>t.source_id))];
  if(!sourceIds.length)sourceIds.push("local");
  const definitions=sourceIds.map(id=>({id,label:id==="local"?"ll1":"Windows",runner_labels:{},can_update_tasks:true}));
  const context=await browser.newContext({viewport:{width,height:900},locale:"zh-TW",timezoneId:"Asia/Taipei",hasTouch:touch,isMobile:touch,colorScheme});
  const page=await context.newPage(),errors=[],calls=[],network=[];
  page.setDefaultTimeout(12000);activePage=page;activeDebug={errors,calls};
  page.on("pageerror",error=>errors.push(error.message));
  page.on("request",request=>network.push(request.url()));
  const fixture={tasks,offline:new Set(),metadata,heldSource,holdUsed:false,owner:"qa-owner"};
  let releaseHold;
  const held=new Promise(resolve=>{releaseHold=resolve;});
  await page.route("**/*",async route=>{
    const request=route.request(),url=new URL(request.url()),p=url.pathname;
    if(url.origin!==ORIGIN)return route.abort("blockedbyclient");
    if(p==="/manage")return route.fulfill({contentType:"text/html; charset=utf-8",body:html});
    const call={path:p,method:request.method(),query:Object.fromEntries(url.searchParams),completed:false};
    calls.push(call);
    const answer=async(body,status=200)=>{await route.fulfill({json:body,status});call.completed=true;};
    if(p.endsWith("/session"))return answer({authenticated:true,password_enabled:true,owner:"dashboard-fixture"});
    if(p.endsWith("/sources"))return answer({sources:definitions,preference_scope:fixture.owner});
    if(p.endsWith("/connections"))return answer({incidents:[],sources:[],availability:[],observed_at:now});
    const source=/\/sources\/([^/]+)\//.exec(p)?.[1]||"local";
    const pool=fixture.tasks.filter(t=>t.source_id===source);
    if(p.endsWith("/refresh"))return answer({updates:[],observed_at:now});
    if(p.endsWith("/state")){
      if(source===fixture.heldSource&&!fixture.holdUsed){fixture.holdUsed=true;await held;}
      if(fixture.offline.has(source))return answer({error:"測試來源暫時離線"},503);
      const q=url.searchParams.get("q")?.trim().toLowerCase()||"",state=url.searchParams.get("state")||"unfinished",archived=url.searchParams.get("archived")||"active";
      const project=url.searchParams.get("project"),runner=url.searchParams.get("runner"),environment=url.searchParams.get("environment");
      const scope=pool.filter(t=>(!project||t.project===project)&&(!runner||t.runner===runner)&&(!environment||t.environment_label===environment));
      const ids=url.searchParams.has("ids")?JSON.parse(url.searchParams.get("ids")):null;
      const fields=t=>[t.id,t.title,t.project,t.runner,t.summary].join(" ").toLowerCase();
      const rows=sortRows(scope.filter(t=>(!ids||ids.includes(t.id))&&
        (!q||(url.searchParams.get("match")==="terms"?q.split(/\s+/).every(term=>fields(t).includes(term)):fields(t).includes(q)))&&
        (archived==="all"||Boolean(t.archived)===(archived==="archived"))&&
        (state==="all"||state==="unfinished"&&t.status!=="completed"||state==="active"&&running(t)||state==="attention"&&attention(t)||state==="unconfirmed"&&unconfirmed(t)||state==="completed"&&t.status==="completed")),
        url.searchParams.get("order"));
      const limit=Number(url.searchParams.get("window")||60),counts={unfinished:scope.filter(unfinished).length,attention:scope.filter(attention).length,active:scope.filter(running).length,unconfirmed:scope.filter(unconfirmed).length};
      return answer({tasks:rows.slice(0,limit),total_count:rows.length,next_offset:rows.length>limit?limit:null,...(fixture.metadata?{scope_counts:counts}:{}),
        projects:[...new Set(pool.map(t=>t.project))].sort().map(project=>({runner:"local",project,environment_label:source==="local"?"ll1":"Windows"})),
        runners:[{id:"local",online:true,last_seen:now}],observed_at:now});
    }
    const match=/\/tasks\/([^/]+)(?:\/(handoff))?$/.exec(p),task=match&&pool.find(t=>t.id===decodeURIComponent(match[1]));
    if(match&&detailErrors[decodeURIComponent(match[1])])return answer({error:"指定任務暫時無法讀取"},detailErrors[decodeURIComponent(match[1])]);
    if(task&&match[2])return answer({handoff:{summary:task.summary,plan:[],unread_outputs:[]},continuation_prompt:"Continue "+task.id});
    if(task)return answer({...task,outputs:task.processes.map(p=>({...p,output:"隔離背景工作仍在執行"})),errors:[],observed_at:now});
    return answer({error:"Unknown isolated fixture route: "+p},404);
  });
  const settled=async()=>page.waitForFunction(()=>{
    const d=document.getElementById("dashboard"),r=document.getElementById("refresh"),n=document.getElementById("results");
    return d&&!d.hidden&&r&&!r.disabled&&n&&!/讀取中/.test(n.textContent);
  });
  const start=async(search="")=>{await page.goto(ORIGIN+"/manage"+search);await settled();};
  const choose=async(id,value)=>{await selectControl(page,"#"+id,value);await pause(260);await settled();};
  const search=async value=>{await page.locator("#query").fill(value);await pause(260);await settled();};
  const rows=async()=>page.locator("#tasks .task").evaluateAll(rows=>rows.filter(row=>row.getClientRects().length).map(row=>row.dataset.source+"/"+row.dataset.task));
  const allRows=async()=>page.locator("#tasks .task").evaluateAll(rows=>rows.map(row=>row.dataset.source+"/"+row.dataset.task));
  const layout=async expected=>page.waitForFunction(value=>document.getElementById("dashboard").dataset.layout===value,expected);
  const open=async(source,id)=>{
    await page.locator('.task[data-source="'+source+'"][data-task="'+id+'"]').click();
    const task=fixture.tasks.find(t=>t.source_id===source&&t.id===id);
    await page.locator("#detail h2").filter({hasText:task.title}).waitFor();await settled();
  };
  const closeDetail=async()=>{const c=page.locator("#close-detail");if(await c.isVisible())await c.click();else if(await page.locator("#task-list-back").isVisible())await page.locator("#task-list-back").click();};
  const refresh=async()=>{await page.locator("#refresh").click();await settled();};
  const screenshot=async name=>page.screenshot({path:path.join(output,name+".png"),fullPage:false,animations:"disabled"});
  const finish=async()=>{
    assert.deepEqual(errors,[],"no uncaught page errors");
    assert.ok(network.every(url=>url.startsWith(ORIGIN+"/")||url.startsWith("data:")),"only isolated fixture origin contacted");
    assert.ok(calls.filter(c=>c.method!=="GET").every(c=>c.method==="POST"&&c.path.endsWith("/refresh")),"no task mutation request");
    await context.close();if(activePage===page)activePage=null;
  };
  return {context,page,fixture,calls,errors,start,settled,choose,search,rows,allRows,layout,open,closeDetail,refresh,screenshot,finish,release:releaseHold};
}
async function check(name,fn){
  if(process.env.WEBCODEX_CASE&&!process.env.WEBCODEX_CASE.split("|").some(part=>name.includes(part)))return;
  activeCase=name;await fn();checks.push(name);console.log("PASS "+name);
}
(async()=>{
  const browser=await chromium.launch({headless:true,...(process.env.WEBCODEX_CHROMIUM?{executablePath:process.env.WEBCODEX_CHROMIUM}:{}),args:["--no-sandbox","--disable-dev-shm-usage"]});
  try{
    for(const count of [0,1,10,11,50,51,100,101]){
      await check("automatic layout boundary: "+count+" unfinished tasks",async()=>{
        const s=await scenario(browser,{tasks:makeTasks(count)});await s.start();
        await s.layout(count<=10?"focus":count<=50?"overview":"dense");
        assert.equal(await s.page.locator("#layout-mode").inputValue(),"auto");
        if(count>60)assert.match(await s.page.locator("#results").textContent(),new RegExp(String(count)));
        if([10,50,100].includes(count))await s.screenshot("boundary-"+count);await s.finish();
      });
    }
    await check("automatic mode waits for all source counts and does not follow search results",async()=>{
      const s=await scenario(browser,{tasks:[...makeTasks(5),...makeTasks(60,{source_id:"windows"})],heldSource:"windows"});
      await s.page.goto(ORIGIN+"/manage");await s.page.locator("#dashboard").waitFor();
      await s.page.waitForFunction(()=>document.querySelectorAll("#tasks .task").length>0);
      assert.notEqual(await s.page.locator("#dashboard").getAttribute("data-layout"),"overview","partial counts do not choose a medium layout");
      s.release();await s.settled();await s.layout("dense");
      await s.search("任務 060");assert.equal((await s.rows()).length,1);await s.layout("dense");
      await s.search("not-a-task");assert.equal((await s.rows()).length,0);await s.layout("dense");await s.finish();
    });
    await check("background count crossing preserves layout; scope change re-evaluates",async()=>{
      const s=await scenario(browser,{tasks:makeTasks(50)});await s.start();await s.layout("overview");
      s.fixture.tasks.push(makeTask(51));await s.refresh();await s.layout("overview");
      await s.choose("source-filter",JSON.stringify(["local","ll1"]));await s.layout("dense");
      await s.choose("project-filter",JSON.stringify(["local","local","kaggle"]));await s.layout("overview");await s.finish();
    });
    await check("manual layout survives refresh, new visit, and filtering",async()=>{
      const s=await scenario(browser,{tasks:makeTasks(101)});await s.start();await s.choose("layout-mode","focus");await s.layout("focus");
      await s.page.reload();await s.settled();await s.layout("focus");
      await s.page.goto(ORIGIN+"/manage");await s.settled();await s.layout("focus");
      assert.equal(await s.page.locator("#layout-mode").inputValue(),"focus");
      await s.choose("layout-mode","auto");await s.layout("dense");await s.finish();
    });
    await check("favorite beyond the first page and same ID on another source remain distinct",async()=>{
      const s=await scenario(browser,{tasks:[...makeTasks(101),makeTask(83,{source_id:"windows",title:"Windows 專用任務 083"})]});
      await s.start();await s.choose("task-order","created");
      assert.ok(!(await s.allRows()).includes("local/task-083"),"local task 83 begins beyond first page");
      await s.search("083");await s.open("local","task-083");await s.page.locator("#favorite-task").click();
      assert.equal(await s.page.locator("#favorite-task").getAttribute("aria-pressed"),"true");
      await s.closeDetail();await s.search("");await s.choose("workspace-view","starred");
      assert.deepEqual(await s.rows(),["local/task-083"]);
      assert.ok(s.calls.some(c=>c.path.endsWith("/local/state")&&c.query.ids&&JSON.parse(c.query.ids).includes("task-083")),"favorite is requested through scoped IDs");
      await s.page.reload();await s.settled();assert.deepEqual(await s.rows(),["local/task-083"]);
      await s.choose("workspace-view","all");await s.search("083");await s.open("windows","task-083");
      assert.equal(await s.page.locator("#favorite-task").getAttribute("aria-pressed"),"false");
      await s.page.locator("#favorite-task").click();await s.closeDetail();await s.search("");await s.choose("workspace-view","starred");
      assert.deepEqual((await s.rows()).sort(),["local/task-083","windows/task-083"]);
      await s.screenshot("favorites-two-sources");await s.finish();
    });
    await check("account preference scopes isolate favorites, recents and saved views",async()=>{
      const s=await scenario(browser,{tasks:makeTasks(10)});await s.start();await s.open("local","task-001");
      await s.page.locator("#favorite-task").click();await s.closeDetail();await clickSettingsControl(s.page,"#save-view");
      await s.page.locator("#view-name").fill("私人工作台");await s.page.locator("#view-dialog form button[type=submit]").click();
      await s.page.locator("#view-dialog").waitFor({state:"hidden"});
      s.fixture.owner="qa-other-owner";await s.page.reload();await s.settled();
      await s.choose("workspace-view","starred");assert.equal((await s.rows()).length,0);
      await s.choose("workspace-view","recent");assert.equal((await s.rows()).length,0);
      assert.equal(await s.page.locator("#saved-views option").filter({hasText:"私人工作台"}).count(),0);
      s.fixture.owner="qa-owner";await s.page.reload();await s.settled();await s.choose("workspace-view","starred");
      assert.deepEqual(await s.rows(),["local/task-001"]);
      assert.equal(await s.page.locator("#saved-views option").filter({hasText:"私人工作台"}).count(),1);await s.finish();
    });
    await check("recent history follows explicit task opens, not task updates or refresh",async()=>{
      const s=await scenario(browser,{tasks:makeTasks(18)});await s.start();await s.choose("layout-mode","dense");
      for(const id of ["task-001","task-008","task-003"]){await s.open("local",id);await s.closeDetail();}
      await s.choose("workspace-view","recent");
      assert.deepEqual((await s.rows()).slice(0,3),["local/task-003","local/task-008","local/task-001"]);
      s.fixture.tasks[0].liveness.conversation.finished_at=now+100;await s.refresh();
      assert.deepEqual((await s.rows()).slice(0,3),["local/task-003","local/task-008","local/task-001"]);
      await s.page.reload();await s.settled();assert.deepEqual((await s.rows()).slice(0,3),["local/task-003","local/task-008","local/task-001"]);await s.finish();
    });
    await check("saved view restores search, source, project, order and layout together",async()=>{
      const s=await scenario(browser,{tasks:[...makeTasks(24),...makeTasks(24,{source_id:"windows"})]});await s.start();
      await s.choose("source-filter",JSON.stringify(["windows","Windows"]));await s.choose("project-filter",JSON.stringify(["windows","local","kaggle"]));
      await s.search("CUDA");await s.choose("task-order","title");await s.choose("layout-mode","dense");
      await clickSettingsControl(s.page,"#save-view");await s.page.locator("#view-name").fill("GPU 工作台");
      await s.page.locator("#view-dialog form button[type=submit]").click();await s.page.locator("#view-dialog").waitFor({state:"hidden"});
      await s.choose("source-filter","");await s.choose("project-filter","");await s.search("");
      await s.choose("task-order","activity");await s.choose("layout-mode","focus");
      await selectControl(s.page,"#saved-views",{label:"GPU 工作台"});await pause(260);await s.settled();
      assert.equal(await s.page.locator("#query").inputValue(),"CUDA");
      assert.equal(await s.page.locator("#source-filter").inputValue(),JSON.stringify(["windows","Windows"]));
      assert.equal(await s.page.locator("#project-filter").inputValue(),JSON.stringify(["windows","local","kaggle"]));
      assert.equal(await s.page.locator("#task-order").inputValue(),"title");await s.layout("dense");
      assert.ok((await s.rows()).every(id=>id.startsWith("windows/")));
      await s.page.reload();await s.settled();assert.equal(await s.page.locator("#saved-views option").filter({hasText:"GPU 工作台"}).count(),1);await s.finish();
    });
    await check("project collapse persists while search exposes matching tasks",async()=>{
      const s=await scenario(browser,{tasks:makeTasks(24)});await s.start();await s.layout("overview");
      const group=s.page.locator(".project-group").first(),heading=group.locator("button.group-heading"),title=await group.locator(".task strong").first().textContent();
      await heading.click();assert.equal(await heading.getAttribute("aria-expanded"),"false");assert.equal(await group.locator(".task:visible").count(),0);
      await s.search(title);assert.equal((await s.rows()).length,1);
      await s.search("");assert.equal(await heading.getAttribute("aria-expanded"),"false");
      await s.refresh();assert.equal(await heading.getAttribute("aria-expanded"),"false");
      await s.page.reload();await s.settled();assert.equal(await heading.getAttribute("aria-expanded"),"false");
      const visible=await s.rows();
      await s.page.locator("#query").focus();await s.page.locator("#query").press("ArrowDown");
      assert.equal(await s.page.evaluate(()=>document.activeElement.dataset.source+"/"+document.activeElement.dataset.task),visible[0],"ArrowDown skips collapsed tasks");
      await s.page.keyboard.press("End");
      assert.equal(await s.page.evaluate(()=>document.activeElement.dataset.source+"/"+document.activeElement.dataset.task),visible.at(-1));
      await s.page.keyboard.press("Home");
      assert.equal(await s.page.evaluate(()=>document.activeElement.dataset.source+"/"+document.activeElement.dataset.task),visible[0]);
      await s.finish();
    });
    await check("attention queue uses explicit requests and reports offline source",async()=>{
      const tasks=makeTasks(12);tasks[0].state="waiting_operator";tasks[0].unanswered_operator_questions=true;tasks[1].state="pending_approval";
      tasks[2].state="ready";tasks[2].liveness.conversation.finished_at=now-86400*3;
      tasks[3].state="running";tasks[3].processes=[{process_id:"p4",status:"running",observed_at:now-600}];tasks[3].liveness.work.running_count=1;
      const s=await scenario(browser,{tasks});await s.start();await s.choose("workspace-view","attention");
      assert.deepEqual((await s.rows()).sort(),["local/task-001","local/task-002"]);
      assert.ok(!(await s.rows()).includes("local/task-003"),"old tool activity is not an operator request");
      s.fixture.offline.add("local");await s.refresh();assert.match(await s.page.locator("#sources").textContent(),/待更新|離線/);
      await s.screenshot("attention-offline");await s.finish();
    });
    await check("search all clears personal view and scopes while preserving query",async()=>{
      const s=await scenario(browser,{tasks:makeTasks(24)});await s.start();await s.choose("workspace-view","starred");await s.search("CUDA");
      await s.page.locator("#task-search-all").click();await pause(260);await s.settled();
      assert.equal(await s.page.locator("#query").inputValue(),"CUDA");assert.equal(await s.page.locator("#workspace-view").inputValue(),"all");
      assert.equal(await s.page.locator("#source-filter").inputValue(),"");assert.equal(await s.page.locator("#project-filter").inputValue(),"");
      assert.ok((await s.rows()).length>0);await s.finish();
    });
    await check("keyboard search and detail navigation preserve selected task",async()=>{
      const s=await scenario(browser,{tasks:makeTasks(24)});await s.start();await s.page.keyboard.press("Control+k");
      assert.equal(await s.page.locator("#query").evaluate(e=>e===document.activeElement),true);
      await s.search("任務 023");await s.page.locator("#query").press("ArrowDown");
      assert.equal(await s.page.locator(".task").evaluate(e=>e===document.activeElement),true);
      await s.page.keyboard.press("Enter");await s.page.locator("#detail h2").filter({hasText:"任務 023"}).waitFor();
      const selected=new URL(s.page.url()).searchParams.get("task");await s.choose("layout-mode","dense");
      assert.equal(new URL(s.page.url()).searchParams.get("task"),selected);await s.finish();
    });
    await check("automatic polling keeps keyboard focus and the visible task anchored",async()=>{
      const s=await scenario(browser,{tasks:makeTasks(101)});await s.page.clock.install();await s.start();await s.layout("dense");
      const row=s.page.locator('.task[data-source="local"][data-task="task-044"]');await row.scrollIntoViewIfNeeded();await row.focus();
      const before=await row.boundingBox();s.fixture.tasks[59].liveness.conversation.finished_at=now+200;
      const startCalls=s.calls.filter(c=>c.path.endsWith("/state")).length;
      await s.page.clock.fastForward(10100);await s.settled();
      assert.ok(s.calls.filter(c=>c.path.endsWith("/state")).length>startCalls,"periodic refresh ran");
      assert.equal(await row.evaluate(e=>e===document.activeElement),true,"same task retains keyboard focus");
      const after=await row.boundingBox();assert.ok(Math.abs(after.y-before.y)<2,"focused task remains at the same visible position");await s.finish();
    });
    await check("mobile search, project and workspace changes return from detail to task results",async()=>{
      const tasks=makeTasks(24);tasks[5].state="waiting_operator";
      const s=await scenario(browser,{tasks,width:390,touch:true});await s.start();
      await s.open("local","task-001");await s.search("CUDA");
      assert.equal(await s.page.locator("#task-list").isVisible(),true);
      assert.equal(new URL(s.page.url()).searchParams.has("task"),false);
      assert.ok((await s.rows()).length>0);
      await s.open("local","task-002");await s.search("");
      await s.choose("project-filter",JSON.stringify(["local","local","webcodex"]));
      assert.equal(await s.page.locator("#task-list").isVisible(),true);
      assert.equal(await s.page.locator("#archive-task").count(),0);
      await s.open("local","task-003");await s.choose("workspace-view","attention");
      assert.equal(await s.page.locator("#task-list").isVisible(),true);
      assert.deepEqual(await s.rows(),["local/task-006"]);await s.finish();
    });
    await check("browser Back restores loaded pages and scroll without stale detail actions",async()=>{
      const s=await scenario(browser,{tasks:makeTasks(101)});await s.start();await s.choose("task-order","created");
      await s.page.locator("#more").click();
      await s.page.waitForFunction(()=>document.querySelectorAll("#tasks .task").length===101);await s.settled();
      assert.equal((await s.allRows()).length,101);
      const row=s.page.locator('.task[data-source="local"][data-task="task-083"]');
      await row.scrollIntoViewIfNeeded();
      const scroll=await s.page.locator("#task-list").evaluate(e=>e.scrollTop);
      await s.open("local","task-083");await s.open("local","task-084");
      await s.page.goBack();await pause(260);await s.settled();
      assert.equal(new URL(s.page.url()).searchParams.get("task"),"task-083");
      assert.match(await s.page.locator("#detail h2").textContent(),/任務 083/);
      await s.page.goBack();await pause(260);await s.settled();
      assert.equal(new URL(s.page.url()).searchParams.has("task"),false);
      assert.equal((await s.allRows()).length,101);
      assert.equal(await s.page.locator("#archive-task").count(),0);
      assert.equal(await s.page.locator("#task-status").count(),0);
      assert.ok(Math.abs(await s.page.locator("#task-list").evaluate(e=>e.scrollTop)-scroll)<2,"Back returns to the same list position");
      assert.equal(new URL(s.page.url()).searchParams.get("pages"),"2");await s.finish();
    });
    await check("status selection exits the incompatible attention workspace",async()=>{
      const tasks=makeTasks(12);tasks[0].state="waiting_operator";
      tasks.push(makeTask(13,{status:"completed",state:"completed"}));
      const s=await scenario(browser,{tasks});await s.start();await s.choose("workspace-view","attention");
      assert.deepEqual(await s.rows(),["local/task-001"]);await s.choose("state-filter","completed");
      assert.equal(await s.page.locator("#workspace-view").inputValue(),"all");
      assert.deepEqual(await s.rows(),["local/task-013"]);await s.finish();
    });
    await check("polling preserves focus on the overview summary card",async()=>{
      const tasks=makeTasks(5);tasks[0].state="waiting_operator";
      const s=await scenario(browser,{tasks});await s.page.clock.install();await s.start();
      const card=s.page.locator('.summary-card[data-state="attention"]');await card.focus();
      await s.page.clock.fastForward(10100);await s.settled();
      assert.equal(await card.evaluate(e=>e===document.activeElement),true);
      await s.finish();
    });
    await check("polling preserves focus on an attention task in the landing summary",async()=>{
      const tasks=makeTasks(5);tasks[0].state="waiting_operator";
      const s=await scenario(browser,{tasks});await s.page.clock.install();await s.start();
      const task=s.page.locator(".landing-task").filter({hasText:tasks[0].title});await task.focus();
      await s.page.clock.fastForward(10100);await s.settled();
      assert.equal(await task.evaluate(e=>e===document.activeElement),true);
      await s.finish();
    });
    await check("named view updates do not duplicate names and deletion keeps the current filters",async()=>{
      const s=await scenario(browser,{tasks:makeTasks(24)});await s.start();await s.search("CUDA");
      await clickSettingsControl(s.page,"#save-view");await s.page.locator("#view-name").fill("常用任務");
      await s.page.locator("#view-submit").click();await s.page.locator("#view-dialog").waitFor({state:"hidden"});
      await s.search("介面");await clickSettingsControl(s.page,"#save-view");await s.page.locator("#view-name").fill("常用任務");
      assert.equal(await s.page.locator("#view-submit").textContent(),"更新組合");
      await s.page.locator("#view-submit").click();await s.page.locator("#view-dialog").waitFor({state:"hidden"});
      assert.equal(await s.page.locator("#saved-views option").filter({hasText:"常用任務"}).count(),1);
      await s.page.reload();await s.settled();await selectControl(s.page,"#saved-views",{label:"常用任務"});
      await pause(260);await s.settled();assert.equal(await s.page.locator("#query").inputValue(),"介面");
      await clickSettingsControl(s.page,"#delete-view");
      assert.equal(await s.page.locator("#saved-views option").filter({hasText:"常用任務"}).count(),0);
      assert.equal(await s.page.locator("#query").inputValue(),"介面");await s.finish();
    });
    await check("mixed running work and an explicit request show the operator action first",async()=>{
      const tasks=makeTasks(5);
      for(const task of tasks.slice(0,2)){
        task.state="pending_approval";task.jobs=[{id:"running",status:"running"},{id:"approval",status:"pending_approval"}];
        task.processes=[{process_id:"live-"+task.id,status:"running",observed_at:now}];task.liveness.work.running_count=1;
      }
      tasks[1].unanswered_operator_questions=true;
      const s=await scenario(browser,{tasks});await s.start();
      assert.equal(await s.page.locator('.task[data-task="task-001"] .status').textContent(),"等待核准");
      assert.equal(await s.page.locator('.task[data-task="task-002"] .status').textContent(),"等待回覆");
      await s.open("local","task-001");
      assert.equal(await s.page.locator(".detail-heading .status").textContent(),"等待核准");
      await s.page.locator("#executions > summary").click();
      assert.match(await s.page.locator("#executions").innerText(),/執行中/);
      await s.finish();
    });
    await check("Back clears a saved-view label whose filters no longer match",async()=>{
      const s=await scenario(browser,{tasks:makeTasks(12)});await s.start();await s.choose("layout-mode","dense");
      const save=async name=>{await clickSettingsControl(s.page,"#save-view");await s.page.locator("#view-name").fill(name);await s.page.locator("#view-submit").click();await s.page.locator("#view-dialog").waitFor({state:"hidden"});};
      await s.search("CUDA");await save("GPU 視圖");await s.open("local","task-002");
      await s.search("介面");await save("介面視圖");await s.open("local","task-001");
      await s.page.goBack();await pause(260);await s.settled();
      await s.page.goBack();await pause(260);await s.settled();
      assert.equal(await s.page.locator("#query").inputValue(),"CUDA");
      assert.equal(await s.page.locator("#saved-views").inputValue(),"");
      await clickSettingsControl(s.page,"#save-view");
      assert.equal(await s.page.locator("#view-name").inputValue(),"");
      await s.page.locator("#view-cancel").click();await s.finish();
    });
    for(const status of [404,503]){
      await check("mobile deep link "+status+" offers a usable return to tasks",async()=>{
        const s=await scenario(browser,{tasks:makeTasks(12),width:390,touch:true,detailErrors:{"unavailable-task":status}});
        await s.start("?task=unavailable-task&selected_source=local&layout=dense");
        await s.page.locator("#detail").getByText("任務讀取失敗",{exact:true}).waitFor();
        const back=s.page.locator("#detail").locator("button,a").filter({hasText:/返回/});
        assert.equal(await back.count(),1);
        await back.click();
        assert.equal(await s.page.locator("#task-list").isVisible(),true);
        assert.equal(new URL(s.page.url()).searchParams.has("task"),false);
        await s.search("任務 011");await s.open("local","task-011");
        assert.match(await s.page.locator("#detail h2").textContent(),/任務 011/);
        await s.finish();
      });
    }
    await check("old source without scale metadata still loads and supports manual mode",async()=>{
      const s=await scenario(browser,{tasks:makeTasks(24),metadata:false});await s.start();assert.equal((await s.rows()).length,24);
      await s.choose("layout-mode","dense");await s.layout("dense");await s.search("任務 023");assert.equal((await s.rows()).length,1);await s.finish();
    });
    for(const [width,touch] of [[1400,false],[390,true],[320,true]]){
      await check(width+"px light/dark layouts have no overflow and preserve usable controls",async()=>{
        const tasks=makeTasks(100);
        tasks[0].title="跨來源任務中心：延續桌面與行動版的探索式測試，修復長標題、狀態回饋、收藏及專案切換的所有實際問題";
        tasks[0].project="project-with-a-deliberately-long-unbroken-name-for-responsive-layout";
        tasks[1].title="GPU CUDA search / regression / 日本語・繁體中文 / task-002";
        const s=await scenario(browser,{tasks,width,touch});await s.start();
        for(const mode of ["focus","overview","dense"]){
          await s.choose("layout-mode",mode);await s.layout(mode);
          for(const theme of ["light","dark"]){
            await s.page.emulateMedia({colorScheme:theme});
            await stablePaint(s.page);
            const metrics=await s.page.evaluate(()=>{
              const rect=element=>{const r=element.getBoundingClientRect();return {x:r.x,y:r.y,width:r.width,height:r.height};};
              const panel=document.getElementById("task-list"),box=panel.getBoundingClientRect(),rows=[...document.querySelectorAll("#tasks .task")].filter(e=>e.getClientRects().length);
              return {rootFont:getComputedStyle(document.documentElement).fontSize,overflow:document.documentElement.scrollWidth>document.documentElement.clientWidth,
                dark:matchMedia("(prefers-color-scheme:dark)").matches,light:matchMedia("(prefers-color-scheme:light)").matches,
                tokens:{panel:getComputedStyle(document.documentElement).getPropertyValue("--panel").trim(),text:getComputedStyle(document.documentElement).getPropertyValue("--text").trim()},
                paints:Object.fromEntries([".task",".group-heading","#refresh",".taskmeta"].map(q=>{const e=document.querySelector(q);if(!e)return[q,null];const c=getComputedStyle(e);return[q,{backgroundColor:c.backgroundColor,color:c.color,opacity:c.opacity,transition:c.transition}];})),
                visibleRows:rows.filter(e=>{const r=e.getBoundingClientRect();return r.top>=Math.max(0,box.top)&&r.bottom<=Math.min(innerHeight,box.bottom);}).length,
                regions:Object.fromEntries([".app-header","#sources","#filters","#work","#task-list","#detail"].map(q=>[q,rect(document.querySelector(q))])),
                controls:[...document.querySelectorAll("button,input,select")].filter(e=>e.getClientRects().length&&!e.closest("dialog:not([open])")).map(e=>({id:e.id,cls:e.className,height:e.getBoundingClientRect().height}))};
            });
            assert.equal(metrics.overflow,false,mode+" "+theme+" must fit viewport");assert.equal(metrics.rootFont,"14.4px");
            for(const c of metrics.controls)assert.ok(c.height+0.1>=(touch?44:36),"control "+(c.id||c.cls)+" is "+c.height+"px");
            if(width===1400 && mode==="dense"){
              const overview=measurements.find(item=>item.width===width&&item.mode==="overview"&&item.theme===theme);
              assert.ok(metrics.visibleRows>=overview.visibleRows,"large-task dense mode exposes at least as many tasks as overview");
            }
            measurements.push({width,mode,theme,...metrics});await s.screenshot("dashboard-"+width+"-"+mode+"-"+theme);
          }
          if(width===1400 && mode==="dense"){
            const target=s.page.locator("#tasks .task").nth(50);
            const source=await target.getAttribute("data-source"),id=await target.getAttribute("data-task");
            const row=s.page.locator('.task[data-source="'+source+'"][data-task="'+id+'"]');
            await row.scrollIntoViewIfNeeded();
            const listScroll=await s.page.locator("#task-list").evaluate(e=>e.scrollTop);
            await s.open(source,id);
            const columns=await s.page.locator("#tasks .task").evaluateAll(rows=>[...new Set(rows.filter(row=>row.getClientRects().length).map(row=>Math.round(row.getBoundingClientRect().x)))]);
            assert.equal(columns.length,1,"dense list becomes one column beside the selected task detail");
            await s.screenshot("dashboard-1400-dense-detail-dark");
            await s.closeDetail();
            assert.equal(await row.evaluate(e=>e===document.activeElement),true,"close detail returns focus to the opened task");
            assert.ok(Math.abs(await s.page.locator("#task-list").evaluate(e=>e.scrollTop)-listScroll)<2,"close detail restores the dense list scroll position");
          }
        }
        await s.finish();
      });
    }
    fs.writeFileSync(path.join(output,"dashboard.json"),JSON.stringify({checks,measurements,pageErrors:[],fixtureOnly:true},null,2));
    console.log(JSON.stringify({passed:checks.length,evidence:output}));
  }catch(error){
    if(activePage&&!activePage.isClosed()){
      await activePage.screenshot({path:path.join(output,"failure.png"),fullPage:true}).catch(()=>{});
      fs.writeFileSync(path.join(output,"failure.txt"),activeCase+"\n"+String(error.stack||error)+"\n"+JSON.stringify(activeDebug,null,2)+"\n"+await activePage.locator("body").innerText().catch(()=>""),"utf8");
    }
    throw error;
  }finally{await browser.close();}
})().catch(error=>{console.error("FAIL "+activeCase+"\n"+(error.stack||error));process.exitCode=1;});
