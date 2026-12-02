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
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const {chromium} = require("playwright");

(async () => {
  const root = path.resolve(__dirname, "..");
  const output = process.env.WEBCODEX_UI_EVIDENCE || fs.mkdtempSync(path.join(os.tmpdir(), "webcodex-navigation-"));
  const baseline = process.argv.includes("--baseline");
  const html = fs.readFileSync(process.env.WEBCODEX_TEST_HTML || path.join(root, "src/webcodex/management.html"), "utf8");
  fs.mkdirSync(output, {recursive:true});
  const now = Date.now()/1000;
  const make = (id, project, title, source="local", i=0, status="active") => ({
    id, project, title, source_id:source, source_label:source==="local"?"ll1":"Windows",
    environment_label:source==="local"?"ll1":"Windows", runner:"local", status,
    state:"ready", runner_online:true, archived:false, updated:now-i*10,
    created_at:now-i*100, started_at:now-i*100, summary:"進度摘要 "+title,
    processes:[], jobs:[], liveness:{observed_at:now,runner_last_seen:now,conversation:{finished_at:now-i*10},work:{running_count:0,pending_count:0}}
  });
  const fixtures = [
    make("santa-cuda","kaggle","Santa 2026 independent CUDA search on HDD","local",20),
    make("santa-2","kaggle","Santa 2026：延續最佳解、擴充搜尋並攻取第一名","local",1),
    make("kanso","kanso","Kanso 獨立探索式產品驗收","local",2),
    make("course","course-hub","Course Hub：學習引擎及回歸","windows",3),
    make("same-id","kaggle","Google VQCC：量子電路競賽","local",4),
    make("same-id","webcodex","Windows 儀錶板驗收","windows",5),
    ...Array.from({length:18},(_,i)=>make("active-"+i,["kaggle","training-atlas","markword","pinlens"][i%4],["智慧建築能源實驗","產品審查與改善","產品探索式測試","效能回歸"][i%4]+" "+i,i%6===0?"windows":"local",i+6)),
    ...Array.from({length:96},(_,i)=>make("old-"+i,i===95?"a-first":"historical","Historical completed "+i,"local",i+30,"completed"))
  ];
  fixtures[0].summary = "獨立 GPU 搜尋，正在整理更佳結果";
  const sources = [{id:"local",label:"ll1",runner_labels:{},can_update_tasks:true},{id:"windows",label:"Windows",runner_labels:{},can_update_tasks:true}];
  const key = t => t.source_id+"/"+t.id;
  const fields = t => [t.id,t.title,t.project,t.runner,t.summary].join(" ").toLowerCase();
  const priority = t => t.archived?4:t.status==="completed"?3:2;
  const cmp = (a,b) => a<b?-1:a>b?1:0;
  function sortTasks(tasks, order) {
    return tasks.sort((a,b)=>{
      if(order==="project")return cmp(a.project.toLowerCase(),b.project.toLowerCase())||cmp(a.title.toLowerCase(),b.title.toLowerCase())||b.created_at-a.created_at||cmp(key(a),key(b));
      if(order==="title")return cmp(a.title.toLowerCase(),b.title.toLowerCase())||cmp(a.project.toLowerCase(),b.project.toLowerCase())||b.created_at-a.created_at||cmp(key(a),key(b));
      if(order==="created")return b.created_at-a.created_at||cmp(key(a),key(b));
      return priority(a)-priority(b)||b.liveness.conversation.finished_at-a.liveness.conversation.finished_at||b.updated-a.updated||cmp(key(a),key(b));
    });
  }
  const browser=await chromium.launch({headless:true,...(process.env.WEBCODEX_CHROMIUM?{executablePath:process.env.WEBCODEX_CHROMIUM}:{}),args:["--no-sandbox","--disable-dev-shm-usage"]});
  const measurements=[],checks=[];
  async function setup(width, touch, tasks=fixtures) {
    const context=await browser.newContext({viewport:{width,height:900},locale:"zh-TW",timezoneId:"Asia/Taipei",hasTouch:touch,isMobile:touch});
    const page=await context.newPage(),errors=[],calls=[];
    page.on("pageerror",e=>errors.push(e.message));
    await page.route("http://task-navigation.test/**",route=>{
      const req=route.request(),u=new URL(req.url()),p=u.pathname;
      if(p==="/manage")return route.fulfill({contentType:"text/html; charset=utf-8",body:html});
      calls.push({path:p,method:req.method(),query:u.search});
      if(p.endsWith("/session"))return route.fulfill({json:{authenticated:true,password_enabled:true}});
      if(p.endsWith("/sources"))return route.fulfill({json:{sources}});
      if(p.endsWith("/connections"))return route.fulfill({json:{incidents:[],sources:[],availability:[],observed_at:now}});
      const source=p.includes("/windows/")?"windows":"local",pool=tasks.filter(t=>t.source_id===source);
      if(p.endsWith("/refresh"))return route.fulfill({json:{updates:[],observed_at:now}});
      if(p.endsWith("/state")){
        const query=u.searchParams.get("q")?.toLowerCase()||"",state=u.searchParams.get("state"),project=u.searchParams.get("project"),runner=u.searchParams.get("runner"),env=u.searchParams.get("environment"),archive=u.searchParams.get("archived"),order=u.searchParams.get("order");
        const matching=sortTasks(pool.filter(t=>(!query||(u.searchParams.get("match")==="terms"?query.split(/\s+/).every(term=>fields(t).includes(term)):fields(t).includes(query)))&&(!project||t.project===project)&&(!runner||t.runner===runner)&&(!env||t.environment_label===env)&&(archive==="all"||Boolean(t.archived)===(archive==="archived"))&&(state==="all"||state==="unfinished"&&t.status!=="completed"||state==="completed"&&t.status==="completed")),order);
        const limit=Number(u.searchParams.get("window")||60);
        return route.fulfill({json:{tasks:matching.slice(0,limit),total_count:matching.length,next_offset:matching.length>limit?limit:null,projects:[...new Set(pool.map(t=>t.project))].sort().map(project=>({runner:"local",project,environment_label:source==="local"?"ll1":"Windows"})),runners:[{id:"local",online:true,last_seen:now}],observed_at:now}});
      }
      const t=pool.find(t=>t.id===p.split("/").at(-1));
      if(t)return route.fulfill({json:{...t,outputs:[],errors:[],observed_at:now}});
      return route.fulfill({json:{error:"unknown fixture route"},status:404});
    });
    const ready=()=>page.waitForFunction(()=>!document.getElementById("refresh").disabled);
    const search=async q=>{await page.locator("#query").fill(q);await page.waitForTimeout(280);await ready();};
    const filter=async (id,value)=>{await selectControl(page,"#"+id,value);await page.waitForTimeout(280);await ready();};
    const rows=()=>page.locator(".task").evaluateAll(e=>e.map(x=>x.dataset.source+"/"+x.dataset.task));
    const geometry=()=>page.evaluate(()=>({
      root:getComputedStyle(document.documentElement).fontSize,
      overflow:document.documentElement.scrollWidth>document.documentElement.clientWidth,
      dimensions:Object.fromEntries([".app-header","#sources","#filters","#work","#task-list",".list-heading",".task"].map(s=>{const r=document.querySelector(s).getBoundingClientRect();return[s,{x:r.x,y:r.y,width:r.width,height:r.height}]})),
      controls:document.getElementById("task-order")?document.getElementById("task-order").getBoundingClientRect().height:null
    }));
    await page.goto("http://task-navigation.test/manage");await page.locator(".task").first().waitFor();await ready();
    return {context,page,ready,search,filter,rows,geometry,errors,calls};
  }
  try {
    for(const [width,touch] of [[1400,false],[390,true],[320,true]]){
      const {context,page,ready,search,filter,rows,geometry,errors,calls}=await setup(width,touch);
      const prefix=baseline?"before":"after", initial=await geometry();
      assert.equal((await rows()).length,24);
      await page.screenshot({path:path.join(output,prefix+"-navigation-"+width+".png")});
      assert.equal(initial.overflow,false);
      await search("Santa CUDA");
      if(baseline)assert.equal((await rows()).length,0,"baseline misses separated keywords");
      else {
        assert.deepEqual(await rows(),["local/santa-cuda"]);
        await page.locator("#query").press("Enter");
        await page.locator("#detail h2").filter({hasText:"Santa 2026 independent CUDA"}).waitFor();
        assert.equal(new URL(page.url()).searchParams.get("task"),"santa-cuda");
        checks.push(width+"px multi-term search and Enter opens the exact task");
      }
      await search("");
      await filter("project-filter",JSON.stringify(["local","local","kanso"]));
      await search("Santa");
      assert.equal((await rows()).length,0);
      await page.screenshot({path:path.join(output,prefix+"-empty-"+width+".png")});
      if(!baseline){
        await page.getByRole("button",{name:"搜尋全部任務",exact:true}).click();
        await page.waitForTimeout(280);await ready();
        assert.deepEqual((await rows()).sort(),["local/santa-2","local/santa-cuda"]);
        assert.equal(await page.locator("#project-filter").inputValue(),"");
        assert.equal(await page.locator("#state-filter").inputValue(),"all");
        assert.equal(await page.locator("#query").inputValue(),"Santa");
        checks.push(width+"px zero-result recovery preserves search and searches all scopes");
      }
      await search("");
      await filter("project-filter","");
      await filter("state-filter","unfinished");
      const before=await rows();
      fixtures[0].liveness.conversation.finished_at=now+10;
      await page.locator("#refresh").click();await ready();
      if(baseline){
        assert.notDeepEqual(await rows(),before);
        checks.push(width+"px reproduced reorder and no independent scope recovery");
      }else{
        await filter("task-order","project");
        const ordered=await rows();
        fixtures[1].liveness.conversation.finished_at=now+20;
        await page.locator("#refresh").click();await ready();
        assert.deepEqual(await rows(),ordered,"project order stays stable across activity");
        await page.screenshot({path:path.join(output,"after-project-"+width+".png")});
        await page.reload();await page.locator(".task").first().waitFor();await ready();
        assert.equal(await page.locator("#task-order").inputValue(),"project");
        assert.deepEqual(await rows(),ordered);
        await filter("state-filter","all");
        assert.ok((await rows()).includes("local/old-95"),"project sort applies before pagination");
        assert.match(await page.locator("#results").textContent(),/120/);
        await page.locator("#more").click();await ready();
        await page.waitForFunction(()=>document.querySelectorAll(".task").length===120);
        await filter("task-order","created");
        assert.equal((await rows())[0],"local/santa-2");
        await filter("state-filter","unfinished");
        await filter("task-order","title");
        assert.equal((await rows())[0],"local/same-id","name sort starts with the first source");
        assert.equal((await rows()).filter(id=>id.startsWith("windows/"))[0],"windows/course","each source keeps name order");
        await page.keyboard.press("Control+k");
        assert.equal(await page.locator("#query").evaluate(el=>document.activeElement===el),true);
        await search("same-id");
        assert.deepEqual((await rows()).sort(),["local/same-id","windows/same-id"]);
        await page.locator('.task[data-source="windows"][data-task="same-id"]').click();
        await page.locator("#detail h2").filter({hasText:"Windows 儀錶板驗收"}).waitFor();
        assert.equal(new URL(page.url()).searchParams.get("selected_source"),"windows");
        checks.push(width+"px stable project/title/created sorting, pagination, URL reload, source-qualified duplicate IDs, keyboard quick search");
      }
      assert.equal(errors.length,0);
      assert.ok(calls.filter(c=>c.method==="POST").every(c=>c.path.endsWith("/refresh")));
      measurements.push({width,initial});
      await context.close();
      fixtures[0].liveness.conversation.finished_at=now-200;fixtures[1].liveness.conversation.finished_at=now-10;
    }
    // Render a recent real task-title snapshot, using no live API writes or credentials.
    if(process.env.WEBCODEX_ACTIVE_SNAPSHOT){
      const live=JSON.parse(fs.readFileSync(process.env.WEBCODEX_ACTIVE_SNAPSHOT)).map((t,i)=>({...make(t.id,t.project,t.title,"local",i),summary:t.summary}));
      for(const [width,touch] of [[1400,false],[390,true]]){
        const {context,page,filter,ready}=await setup(width,touch,live);
        if(!baseline)await filter("task-order","project");
        await ready();await page.screenshot({path:path.join(output,(baseline?"before":"after")+"-real-titles-"+width+".png")});
        await context.close();
      }
    }
    const result={baseline,measurements,checks};
    fs.writeFileSync(path.join(output,(baseline?"baseline":"navigation")+".json"),JSON.stringify(result,null,2));
    console.log(JSON.stringify(result));
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
