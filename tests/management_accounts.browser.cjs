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
const ORIGIN="http://dashboard-accounts.test";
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
    summary:"已完成檢查，整理可用成果。",status:"active",state:"ready",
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
async function scenario(browser,{tasks=makeTasks(24),width=1400,touch=false,colorScheme="light",sources,metadata=true,heldSource,detailErrors={},passwordEnabled=true,tokenLoginEnabled=false}={}){
  const sourceIds=sources||[...new Set(tasks.map(t=>t.source_id))];
  if(!sourceIds.length)sourceIds.push("local");
  const definitions=sourceIds.map(id=>({id,label:id==="local"?"ll1":"Windows",runner_labels:{},can_update_tasks:true}));
  const context=await browser.newContext({viewport:{width,height:900},locale:"zh-TW",timezoneId:"Asia/Taipei",hasTouch:touch,isMobile:touch,colorScheme});
  const page=await context.newPage(),errors=[],calls=[],network=[];
  page.setDefaultTimeout(12000);activePage=page;activeDebug={errors,calls};
  page.on("pageerror",error=>errors.push(error.message));
  page.on("request",request=>network.push(request.url()));
  const fixture={tasks,offline:new Set(),metadata,heldSource,holdUsed:false,owner:"account-a",authenticated:true};
  let releaseHold,releaseDetail,releaseInitialRefresh;
  const held=new Promise(resolve=>{releaseHold=resolve;}),heldDetail=new Promise(resolve=>{releaseDetail=resolve;}),heldInitialRefresh=new Promise(resolve=>{releaseInitialRefresh=resolve;});
  await page.route("**/*",async route=>{
    const request=route.request(),url=new URL(request.url()),p=url.pathname;
    if(url.origin!==ORIGIN)return route.abort("blockedbyclient");
    if(p==="/manage")return route.fulfill({contentType:"text/html; charset=utf-8",body:html});
    const bearer=request.headers().authorization?.replace(/^Bearer /,"");
    if(bearer&&!tokenLoginEnabled){fixture.owner=bearer;fixture.authenticated=true;}
    const call={owner:fixture.owner,path:p,method:request.method(),authorization:request.headers().authorization,query:Object.fromEntries(url.searchParams),completed:false};
    calls.push(call);
    const answer=async(body,status=200)=>{await route.fulfill({json:body,status}).catch(()=>{});call.completed=true;};
    if(p.endsWith("/session"))return answer({authenticated:fixture.authenticated,password_enabled:passwordEnabled,token_login_enabled:tokenLoginEnabled,owner:fixture.owner});
    if(p.endsWith("/logout")){fixture.authenticated=false;return answer({authenticated:false});}
    if(p.endsWith("/login")){
      const owner=tokenLoginEnabled?{"synthetic-token-for-account-a":"account-a","synthetic-token-for-account-b":"account-b"}[bearer]:request.postDataJSON().username;
      if(!owner)return answer({error:"Token 無效"},401);
      fixture.owner=owner;fixture.authenticated=true;return answer({authenticated:true});
     }
    if(!fixture.authenticated)return answer({error:"Synthetic session expired"},401);
    if(p.endsWith("/state")&&fixture.expireNextState){fixture.expireNextState=false;fixture.authenticated=false;return answer({error:"Synthetic session expired"},401);}
    if(p.endsWith("/sources"))return answer({sources:definitions,preference_scope:fixture.owner});
    if(p.endsWith("/connections"))return answer({incidents:[],sources:[],availability:[],observed_at:now});
    const source=/\/sources\/([^/]+)\//.exec(p)?.[1]||"local";
    const pool=fixture.tasks.filter(t=>t.source_id===source&&(!t.owner||t.owner===fixture.owner));
    if(p.endsWith("/refresh")){
      if(fixture.holdInitialRefresh&&!fixture.initialRefreshHeld&&call.owner==="account-a"){fixture.initialRefreshHeld=true;await heldInitialRefresh;}
      return answer({updates:[],observed_at:now});
    }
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
      return answer({tasks:rows.slice(0,limit),total_count:rows.length,next_offset:rows.length>limit?limit:null,...(fixture.metadata&&fixture.legacySource!==source?{scope_counts:counts}:{}),
        projects:[...new Set(pool.map(t=>t.project))].sort().map(project=>({runner:"local",project,environment_label:source==="local"?"ll1":"Windows"})),
        runners:[{id:"local",online:true,last_seen:now}],observed_at:now});
    }
    const match=/\/tasks\/([^/]+)(?:\/(handoff))?$/.exec(p),task=match&&pool.find(t=>t.id===decodeURIComponent(match[1]));
    if(match&&detailErrors[decodeURIComponent(match[1])])return answer({error:"指定任務暫時無法讀取"},detailErrors[decodeURIComponent(match[1])]);
    if(task&&match[2])return answer({handoff:{summary:task.summary,plan:[],unread_outputs:[]},continuation_prompt:"Continue "+task.id});
    if(task&&fixture.heldDetail===task.id&&!fixture.detailHoldUsed){fixture.detailHoldUsed=true;await heldDetail;}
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
    const task=fixture.tasks.find(t=>t.source_id===source&&t.id===id&&(!t.owner||t.owner===fixture.owner));
    await page.locator("#detail h2").filter({hasText:task.title}).waitFor();await settled();
  };
  const closeDetail=async()=>{const c=page.locator("#close-detail");if(await c.isVisible())await c.click();else if(await page.locator("#task-list-back").isVisible())await page.locator("#task-list-back").click();};
  const refresh=async()=>{await page.locator("#refresh").click();await settled();};
  const screenshot=async name=>page.screenshot({path:path.join(output,name+".png"),fullPage:false,animations:"disabled"});
  const finish=async()=>{
    assert.deepEqual(errors,[],"no uncaught page errors");
    assert.ok(network.every(url=>url.startsWith(ORIGIN+"/")||url.startsWith("data:")),"only isolated fixture origin contacted");
    assert.ok(calls.filter(c=>c.method!=="GET").every(c=>c.method==="POST"&&["/refresh","/login","/logout"].some(suffix=>c.path.endsWith(suffix))),"no task mutation request");
    await context.close();if(activePage===page)activePage=null;
  };
  return {context,page,fixture,calls,errors,start,settled,choose,search,rows,allRows,layout,open,closeDetail,refresh,screenshot,finish,release:releaseHold,releaseDetail,releaseInitialRefresh};
}


