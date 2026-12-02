"use strict";
// Synthetic browser workflows only: every HTTP request is fulfilled or aborted here.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { chromium } = require(process.env.WEBCODEX_PLAYWRIGHT || "playwright");
const root = path.resolve(__dirname, "..");
const html = fs.readFileSync(process.env.WEBCODEX_TEST_HTML || path.join(root, "src/webcodex/management.html"), "utf8");
const output = process.env.WEBCODEX_UI_EVIDENCE || fs.mkdtempSync(path.join(os.tmpdir(), "webcodex-workflow-"));
fs.mkdirSync(output, {recursive: true});
const ORIGIN = "https://dashboard-workflow.test";
const now = Date.now() / 1000;
const checks = [], failures = [];
let current, caseName = "startup";
const copy = value => JSON.parse(JSON.stringify(value));
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
async function until(predicate, message, timeout = 12000) {
  const started = Date.now();
  while (!(await predicate())) {
    if (Date.now() - started > timeout) throw new Error(message);
    await pause(25);
  }
}
function task(id, options = {}) {
  return {
    id, source_id: "local", source_label: "ll1", environment_label: "ll1",
    runner: "local", project: "webcodex", title: id + " · 工作流程測試",
    summary: "檢查目前任務與處理下一步。", status: "active", state: "ready",
    archived: false, runner_online: true, created_at: now - 100, started_at: now - 90,
    updated: now, jobs: [], processes: [], outputs: [], errors: [], plan: [],
    unanswered_operator_questions: false, pending_questions: [], answered_questions: [],
    liveness: {observed_at: now, runner_last_seen: now, conversation: {finished_at: now},
      work: {running_count: 0, pending_count: 0, unconfirmed_count: 0}},
    ...options
  };
}
function fixtures() {
  const outputLines = Array.from({length: 180}, (_, i) =>
    "Line " + String(i + 1).padStart(3, "0") + ": processing an isolated batch.");
  outputLines[4] = "First Needle match.";
  outputLines[100] = "Second needle match; literal [a+b] stays plain text.";
  outputLines[150] = '<img src=x onerror="window.__workflowInjected=true">';
  return [
    task("questions-a", {
      state: "waiting_operator", unanswered_operator_questions: true,
      pending_questions: [
        {id: "question-one", question: "請選擇這次驗收環境", created: now - 20},
        {id: "question-two", question: "哪個輸出檔案要保留？", created: now - 10}
      ]
    }),
    task("approval-b", {
      state: "pending_approval",
      jobs: [{job_id: "approval-one", id: "approval-one", tool: "exec_command", status: "pending_approval", created: now - 5, updated: now - 5}]
    }),
    task("logs-c", {
      outputs: [
        {process_id: "log-success", status: "completed", display_status: "completed", exit_code: 0, observed_at: now, output: outputLines.join("\n")},
        {process_id: "log-failed", status: "failed", display_status: "failed", exit_code: 2, observed_at: now, output: "Needle failure: build stopped at the compile step."}
      ],
      errors: [{job_id: "error-one", tool: "exec_command", status: "failed", updated: now,
        result: {message: "workflow exploded", code: "E_WORKFLOW"}}]
    }),
    task("logs-d", {
      outputs: [{process_id: "other-log", status: "completed", display_status: "completed", exit_code: 0, observed_at: now, output: "Another task has independent search state."}]
    })
  ];
}
const unfinished = t => !t.archived && t.status !== "completed";
const attention = t => unfinished(t) && (t.unanswered_operator_questions ||
  ["waiting_operator", "pending_approval", "project_changed"].includes(t.state) ||
  t.jobs.some(job => job.status === "pending_approval"));