const reports=[];
const accountTasks=sameIds=>[
  ...makeTasks(10,{owner:"account-a",project:"a-project"}).map((t,i)=>({...t,id:"a-"+(i+1),title:"Alpha "+(i+1)+" · 分析",summary:"Account A result"})),
  ...makeTasks(10,{owner:"account-b",project:"b-project"}).map((t,i)=>({...t,id:(sameIds?"a-":"b-")+(i+1),title:"Beta "+(i+1)+" · 驗證",summary:"Account B result"}))
];
async function check(name,fn){
  if(process.env.WEBCODEX_CASE&&!process.env.WEBCODEX_CASE.split("|").some(part=>name.includes(part)))return;
  activeCase=name;await fn();reports.push({name,passed:true});console.log("PASS "+name);
}
async function loginAs(s,owner,passwordEnabled=true){
  await s.page.locator("#auth").waitFor();
  await s.page.waitForFunction(()=>!document.getElementById("login").disabled);
  if(passwordEnabled)await s.page.locator("#username").fill(owner);
  await s.page.locator("#credential").fill(passwordEnabled?"synthetic-password":owner);
  await s.page.locator("#login").click();
  await s.page.waitForFunction(()=>document.getElementById("auth").hidden);
  await s.settled();
}
async function logout(s){
  await s.page.locator("#logout").click();
  await s.page.locator("#auth").waitFor();
  await s.page.waitForFunction(()=>!document.getElementById("login").disabled);
}
async function assertClean(s,count=10){
  for(const id of ["query","source-filter","project-filter"])assert.equal(await s.page.locator("#"+id).inputValue(),"",id+" reset");
  assert.equal(await s.page.locator("#workspace-view").inputValue(),"all");
  assert.equal(await s.page.locator("#state-filter").inputValue(),"unfinished");
  assert.equal(new URL(s.page.url()).searchParams.get("task"),null,"no inherited task");
  assert.equal(await s.page.locator("#detail").getAttribute("data-task"),null,"no selected detail");
  assert.equal((await s.rows()).length,count,"new account tasks immediately visible");
}
async function rememberAContext(s){
  await s.choose("project-filter",JSON.stringify(["local","local","a-project"]));
  await s.search("Alpha");
  await s.open("local","a-1");
  await s.page.locator("#favorite-task").click();
  await s.closeDetail();
  await s.open("local","a-2");
}
const detailCalls=(s,owner)=>s.calls.filter(c=>c.owner===owner&&/\/tasks\/[^/]+$/.test(c.path));
(async()=>{
 const browser=await chromium.launch({headless:true,...(process.env.WEBCODEX_CHROMIUM?{executablePath:process.env.WEBCODEX_CHROMIUM}:{}),args:["--no-sandbox","--disable-dev-shm-usage","--disable-gpu","--disable-background-networking","--renderer-process-limit=2"]});
 try{
  for(const width of [1400,390]){
   for(const sameIds of [false,true]){
    await check("A -> B -> A isolation; "+(sameIds?"same IDs":"distinct IDs")+"; "+width,async()=>{
     const s=await scenario(browser,{tasks:accountTasks(sameIds),width,touch:width===390});await s.start();await rememberAContext(s);
     await logout(s);assert.equal(new URL(s.page.url()).search,"","logout clears route");
     await loginAs(s,"account-b");await assertClean(s);
     assert.equal(detailCalls(s,"account-b").length,0,"B did not request A's previous task");
     await s.screenshot("account-b-"+(sameIds?"same":"distinct")+"-"+width);
     await s.page.goBack();await s.settled();await assertClean(s);
     assert.equal(detailCalls(s,"account-b").length,0,"Back does not request foreign detail");
     await s.open("local",sameIds?"a-1":"b-1");assert.equal(await s.page.locator("#favorite-task").getAttribute("aria-pressed"),"false","B has no A favorite");
     await s.page.locator("#favorite-task").click();
     await logout(s);await loginAs(s,"account-a");await assertClean(s);
     await s.open("local","a-1");assert.equal(await s.page.locator("#favorite-task").getAttribute("aria-pressed"),"true","A retains own favorite");
     assert.match(await s.page.locator("#detail h2").innerText(),/^Alpha/);
     await s.finish();
    });
   }
   await check("fresh same-account deep link and reload preserve selection; "+width,async()=>{
    const s=await scenario(browser,{tasks:accountTasks(false),width,touch:width===390});
    const p=new URLSearchParams({q:"Alpha",project:JSON.stringify(["local","local","a-project"]),selected_source:"local",task:"a-1",layout:"dense"});
    await s.start("?"+p.toString());await s.page.locator("#detail h2").filter({hasText:"Alpha 1 · 分析"}).waitFor();
    await s.page.reload();await s.settled();
    assert.equal(await s.page.locator("#query").inputValue(),"Alpha");
    assert.equal(await s.page.locator("#layout-mode").inputValue(),"dense");
    assert.equal(new URL(s.page.url()).searchParams.get("task"),"a-1");
    assert.match(await s.page.locator("#detail h2").innerText(),/^Alpha 1/);
    await s.finish();
   });
   await check("owner changed before reload drops account A route; "+width,async()=>{
    const s=await scenario(browser,{tasks:accountTasks(true),width,touch:width===390});await s.start();await rememberAContext(s);
    s.fixture.owner="account-b";await s.page.reload();await s.settled();await assertClean(s);
    assert.equal(detailCalls(s,"account-b").length,0);
    await s.finish();
   });
   await check("session expiry then B login clears route; "+width,async()=>{
    const s=await scenario(browser,{tasks:accountTasks(false),width,touch:width===390});await s.start();await rememberAContext(s);
    s.fixture.expireNextState=true;await s.page.locator("#refresh").click();await s.page.locator("#auth").waitFor();
    assert.equal(new URL(s.page.url()).search,"");
    await loginAs(s,"account-b");await assertClean(s);
    assert.equal(detailCalls(s,"account-b").length,0);
    await s.finish();
   });
  }
  for(const width of [1400,390]){
   await check("token session survives browser reload; "+width,async()=>{
    const s=await scenario(browser,{tasks:accountTasks(false),width,touch:width===390,passwordEnabled:false,tokenLoginEnabled:true});
    s.fixture.authenticated=false;await s.page.goto(ORIGIN+"/manage");await s.page.locator("#auth").waitFor();
    const signIn=async secret=>{await s.page.locator("#credential").fill(secret);await s.page.locator("#login").click();await s.page.waitForFunction(()=>document.getElementById("auth").hidden);await s.settled();};
    await signIn("synthetic-token-for-account-a");await rememberAContext(s);
    const login=s.calls.find(c=>c.path.endsWith("/login"));
    assert.equal(login.authorization,"Bearer synthetic-token-for-account-a","token is exchanged once at login");
    assert.ok(s.calls.filter(c=>!c.path.endsWith("/login")).every(c=>!c.authorization),"subsequent API requests use the management session");
    assert.equal(await s.page.locator("#credential").inputValue(),"");
    const secrets=await s.page.evaluate(()=>JSON.stringify([localStorage,sessionStorage,location.href]));
    assert.ok(!secrets.includes("synthetic-token-for-account-a"),"raw token is absent from browser storage and URLs");
    await s.page.reload();await s.settled();
    assert.equal(await s.page.locator("#auth").isVisible(),false);
    assert.equal(await s.page.locator("#query").inputValue(),"Alpha");
    assert.equal(new URL(s.page.url()).searchParams.get("task"),"a-2");
    assert.match(await s.page.locator("#detail h2").innerText(),/^Alpha 2/);
    assert.equal(s.calls.filter(c=>c.path.endsWith("/login")).length,1,"reload does not require another credential exchange");
    await logout(s);await s.page.reload();await s.page.locator("#auth").waitFor();
    await signIn("synthetic-token-for-account-b");await assertClean(s);
    assert.ok((await s.page.locator("#tasks").innerText()).includes("Beta"));
    assert.ok(!(await s.page.locator("#tasks").innerText()).includes("Alpha"));
    s.fixture.expireNextState=true;await s.page.locator("#refresh").click();await s.page.locator("#auth").waitFor();
    assert.equal(await s.page.locator("#credential").inputValue(),"");
    assert.ok(s.calls.filter(c=>!c.path.endsWith("/login")).every(c=>!c.authorization));
    await s.finish();
   });
  }
  await check("slow initial A connect cannot return B to sign-in",async()=>{
   const s=await scenario(browser,{tasks:accountTasks(true),passwordEnabled:false});
   s.fixture.holdInitialRefresh=true;
   await s.page.goto(ORIGIN+"/manage");
   await s.page.locator("#dashboard").waitFor();
   while(!s.fixture.initialRefreshHeld)await pause(10);
   await logout(s);await loginAs(s,"account-b",false);await assertClean(s);
   s.releaseInitialRefresh();await pause(200);
   assert.equal(await s.page.locator("#dashboard").isVisible(),true,"B dashboard remains visible after A startup finishes");
   assert.equal(await s.page.locator("#auth").isVisible(),false,"stale startup does not show sign-in");
   assert.equal(await s.page.locator("#auth-error").textContent(),"");
   await assertClean(s);await s.finish();
  });
  await check("delayed A detail cannot repopulate B in same document",async()=>{
   const s=await scenario(browser,{tasks:accountTasks(true),passwordEnabled:false});await s.start();
   s.fixture.heldDetail="a-1";await s.page.locator('.task[data-task="a-1"]').click();
   while(!s.fixture.detailHoldUsed)await pause(10);
   await logout(s);await loginAs(s,"account-b",false);await assertClean(s);
   s.releaseDetail();await pause(200);await assertClean(s);
   assert.equal(detailCalls(s,"account-b").length,0);
   assert.ok((await s.page.locator("#tasks").innerText()).includes("Beta"));
   assert.ok(!(await s.page.locator("#tasks").innerText()).includes("Alpha"));
   await s.finish();
  });
 }finally{await browser.close();}
 fs.writeFileSync(path.join(output,"accounts.json"),JSON.stringify({checks:reports},null,2));
 console.log("ACCOUNTS_DONE "+reports.length);
})().catch(async error=>{
 if(activePage&&!activePage.isClosed())await activePage.screenshot({path:path.join(output,"account-failure.png")}).catch(()=>{});
 fs.writeFileSync(path.join(output,"accounts.json"),JSON.stringify({checks:reports,failure:{name:activeCase,error:String(error.stack||error),calls:activeDebug?.calls?.slice(-20),errors:activeDebug?.errors}},null,2));
 console.error(error.stack||error);process.exitCode=1;
});