const active = t => unfinished(t) && t.jobs.some(job => ["running", "queued"].includes(job.status));
async function scenario(browser, {width = 1400, accounts = false} = {}) {
  const context = await browser.newContext({
    viewport: {width, height: 900}, locale: "zh-TW", timezoneId: "Asia/Taipei",
    isMobile: width < 500, hasTouch: width < 500
  });
  await context.addInitScript(() => {
    window.__workflowNotificationRequests = 0;
    window.__workflowNotifications = [];
    class TestNotification {
      static permission = "default";
      static async requestPermission() {
        window.__workflowNotificationRequests++;
        TestNotification.permission = "granted";
        return "granted";
      }
      constructor(title, options) { window.__workflowNotifications.push({title, options}); }
      close() {}
    }
    Object.defineProperty(window, "Notification", {value: TestNotification, configurable: true});
  });
  const page = await context.newPage(), calls = [], errors = [], network = [], holds = [];
  const hold = predicate => {
    let release;
    const entry = {predicate, used: false, released: false, gate: new Promise(resolve => { release = resolve; })};
    entry.release = () => { entry.released = true; release(); };
    holds.push(entry); return entry;
  };
  page.setDefaultTimeout(12000);
  page.on("pageerror", error => errors.push(error.message));
  page.on("request", request => network.push(request.url()));
  const data = fixtures();
  const fixture = {
    rows: accounts ? ["account-a", "account-b"].flatMap(owner =>
      copy(data).map(t => ({...t, owner, title: owner + " " + t.title}))) : data,
    owner: "account-a", authenticated: true, offline: new Set(), canWrite: true, answers: [], answerFailures: new Map()
  };
  await page.route("**/*", async route => {
    const request = route.request(), url = new URL(request.url()), p = url.pathname;
    if (url.origin !== ORIGIN) return route.abort("blockedbyclient");
    if (p === "/manage") return route.fulfill({contentType: "text/html; charset=utf-8", body: html});
    const call = {path: p, method: request.method(), owner: fixture.owner,
      query: Object.fromEntries(url.searchParams), body: request.postDataJSON(), completed: false};
    calls.push(call);
    const answer = async (body, status = 200) => {
      const held = holds.find(entry => !entry.used && entry.predicate(call));
      if (held) { held.used = true; held.call = call; await held.gate; }
      try { await route.fulfill({json: body, status}); }
      catch (error) { if (!/closed|disposed|canceled|cancelled|Invalid|fulfilled|interception/i.test(String(error))) throw error; }
      finally { call.completed = true; }
    };
    if (p.endsWith("/session")) return answer({authenticated: fixture.authenticated, password_enabled: true, owner: fixture.owner});
    if (p.endsWith("/logout")) { fixture.authenticated = false; return answer({authenticated: false}); }
    if (p.endsWith("/login")) {
      fixture.owner = request.postDataJSON().username; fixture.authenticated = true;
      return answer({authenticated: true});
    }
    if (!fixture.authenticated) return answer({error: "Synthetic session expired"}, 401);
    if (p.endsWith("/sources")) return answer({
      sources: [{id: "local", label: "ll1", runner_labels: {}, can_update_tasks: fixture.canWrite}],
      preference_scope: fixture.owner
    });
    if (p.endsWith("/connections")) return answer({incidents: [], sources: [], observed_at: Date.now() / 1000});
    if (p.endsWith("/refresh")) return answer({updates: [], observed_at: Date.now() / 1000});
    const pool = copy(fixture.rows.filter(t => !t.owner || t.owner === fixture.owner));
    if (fixture.offline.has("local")) return answer({error: "合成來源離線"}, 503);
    const reply = /\/tasks\/([^/]+)\/questions\/([^/]+)\/answer$/.exec(p);
    if (reply && request.method() === "POST") {
      const item = fixture.rows.find(t => t.id === decodeURIComponent(reply[1]) && (!t.owner || t.owner === fixture.owner));
      const questionId = decodeURIComponent(reply[2]), failure = fixture.answerFailures.get(questionId);
      if (failure) return answer({error: failure.message}, failure.status);
      if (!item || !item.pending_questions.some(q => q.id === questionId)) return answer({error: "問題已收到回覆"}, 409);
      if (!fixture.canWrite || !item.can_answer_questions) return answer({error: "沒有回覆權限"}, 403);
      const text = call.body?.answer;
      if (typeof text !== "string" || !text.trim() || text.length > 16000) return answer({error: "請輸入有效回覆"}, 400);
      const question = item.pending_questions.find(q => q.id === questionId), answeredAt = Date.now() / 1000;
      item.answered_questions = [{...question, answer: text, answered_at: answeredAt}, ...item.answered_questions];
      item.pending_questions = item.pending_questions.filter(q => q.id !== questionId);
      item.unanswered_operator_questions = item.pending_questions.length;
      if (!item.pending_questions.length && item.state === "waiting_operator") item.state = "ready";
      item.liveness.observed_at = Date.now() / 1000;
      fixture.answers.push({owner: fixture.owner, task: item.id, question: questionId, answer: text});
      return answer({task_id: item.id, question_id: questionId, answered: true,
        remaining_questions: item.pending_questions.length, answered_at: answeredAt});
    }
    if (p.endsWith("/state")) {
      const q = (url.searchParams.get("q") || "").trim().toLowerCase();
      const state = url.searchParams.get("state") || "unfinished", archived = url.searchParams.get("archived") || "active";
      const ids = url.searchParams.has("ids") ? JSON.parse(url.searchParams.get("ids")) : null;
      const scoped = pool.filter(t => (!url.searchParams.get("project") || t.project === url.searchParams.get("project")) &&
        (!url.searchParams.get("runner") || t.runner === url.searchParams.get("runner")) &&
        (!url.searchParams.get("environment") || t.environment_label === url.searchParams.get("environment")));
      const rows = scoped.filter(t => (!ids || ids.includes(t.id)) &&
        (!q || q.split(/\s+/).every(term => [t.id, t.title, t.summary, t.project].join(" ").toLowerCase().includes(term))) &&
        (archived === "all" || Boolean(t.archived) === (archived === "archived")) &&
        (state === "all" || state === "unfinished" && t.status !== "completed" ||
          state === "attention" && attention(t) || state === "active" && active(t) ||
          state === "completed" && t.status === "completed")).sort((a,b) => a.title.localeCompare(b.title));
      const limit = Number(url.searchParams.get("window") || 60);
      return answer({
        tasks: rows.slice(0, limit).map(t => { const row = {...t}; delete row.outputs; delete row.errors; delete row.answered_questions; return row; }),
        total_count: rows.length, next_offset: rows.length > limit ? limit : null, observed_at: Date.now() / 1000,
        scope_counts: {unfinished: scoped.filter(unfinished).length, attention: scoped.filter(attention).length,
          active: scoped.filter(active).length, unconfirmed: 0},
        projects: [{runner: "local", project: "webcodex", environment_label: "ll1"}],
        runners: [{id: "local", online: true, last_seen: Date.now() / 1000}]
      });
    }
    const match = /\/tasks\/([^/]+)(?:\/(handoff))?$/.exec(p);
    const selected = match && pool.find(t => t.id === decodeURIComponent(match[1]));
    if (selected && match[2]) return answer({
      handoff: {summary: selected.summary, plan: [], unread_outputs: []}, continuation_prompt: "Continue " + selected.id
    });
    if (selected) return answer({...selected, observed_at: Date.now() / 1000});
    return answer({error: "Unexpected synthetic route " + p}, 404);
  });
  const idle = async () => page.waitForFunction(() =>
    !document.getElementById("dashboard")?.hidden &&
    !document.getElementById("refresh")?.disabled &&
    !/讀取中/.test(document.getElementById("results")?.textContent || ""));
  const start = async () => { await page.goto(ORIGIN + "/manage?layout=overview"); await idle(); };
  const refresh = async () => {
    const before = calls.length;
    await page.locator("#refresh").click();
    await until(() => calls.slice(before).some(c => c.path.endsWith("/state") && c.completed), "manual refresh did not complete");
    await idle();
  };
  const openAttention = async () => {
    const before = calls.length;
    await page.locator("#attention-shortcut").click();
    await until(() => calls.slice(before).some(c => c.path.endsWith("/state") && c.query.state === "attention" && c.completed),
      "attention query did not complete");
    assert.equal(await page.locator("#workspace-view").inputValue(), "attention");
    await idle();
  };
  const openTask = async id => {
    await page.locator('.task[data-task="' + id + '"]').click();
    await page.waitForFunction(id => document.getElementById("detail")?.dataset.task?.includes(id) &&
      !document.getElementById("detail-loading"), id);
  };
  const back = async () => {
    await page.locator(width < 500 ? "#task-list-back" : "#close-detail").click();
    await page.locator("#task-list").waitFor({state: "visible"});
  };
  const events = () => page.locator(".attention-event[data-event-key]").evaluateAll(rows =>
    rows.filter(row => row.getClientRects().length).map(row => ({key: row.dataset.eventKey, read: row.dataset.read, text: row.textContent})));
  const finish = async () => {
    for (const entry of holds) entry.release();
    assert.deepEqual(errors, [], "page runtime errors");
    assert.ok(network.every(url => url.startsWith(ORIGIN + "/") || url.startsWith("data:")), "all requests remain synthetic");
    assert.ok(calls.filter(c => c.method !== "GET").every(c => c.method === "POST" &&
      (c.path.endsWith("/refresh") || /\/questions\/[^/]+\/answer$/.test(c.path) || ["/api/manage/login", "/api/manage/logout"].includes(c.path))),
      "workflow tests never mutate task execution");
    await context.close(); current = null;
  };
  current = {context, page, fixture, calls, errors, network, hold, idle, start, refresh, openAttention, openTask, back, events, finish};
  return current;
}
async function check(name, run) {
  if (process.env.WEBCODEX_CASE && !process.env.WEBCODEX_CASE.split("|").some(part => name.includes(part))) return;
  caseName = name;
  try { await run(); checks.push(name); console.log("PASS " + name); }
  catch (error) {
    failures.push({name, error: String(error.stack || error)});
    if (current?.page && !current.page.isClosed()) {
      await current.page.screenshot({path: path.join(output, name + "-failure.png")}).catch(() => {});
      failures.at(-1).calls = current.calls.slice(-15);
    }
    throw error;
  }
}
(async () => {
  const browser = await chromium.launch({
    ...(process.env.WEBCODEX_CHROMIUM ? {executablePath: process.env.WEBCODEX_CHROMIUM} : {}),
    headless: true, args: ["--no-sandbox", "--disable-gpu", "--disable-background-networking", "--renderer-process-limit=2"]
  });
  try {
    for (const width of [1400, 390]) {
      await check("question-reply-submit-and-next-" + width, async () => {
        const s = await scenario(browser, {width});
        s.fixture.rows[0].can_answer_questions = true;
        await s.start(); await s.openAttention(); await s.openTask("questions-a");
        const form = id => s.page.locator('form.question-reply[data-question-id="' + id + '"]');
        const first = form("question-one"), input = first.locator("textarea");
        assert.equal(await s.page.locator(".question-reply").count(), 2);
        assert.equal(await input.getAttribute("maxlength"), "16000");
        assert.equal(await first.locator("button").isDisabled(), true);
        await input.fill("   "); assert.equal(await first.locator("button").isDisabled(), true);
        await input.fill("使用測試環境 A\n保留原始資料。");
        await input.evaluate(e => { window.__replyInput = e; e.focus(); e.setSelectionRange(2, 5); });
        const before = s.calls.length; await s.page.evaluate(() => document.getElementById("refresh").click());
        await until(() => s.calls.slice(before).some(c => c.path.endsWith("/state") && c.completed), "draft refresh incomplete");
        await s.idle();
        assert.deepEqual(await input.evaluate(e => ({same: e === window.__replyInput, focus: e === document.activeElement,
          text: e.value, start: e.selectionStart, end: e.selectionEnd})),
          {same: true, focus: true, text: "使用測試環境 A\n保留原始資料。", start: 2, end: 5});
        assert.equal(await s.page.evaluate(() => Object.values(localStorage).some(v => v.includes("保留原始資料"))), false);
        await s.page.screenshot({path: path.join(output, "question-reply-" + width + ".png")});
        const held = s.hold(c => c.path.endsWith("/questions/question-one/answer"));
        await first.locator("button").click(); await until(() => held.used, "answer request not sent");
        assert.equal(await s.page.locator(".question-reply button:disabled").count(), 2);
        await first.evaluate(form => form.requestSubmit());
        assert.equal(s.calls.filter(c => c.path.endsWith("/questions/question-one/answer")).length, 1);
        held.release();
        await until(async () => await first.count() === 0, "answered question stays visible");
        await until(async () => await form("question-two").locator("button").isDisabled(), "empty second answer remains disabled");
        assert.equal(s.fixture.answers.length, 1);
        assert.equal(await s.page.locator("#answered-questions > summary").innerText(), "已回覆 1");
        await form("question-two").locator("textarea").fill("保留 report.pdf");
        await form("question-two").locator("button").click();
        await until(async () => await s.page.locator(".question-reply").count() === 0, "all answered forms should disappear");
        await s.idle();
        assert.match(await s.page.locator("#detail h2").innerText(), /questions-a/);
        assert.match(await s.page.locator("#detail .status").innerText(), /無執行工作/);
        assert.equal(await s.page.locator('.task[data-task="questions-a"]').count(), 0);
        assert.equal(await s.page.locator('.task[data-task="approval-b"]').count(), 1);
        assert.equal(await s.page.locator("#attention-shortcut").innerText(), "待處理 1");
        assert.equal(await s.page.locator("#answered-questions > summary").innerText(), "已回覆 2");
        await s.page.locator("#answered-questions > summary").click();
        assert.match(await s.page.locator("#answered-questions").innerText(), /保留 report\.pdf/);
        assert.deepEqual(s.fixture.answers.map(x => [x.question, x.answer]),
          [["question-one", "使用測試環境 A\n保留原始資料。"], ["question-two", "保留 report.pdf"]]);
        const shape = await s.page.evaluate(() => ({overflow: document.documentElement.scrollWidth > innerWidth}));
        assert.equal(shape.overflow, false);
        await s.finish();
      });
      await check("question-reply-retry-keeps-draft-" + width, async () => {
        const s = await scenario(browser, {width}); s.fixture.rows[0].can_answer_questions = true;
        s.fixture.answerFailures.set("question-one", {status: 503, message: "來源暫時離線，請重試"});
        await s.start(); await s.openTask("questions-a");
        const first = () => s.page.locator('form[data-question-id="question-one"]');
        const draft = '  保留 <report> 與 "original" 資料。\n';
        await first().locator("textarea").fill(draft); await first().locator("button").click();
        await first().getByRole("alert").filter({hasText: "來源暫時離線"}).waitFor();
        assert.equal(await first().locator("textarea").inputValue(), draft);
        assert.equal(await first().locator("button").isEnabled(), true);
        assert.equal(s.fixture.answers.length, 0);
        await s.back(); await s.openTask("logs-c"); await s.back(); await s.openTask("questions-a");
        assert.equal(await first().locator("textarea").inputValue(), draft);
        s.fixture.answerFailures.clear(); await first().locator("button").click();
        await until(async () => await first().count() === 0, "retry did not complete");
        assert.equal(s.fixture.answers[0].answer, draft);
        const second = s.page.locator('form[data-question-id="question-two"]');
        await second.locator("textarea").fill("保留成果");
        const held = s.hold(c => c.path.endsWith("/questions/question-two/answer"));
        await second.locator("button").click(); await until(() => held.used, "held second answer not sent");
        await s.back(); await s.openTask("logs-c"); held.release();
        await until(() => held.call.completed, "held answer not released"); await s.idle();
        assert.match(await s.page.locator("#detail h2").innerText(), /logs-c/);
        assert.equal(s.fixture.answers.length, 2); await s.finish();
      });
      await check("question-reply-late-detail-and-conflict-" + width, async () => {
        const s = await scenario(browser, {width}); s.fixture.rows[0].can_answer_questions = true;
        await s.start(); await s.openTask("questions-a");
        const first = s.page.locator('form[data-question-id="question-one"]');
        await first.locator("textarea").fill("環境 A");
        const old = s.hold(c => c.path.endsWith("/tasks/questions-a"));
        await s.page.locator("#refresh").click(); await until(() => old.used, "old detail was not held");
        await first.locator("button").click();
        await until(async () => await first.count() === 0, "answer did not clear question");
        old.release(); await until(() => old.call.completed, "old detail remained held"); await s.idle();
        assert.equal(await first.count(), 0, "old detail cannot restore answered question");
        const second = s.page.locator('form[data-question-id="question-two"]');
        await second.locator("textarea").fill("這份草稿尚未送出");
        const t = s.fixture.rows[0]; t.pending_questions = []; t.unanswered_operator_questions = 0; t.state = "ready";
        t.liveness.observed_at = Date.now() / 1000;
        await second.locator("button").click();
        await until(async () => await second.count() === 0, "concurrent answer conflict did not refresh");
        assert.equal(s.fixture.answers.length, 1, "already answered question was not submitted twice");
        await s.finish();
      });
      await check("answered-decisions-readable-and-carried-into-handoff-" + width, async () => {
        const s = await scenario(browser, {width}), item = s.fixture.rows[0];
        const answer = "  使用測試環境 A\n保留原始資料 https://decisions.test/report 。<script>window.__historyInjected=true</script>";
        item.pending_questions = []; item.unanswered_operator_questions = 0; item.state = "ready";
        item.answered_questions = [
          {id: "decision-a", question: "哪個環境與檔案要保留？", answer, created: now - 30, answered_at: now - 10},
          {id: "decision-b", question: "發佈時間？", answer: "今天下午三點。", created: now - 60, answered_at: now - 20}
        ];
        s.fixture.canWrite = false;
        await s.start(); await s.openTask("questions-a");
        const history = s.page.locator("#answered-questions"), summary = history.locator(":scope > summary");
        assert.equal(await summary.innerText(), "已回覆 2");
        assert.equal(await history.evaluate(e => e.open), false, "history begins collapsed");
        assert.equal(await s.page.locator(".question-reply").count(), 0, "read-only history exposes no reply form");
        await summary.click();
        const text = history.locator('[data-question-id="decision-a"] .answer-text');
        assert.equal(await text.textContent(), answer);
        assert.equal(await history.locator("script").count(), 0);
        assert.equal(await s.page.evaluate(() => window.__historyInjected), undefined);
        assert.deepEqual(await text.locator("a").evaluateAll(xs => xs.map(a => [a.href, a.target, a.rel])),
          [["https://decisions.test/report", "_blank", "noopener"]]);
        assert.equal(await history.locator('[data-question-id="decision-a"] time').getAttribute("datetime"),
          new Date((now - 10) * 1000).toISOString());
        await text.evaluate(e => {
          window.__answerNode = e;
          const range = document.createRange(); range.selectNodeContents(e);
          const selection = getSelection(); selection.removeAllRanges(); selection.addRange(range);
        });
        const before = s.calls.length;
        await s.page.evaluate(() => document.getElementById("refresh").click());
        await until(() => s.calls.slice(before).some(c => c.path.endsWith("/tasks/questions-a") && c.completed),
          "history detail refresh did not complete");
        await s.idle();
        assert.equal(await history.evaluate(e => e.open), true, "refresh preserves expanded history");
        assert.equal(await text.evaluate(e => e === window.__answerNode), true, "refresh preserves answer DOM");
        assert.equal(await s.page.evaluate(() => getSelection().toString()), answer, "refresh preserves selected answer");
        await s.page.evaluate(() => Object.defineProperty(navigator, "clipboard", {
          configurable: true, value: {writeText: async text => { window.__copiedText = text; }}
        }));
        for (const id of ["copy-summary", "copy-prompt"]) {
          await s.page.locator("#" + id).click();
          await until(() => s.page.evaluate(() => window.__copiedText?.includes("近期已回覆")), "copy must include decisions");
          const copied = await s.page.evaluate(() => window.__copiedText);
          assert.ok(copied.includes(answer), "copied decision keeps the full answer");
          assert.ok(copied.includes("哪個環境與檔案要保留？"));
          assert.ok(copied.includes("回覆時間："));
          await s.page.evaluate(() => { window.__copiedText = ""; });
        }
        await s.page.reload(); await s.idle();
        await s.page.locator("#answered-questions > summary").waitFor({state: "visible"});
        assert.equal(await s.page.locator("#answered-questions").evaluate(e => e.open), false);
        await s.page.locator("#answered-questions > summary").click();
        assert.equal(await s.page.locator('#answered-questions [data-question-id="decision-a"] .answer-text').textContent(), answer);
        assert.equal(await s.page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
        await s.finish();
      });
      await check("summary-links-safe-navigation-" + width, async () => {
        const s = await scenario(browser, {width});
        const origin = "https://summary-links.test", plainHttp = "http://summary-links.test/plain";
        const markdown = origin + "/guide?view=compact&lang=zh#read";
        const plainHttps = origin + "/plain?view=compact&lang=zh#read";
        const balanced = origin + "/reference_(v2)";
        const long = origin + "/" + "long-segment-".repeat(40);
        const htmlLabel = '<img src=x onerror="window.__summaryInjected=true">';
        const codeBlock = "[區塊連結](" + origin + "/block)\n" + origin + "/code-block";
        const allowed = new Set([ORIGIN, origin, new URL(plainHttp).origin]), requests = [], dialogs = [], consoleErrors = [];
        s.context.on("request", request => requests.push(request.url()));
        s.page.on("dialog", dialog => { dialogs.push(dialog.type()); dialog.dismiss(); });
        s.page.on("console", message => { if (message.type() === "error") consoleErrors.push(message.text()); });
        await s.context.route("**/*", route => {
          const url = new URL(route.request().url());
          if (allowed.has(url.origin) && url.origin !== ORIGIN) return route.fulfill({
            contentType: "text/html; charset=utf-8", body: "<title>Synthetic summary target</title><p>連結已開啟</p>"
          });
          return route.abort("blockedbyclient");
        });
        s.fixture.rows.find(t => t.id === "logs-c").summary = [
          "**文件**：[操作說明](" + markdown + ")。",
          "裸網址 " + plainHttps + "。HTTP " + plainHttp + ".",
          "**[粗體連結](" + origin + "/bold)**；行內 `" + origin + "/code` 與 `[程式碼](" + origin + "/inline)`。",
          "括號 (" + balanced + ").",
          "英文句尾 " + ["period.", "comma,", "semicolon;", "question?", "exclamation!"].map(p => origin + "/" + p).join(" "),
          "中文句尾 " + origin + "/chinese，後面文字。",
          "長網址 " + long + "。",
          "[腳本](javascript:window.__summaryInjected=true) [檔案](file:///tmp/plain.txt) [資料](data:text/html,alert(1))",
          "[" + htmlLabel + "](" + origin + "/label) " + htmlLabel + " <script>window.__summaryInjected=true</script>",
          "```text\n" + codeBlock + "\n```"
        ].join("\n\n");
        await s.start(); await s.openTask("logs-c");
        assert.match(await s.page.title(), /WebCodex 任務中心$/);
        assert.ok(s.page.url().startsWith(ORIGIN + "/manage"));
        assert.match(await s.page.locator("#detail h2").innerText(), /logs-c/);
        if (await s.page.locator("#summary-more").count()) await s.page.locator("#summary-more > summary").click();
        const summary = s.page.locator("#task-summary");
        const links = await summary.locator("a").evaluateAll(nodes =>
          nodes.map(a => ({label: a.textContent, href: a.getAttribute("href"), target: a.target, rel: a.rel})));
        const expected = [
          ["操作說明", markdown], [plainHttps, plainHttps], [plainHttp, plainHttp],
          ["粗體連結", origin + "/bold"], [balanced, balanced],
          ...["period", "comma", "semicolon", "question", "exclamation", "chinese"].map(p => [origin + "/" + p, origin + "/" + p]),
          [long, long], [htmlLabel, origin + "/label"]
        ];
        assert.deepEqual(links.map(a => [a.label, a.href]), expected, "link labels, queries, fragments and sentence punctuation");
        assert.ok(links.every(a => a.target === "_blank" && a.rel.split(/\s+/).includes("noopener")));
        assert.deepEqual(await summary.locator("strong").allTextContents(), ["文件", "粗體連結"]);
        assert.equal(await summary.locator("strong a").count(), 1);
        assert.deepEqual(await summary.locator("code").allTextContents(),
          [origin + "/code", "[程式碼](" + origin + "/inline)"]);
        assert.equal(await summary.locator("pre").textContent(), codeBlock);
        assert.equal(await summary.locator("code a, pre a, img, script, iframe").count(), 0);
        assert.match(await summary.textContent(), /\[腳本\]\(javascript:window\.__summaryInjected=true\)/);
        assert.match(await summary.textContent(), /\[檔案\]\(file:\/\/\/tmp\/plain\.txt\)/);
        assert.match(await summary.textContent(), /\[資料\]\(data:text\/html,alert\(1\)\)/);
        assert.equal(await s.page.evaluate(() => window.__summaryInjected), undefined);
        const overflow = await s.page.evaluate(() => [
          document.documentElement, document.getElementById("detail"), document.getElementById("task-summary")
        ].map(el => ({id: el.id || "document", extra: el.scrollWidth - el.clientWidth})));
        assert.ok(overflow.every(el => el.extra <= 1), "long summary links must wrap: " + JSON.stringify(overflow));
        await summary.locator("p").first().scrollIntoViewIfNeeded();
        await s.page.screenshot({path: path.join(output, "summary-links-" + width + ".png")});
        for (const [label, destination] of [["操作說明", markdown], [plainHttps, plainHttps], [plainHttp, plainHttp]]) {
          const [opened] = await Promise.all([
            s.context.waitForEvent("page"),
            summary.getByRole("link", {name: label, exact: true}).click()
          ]);
          await opened.waitForLoadState("domcontentloaded");
          assert.equal(opened.url(), destination);
          assert.equal(await opened.title(), "Synthetic summary target");
          assert.equal(await opened.evaluate(() => window.opener), null);
          await opened.close();
        }
        assert.ok(requests.every(url => allowed.has(new URL(url).origin)), "summary clicks stay on synthetic domains");
        assert.deepEqual(dialogs, []);
        assert.deepEqual(consoleErrors, []);
        assert.equal(await s.page.evaluate(() => window.__summaryInjected), undefined);
        await s.finish();
      });
      await check("attention-event-identity-and-read-state-" + width, async () => {
        const s = await scenario(browser, {width}); await s.start(); await s.openAttention();
        await until(async () => (await s.events()).length === 3, "two questions and one approval should be separate events");
        const initial = await s.events();
        assert.equal(new Set(initial.map(row => row.key)).size, 3, "each pending event has a stable identity");
        assert.ok(initial.some(row => row.text.includes("請選擇這次驗收環境")));
        assert.ok(initial.some(row => row.text.includes("哪個輸出檔案要保留？")));
        await s.openTask("questions-a"); await s.back();
        assert.equal((await s.events()).length, 3, "reading a task does not resolve its pending work");
        assert.equal((await s.events()).filter(row => row.read === "true").length, 2, "reading the task marks its two event identities read");
        await s.page.locator("#attention-unread").check();
        await until(async () => (await s.events()).length === 1, "read questions should be excluded by unread filter");
        assert.ok(!(await s.events())[0].text.includes("請選擇這次驗收環境"));
        const questions = s.fixture.rows.find(t => t.id === "questions-a");
        questions.pending_questions.push({id: "question-three", question: "新的驗收時間是何時？", created: now + 1});
        questions.updated = now + 1; questions.liveness.observed_at = now + 1;
        await s.refresh();
        await until(async () => (await s.events()).filter(row => row.read === "false").length === 2, "a new event on the same task must be unread");
        assert.ok((await s.events()).some(row => row.text.includes("新的驗收時間是何時？")));
        await s.page.locator("#attention-mark-read").click();
        await until(async () => (await s.events()).length === 0, "mark all read should clear unread events");
        await s.page.locator("#attention-unread").uncheck();
        assert.equal((await s.events()).length, 4, "mark read keeps all unresolved events available");
        await s.page.screenshot({path: path.join(output, "attention-events-" + width + ".png")});
        await s.finish();
      });
      await check("attention-source-outage-retains-events-" + width, async () => {
        const s = await scenario(browser, {width}); await s.start(); await s.openAttention();
        await until(async () => (await s.events()).length === 3, "events not loaded");
        const before = (await s.events()).map(row => row.key).sort();
        s.fixture.offline.add("local"); await s.refresh();
        assert.deepEqual((await s.events()).map(row => row.key).sort(), before, "outage must retain pending event identities");
        assert.match(await s.page.locator("#sources").innerText(), /待更新|離線/);
        s.fixture.offline.clear();
        s.fixture.rows.find(t => t.id === "questions-a").pending_questions.shift();
        await s.refresh();
        await until(async () => (await s.events()).length === 2, "recovery must remove the resolved event");
        await s.finish();
      });
      await check("search-execution-logs-and-preserve-reading-" + width, async () => {
        const s = await scenario(browser, {width}); await s.start(); await s.openTask("logs-c");
        await s.page.locator("#executions > summary").click();
        await s.page.locator("#log-query").fill("needle");
        await until(async () => await s.page.locator("#executions mark").count() === 3, "case-insensitive literal search should find three matches");
        assert.equal((await s.page.locator("#log-results").innerText()).replace(/\s/g, ""), "1/3");
        await s.page.locator("#log-next").click();
        assert.equal((await s.page.locator("#log-results").innerText()).replace(/\s/g, ""), "2/3");
        await s.page.locator("#log-previous").click();
        assert.equal((await s.page.locator("#log-results").innerText()).replace(/\s/g, ""), "1/3");
        await s.page.locator("#log-previous").click();
        assert.equal((await s.page.locator("#log-results").innerText()).replace(/\s/g, ""), "3/3", "previous match wraps to the last result");
        await s.page.locator("#log-query").fill("[a+b]");
        await until(async () => await s.page.locator("#executions mark").count() === 1, "search text must not become a regular expression");
        await s.page.locator("#log-query").fill("<img");
        await until(async () => await s.page.locator("#executions mark").count() === 1, "HTML-looking output is searchable text");
        assert.equal(await s.page.locator("#executions pre img").count(), 0, "log output must remain text");
        assert.equal(await s.page.evaluate(() => window.__workflowInjected), undefined);
        await s.page.locator("#log-query").fill("not-present-anywhere");
        await until(async () => await s.page.locator("#executions mark").count() === 0, "no-match state should clear highlights");
        assert.equal(await s.page.locator("#log-next").isDisabled(), true);
        assert.equal(await s.page.locator("#log-previous").isDisabled(), true);
        await s.page.locator("#log-query").fill("needle");
        await until(async () => await s.page.locator("#executions mark").count() === 3, "matches did not recover");
        const pre = s.page.locator("#executions .process pre").filter({hasText: "Line 001"}).first();
        await pre.evaluate(el => { el.closest("details").open = true; el.scrollTop = 180; });
        const beforeScroll = await pre.evaluate(el => el.scrollTop);
        assert.ok(beforeScroll > 0, "long execution output should support independent scrolling");
        await s.page.locator("#log-query").focus();
        const beforeCalls = s.calls.length;
        await until(() => s.calls.slice(beforeCalls).some(c => c.path.endsWith("/state") && c.completed),
          "scheduled polling should complete during log reading", 14000);
        await s.idle();
        assert.equal(await s.page.locator("#log-query").inputValue(), "needle");
        assert.equal(await s.page.evaluate(() => document.activeElement?.id), "log-query", "polling should retain the search focus");
        assert.ok(Math.abs((await pre.evaluate(el => el.scrollTop)) - beforeScroll) <= 1, "polling should preserve log scroll");
        const failed = s.page.locator("#executions .process[data-failed=true]").first();
        if (await failed.evaluate(el => el.open)) await failed.locator("summary").click();
        await s.page.locator("#log-errors").click();
        assert.equal(await failed.evaluate(el => el.open), true, "jump to error opens a closed failed record");
        assert.equal(await failed.locator("summary").evaluate(el => el === document.activeElement), true,
          "jump to error moves focus to the failed record");
        await s.page.locator("#log-errors").click();
        const toolError = s.page.locator("#executions .process[data-failed=true]").nth(1);
        assert.equal(await toolError.evaluate(el => el.open), true, "repeated jump reaches the next failure");
        assert.equal(await toolError.locator("summary").evaluate(el => el === document.activeElement), true);
        await s.page.screenshot({path: path.join(output, "log-search-" + width + ".png")});
        await s.back(); await s.openTask("logs-d");
        if (!(await s.page.locator("#executions").evaluate(el => el.open))) await s.page.locator("#executions > summary").click();
        assert.equal(await s.page.locator("#log-query").inputValue(), "", "switching tasks resets the log search");
        await s.finish();
      });
    }
    await check("mobile-unread-selection-keeps-open-detail", async () => {
      const s = await scenario(browser, {width: 390}); await s.start(); await s.openAttention();
      await s.page.locator("#attention-unread").check(); await s.openTask("questions-a");
      assert.equal(await s.page.locator("#detail").isVisible(), true, "reading removes the unread row but keeps the detail open");
      assert.match(await s.page.locator("#detail h2").innerText(), /questions-a/);
      assert.equal(await s.page.locator("#task-attention p").count(), 2);
      assert.equal(await s.page.locator('.task[data-task="questions-a"]').count(), 0);
      await s.refresh();
      assert.equal(await s.page.locator("#detail").isVisible(), true, "polling preserves a selected read task");
      await s.back();
      assert.equal(await s.page.locator('.task[data-task="questions-a"]').count(), 0);
      assert.equal((await s.events()).filter(row => row.read === "false").length, 1);
      await s.page.locator("#attention-unread").uncheck();
      assert.equal(await s.page.locator('.task[data-task="questions-a"]').count(), 1);
      await s.finish();
    });
    await check("delayed-handoff-cannot-replace-newer-task-summary", async () => {
      const s = await scenario(browser); await s.start(); await s.openTask("logs-c");
      const held = s.hold(call => call.path.endsWith("/tasks/logs-c/handoff"));
      await s.page.locator("#handoff > summary").click();
      await until(() => held.used, "old handoff request was not held");
      const changed = s.fixture.rows.find(t => t.id === "logs-c");
      changed.summary = "新的交接摘要：驗證已完成，可以進入交付。";
      changed.updated = now + 10; changed.liveness.observed_at = now + 10;
      await s.refresh();
      assert.match(await s.page.locator("#task-summary").innerText(), /新的交接摘要/);
      held.release();
      await until(() => held.call.completed, "old handoff response did not finish");
      await until(() => s.page.locator("#handoff-summary").innerText().then(text => text.includes("新的交接摘要")),
        "late handoff must be replaced by the current task version", 4000);
      assert.doesNotMatch(await s.page.locator("#handoff-summary").innerText(), /檢查目前任務與處理下一步/);
      await s.finish();
    });
    for (const newQuestion of [false, true]) await check("pagination-notifications-" + (newQuestion ? "new-event-on-known-task" : "no-history-replay"), async () => {
      const s = await scenario(browser);
      s.fixture.rows = Array.from({length: 70}, (_, index) => {
        const suffix = String(index + 1).padStart(3, "0");
        return task("paged-" + suffix, {
          title: "Paging " + suffix, state: "waiting_operator", unanswered_operator_questions: true,
          pending_questions: [{id: "old-question-" + suffix, question: "歷史問題 " + suffix, created: now - 60}]
        });
      });
      await s.start();
      assert.equal(await s.page.locator("#tasks .task").count(), 60);
      await s.page.locator('[aria-controls="workspace-dialog"]').click();
      await s.page.locator("#notifications-toggle").click();
      await until(() => s.page.evaluate(() => window.__workflowNotificationRequests === 1), "notification opt-in did not complete");
      await s.page.keyboard.press("Escape");
      if (newQuestion) {
        s.fixture.rows[0].pending_questions.push({id: "new-known-question", question: "既有任務的新問題", created: now + 1});
        s.fixture.rows[0].updated = now + 1; s.fixture.rows[0].liveness.observed_at = now + 1;
      }
      await s.page.locator("#more").click();
      await until(() => s.page.locator("#tasks .task").count().then(count => count === 70), "second page did not load");
      await s.idle();
      const notifications = await s.page.evaluate(() => window.__workflowNotifications);
      assert.equal(notifications.length, newQuestion ? 1 : 0, "pagination must not notify historical unseen tasks");
      if (newQuestion) {
        assert.match(notifications[0].title, /1 個新待辦/);
        assert.match(notifications[0].options.body, /既有任務的新問題/);
      }
      await s.refresh();
      assert.equal(await s.page.evaluate(() => window.__workflowNotifications.length), newQuestion ? 1 : 0,
        "subsequent polling must not replay the newly exposed historical page");
      await s.finish();
    });
    await check("read-events-account-isolation", async () => {
      const s = await scenario(browser, {accounts: true}); await s.start(); await s.openAttention();
      await until(async () => (await s.events()).length === 3, "account A events not loaded");
      await s.page.locator("#attention-mark-read").click(); await s.page.locator("#attention-unread").check();
      await until(async () => (await s.events()).length === 0, "account A unread state not applied");
      async function signIn(owner) {
        await s.page.locator("#logout").click(); await s.page.locator("#auth").waitFor({state: "visible"});
        await s.page.locator("#username").fill(owner); await s.page.locator("#credential").fill("synthetic-test-password");
        await s.page.locator("#login").click(); await s.idle(); await s.openAttention();
        await s.page.locator("#attention-unread").check();
      }
      await signIn("account-b");
      await until(async () => (await s.events()).length === 3, "account B must not inherit account A read markers");
      await signIn("account-a");
      await until(async () => (await s.events()).length === 0, "account A read markers should survive return");
      await s.finish();
    });
    await check("question-reply-preserves-newer-pending-question", async () => {
      const s = await scenario(browser);
      const t = s.fixture.rows[0]; s.fixture.rows = [t];
      t.can_answer_questions = true; t.pending_questions = t.pending_questions.slice(0, 1); t.unanswered_operator_questions = 1;
      await s.start(); await s.openAttention(); await s.openTask("questions-a");
      const first = s.page.locator('form[data-question-id="question-one"]');
      await first.locator("textarea").fill("環境 A");
      const held = s.hold(c => c.path.endsWith("/questions/question-one/answer"));
      await first.locator("button").click(); await until(() => held.used, "answer response not held");
      t.pending_questions = [{id: "question-newer", question: "新問題：成果存在哪裡？", created: Date.now() / 1000}];
      t.unanswered_operator_questions = 1; t.state = "waiting_operator"; t.liveness.observed_at = Date.now() / 1000 + 0.01;
      await s.refresh();
      await s.page.locator('form[data-question-id="question-newer"]').waitFor();
      s.fixture.offline.add("local"); held.release();
      await until(() => held.call.completed, "answer response not released");
      await s.page.locator("#detail .offline:not([hidden])").first().waitFor();
      await s.idle();
      assert.equal(await s.page.locator('form[data-question-id="question-newer"]').count(), 1,
        "newer pending question survives an older answer response and failed refresh");
      assert.match(await s.page.locator("#attention-shortcut").innerText(), /^待處理 1/);
      assert.equal(await s.page.locator('.task[data-task="questions-a"]').count(), 1);
      assert.match(await s.page.locator("#detail .status").innerText(), /等待回覆/);
      assert.equal(s.fixture.answers.length, 1); await s.finish();
    });
    await check("question-reply-capability-fallback", async () => {
      const s = await scenario(browser); await s.start(); await s.openTask("questions-a");
      assert.equal(await s.page.locator(".question-reply").count(), 0, "older source without capability keeps fallback");
      assert.equal(await s.page.locator("#copy-prompt").innerText(), "複製回覆指令");
      s.fixture.rows[0].can_answer_questions = true; s.fixture.canWrite = false;
      await s.page.reload(); await s.idle();
      assert.equal(await s.page.locator(".question-reply").count(), 0, "read-only source has no answer form");
      assert.equal(s.fixture.answers.length, 0); await s.finish();
    });
    await check("question-reply-account-isolation", async () => {
      const s = await scenario(browser, {accounts: true});
      for (const row of s.fixture.rows) if (row.id === "questions-a") row.can_answer_questions = true;
      await s.start(); await s.openTask("questions-a");
      await s.page.locator('form[data-question-id="question-one"] textarea').fill("Account A 未送出草稿");
      const second = s.page.locator('form[data-question-id="question-two"]');
      await second.locator("textarea").fill("Account A 已送出答案");
      const held = s.hold(c => c.path.endsWith("/questions/question-two/answer"));
      await second.locator("button").click(); await until(() => held.used, "account A answer not held");
      await s.page.locator("#logout").click(); await s.page.locator("#auth").waitFor({state: "visible"});
      held.release(); await until(() => held.call.completed, "account A response not released");
      await s.page.locator("#username").fill("account-b");
      await s.page.locator("#credential").fill("synthetic-password");
      await s.page.locator("#login").click(); await s.idle(); await s.openTask("questions-a");
      assert.match(await s.page.locator("#detail h2").innerText(), /account-b/);
      assert.deepEqual(await s.page.locator(".question-reply textarea").evaluateAll(xs => xs.map(x => x.value)), ["", ""]);
      assert.equal(await s.page.locator("#answered-questions").count(), 0, "account A history must not appear in B");
      assert.equal(s.fixture.answers.length, 1); assert.equal(s.fixture.answers[0].owner, "account-a");
      assert.equal(s.fixture.rows.find(t => t.id === "questions-a" && t.owner === "account-b").pending_questions.length, 2);
      await s.finish();
    });
    await check("background-notifications-poll-only-after-opt-in", async () => {
      const s = await scenario(browser);
      await s.page.clock.install();
      await s.start();
      const hidden = async value => s.page.evaluate(value => {
        Object.defineProperty(document, "hidden", {configurable: true, get: () => value});
      }, value);
      await hidden(true);
      const initialCalls = s.calls.length;
      await s.page.clock.fastForward(10000);
      assert.equal(s.calls.slice(initialCalls).filter(call => call.path.endsWith("/state")).length, 0,
        "background polling stays off before notification opt-in");
      assert.equal(await s.page.evaluate(() => window.__workflowNotificationRequests), 0);
      assert.equal(await s.page.evaluate(() => window.__workflowNotifications.length), 0);
      await hidden(false);
      await s.page.locator('[aria-controls="workspace-dialog"]').click();
      await s.page.locator("#notifications-toggle").click();
      await until(() => s.page.evaluate(() => window.__workflowNotificationRequests === 1),
        "explicit notification opt-in did not complete");
      await s.page.keyboard.press("Escape");
      const questions = s.fixture.rows.find(t => t.id === "questions-a");
      questions.pending_questions.push({id: "background-question", question: "背景分頁的新待辦", created: now + 20});
      questions.updated = now + 20; questions.liveness.observed_at = now + 20;
      const beforeBackgroundPoll = s.calls.length;
      await hidden(true);
      await s.page.clock.fastForward(10000);
      await until(() => s.calls.slice(beforeBackgroundPoll).some(call => call.path.endsWith("/state") && call.completed),
        "notification opt-in must keep state polling active in a hidden document");
      await until(() => s.page.evaluate(() => window.__workflowNotifications.length === 1),
        "a hidden document should notify a newly observed pending event");
      const notification = await s.page.evaluate(() => window.__workflowNotifications[0]);
      assert.match(notification.title, /1 個新待辦/);
      assert.match(notification.options.body, /背景分頁的新待辦/);
      const beforeRepeat = s.calls.length;
      await s.page.clock.fastForward(10000);
      await until(() => s.calls.slice(beforeRepeat).some(call => call.path.endsWith("/state") && call.completed),
        "subsequent background polling did not complete");
      assert.equal(await s.page.evaluate(() => window.__workflowNotifications.length), 1,
        "unchanged background polling must not repeat the notification");
      await s.finish();
    });
    await check("notifications-require-opt-in-and-only-new-events", async () => {
      const s = await scenario(browser); await s.start();
      assert.equal(await s.page.evaluate(() => window.__workflowNotificationRequests), 0, "first connection must not request permission");
      assert.equal(await s.page.evaluate(() => window.__workflowNotifications.length), 0, "initial pending events should not notify");
      const settings = s.page.locator('[aria-controls="workspace-dialog"]');
      await settings.click(); await s.page.locator("#workspace-dialog").waitFor({state: "visible"});
      await s.page.locator("#notifications-toggle").click();
      await until(() => s.page.evaluate(() => window.__workflowNotificationRequests === 1), "explicit opt-in should request permission once");
      await s.page.keyboard.press("Escape");
      await s.refresh();
      assert.equal(await s.page.evaluate(() => window.__workflowNotifications.length), 0, "enabling notices should not replay existing pending events");
      const questions = s.fixture.rows.find(t => t.id === "questions-a");
      questions.pending_questions.push({id: "notify-new", question: "新增問題只通知一次", created: now + 2});
      questions.updated = now + 2; questions.liveness.observed_at = now + 2;
      await s.refresh();
      await until(() => s.page.evaluate(() => window.__workflowNotifications.length === 1), "new event should create one notification");
      await s.refresh();
      assert.equal(await s.page.evaluate(() => window.__workflowNotifications.length), 1, "unchanged polling must not duplicate notifications");
      await s.finish();
    });
  } finally {
    await browser.close();
    fs.writeFileSync(path.join(output, "workflow-results.json"), JSON.stringify({checks, failures, caseName, origin: ORIGIN}, null, 2));
  }
  console.log("WORKFLOW_DONE " + checks.length);
})().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
