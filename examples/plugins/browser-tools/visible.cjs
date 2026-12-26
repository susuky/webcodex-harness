const { createConnection } = require(require('node:path').dirname(process.argv[2]));
const { createInterface } = require('node:readline');
const config = require('./browser.config.json');
const pages = new Set();
const sessions = new WeakMap();
const worldName = 'WebCodex controls';
const groups = process.platform === 'win32' ? require('./groups.cjs') : null;
let tracking = false, stopped = false;
let current, paused = false, marking = false, idle;
const controls = [
  ['browser_show', 'Show the isolated Chrome window when the user wants to watch.'],
  ['browser_handoff', 'Show Chrome and suspend automation for manual input. Wait for the user.'],
  ['browser_resume', 'Resume only after the user explicitly returns control.'],
].map(([name, description]) => ({name, description, inputSchema: {type:'object', properties:{}, additionalProperties:false}}));

function draw({on, action, locked}) {
  const key = Symbol.for('webcodex.activity');
  const state = window[key] ??= {};
  state.action = action;
  if (!on || state.locked !== locked) {
    state.events?.abort();
    state.edge?.remove();
    state.locked = locked;
    if (!on) return;
  }
  if (state.edge?.isConnected || !document.documentElement) return;
  const edge = state.edge = document.createElement('div');
  edge.popover = 'manual';
  edge.style.cssText = 'all:initial;position:fixed;inset:0;width:100vw;height:100vh;pointer-events:none;background:transparent';
  // Keep the border inside classic scrollbars while the overlay spans the viewport.
  edge.setAttribute('aria-hidden', 'true');
  const root = edge.attachShadow({mode:'closed'});
  if (!locked) {
    const frame = document.createElement('div');
    frame.style.cssText = 'position:fixed;inset:0;pointer-events:none;box-shadow:inset 0 0 0 5px rgb(255 209 0 / 68%)';
    root.append(frame);
  }
  const stop = document.createElement('button');
  stop.type = 'button';
  stop.tabIndex = -1;
  stop.textContent = locked ? '允許 WebCodex 繼續' : '停止 WebCodex';
  stop.style.cssText = 'position:fixed;bottom:18px;left:50%;transform:translateX(-50%);display:flex;align-items:center;gap:9px;padding:0 18px;height:44px;border-radius:24px;background:rgb(23 25 29 / 84%);backdrop-filter:blur(12px);color:white;font:600 14px system-ui,sans-serif;white-space:nowrap;border:1px solid #ffffff52;box-shadow:0 3px 14px #0003;cursor:pointer;pointer-events:auto';
  const square = document.createElement('span');
  square.style.cssText = 'width:11px;height:11px;background:#ffda35;border-radius:2px';
  if (locked) square.style.clipPath = 'polygon(0 0,100% 50%,0 100%)';
  stop.prepend(square);
  stop.addEventListener('click', event => {
    if (event.isTrusted) void window.__webcodexControl(locked ? 'allow' : 'stop');
  });
  const pointer = document.createElement('div');
  pointer.setAttribute('aria-hidden', 'true');
  pointer.style.cssText = 'position:fixed;top:0;left:0;pointer-events:none;filter:drop-shadow(0 1px 2px #0008)';
  const arrow = document.createElement('div');
  arrow.style.cssText = 'width:24px;height:28px;background:#202124;clip-path:polygon(0 0,100% 59%,59% 67%,35% 100%)';
  const fill = document.createElement('div');
  fill.style.cssText = 'width:100%;height:100%;background:#ffda35;clip-path:polygon(10% 13%,82% 56%,54% 61%,38% 85%)';
  arrow.append(fill);
  const label = document.createElement('div');
  label.textContent = 'WebCodex';
  label.style.cssText = 'position:absolute;top:20px;left:18px;background:#ffda35;color:#17191d;font:650 12px/22px system-ui,sans-serif;padding:0 8px;border-radius:10px';
  pointer.append(arrow, label);
  pointer.hidden = true;
  root.append(pointer, stop);
  document.documentElement.append(edge);
  edge.showPopover();

  function move(x, y) {
    state.point = {x, y};
    pointer.hidden = false;
    edge.style.setProperty('--webcodex-point', 'translate(' + x + 'px, ' + y + 'px)');
    pointer.style.transform = 'var(--webcodex-point)';
    label.style.left = x > innerWidth - 106 ? '-85px' : '18px';
    label.style.top = y > innerHeight - 48 ? '-25px' : '20px';
    stop.style.bottom = y > innerHeight - 70 && Math.abs(x - innerWidth / 2) < 95 ? '78px' : '18px';
  }
  if (locked) return;
  if (state.point) move(state.point.x, state.point.y);
  state.events = new AbortController();
  const options = {capture:true, signal:state.events.signal};
  function follow(event) {
    if (!state.action || !event.isTrusted || event.composedPath().includes(edge)) return;
    if (event.type === 'pointermove' || event.type === 'pointerdown') {
      move(event.clientX, event.clientY);
    } else {
      const rect = event.target.getBoundingClientRect();
      move(rect.left + rect.width / 2, rect.top + rect.height / 2);
    }
  }
  for (const type of ['pointermove', 'pointerdown', 'input', 'change', 'focusin'])
    window.addEventListener(type, follow, options);
}

async function mark(page, active) {
  if (!page || page.isClosed() || !sessions.has(page)) return;
  try {
    const session = sessions.get(page);
    const {frameTree} = await session.send('Page.getFrameTree');
    const {executionContextId} = await session.send('Page.createIsolatedWorld', {
      frameId:frameTree.frame.id, worldName,
    });
    const state = JSON.stringify({on:active, action:tracking, locked:stopped});
    const {exceptionDetails} = await session.send('Runtime.evaluate', {
      contextId:executionContextId, expression:'(' + draw.toString() + ')(' + state + ')',
    });
    if (exceptionDetails) console.error(exceptionDetails.exception?.description);
  } catch (error) {
    if (!page.isClosed() && !/navigation|context was destroyed|Target closed/.test(error.message))
      console.error(error.message);
  }
}

async function select(page) {
  const last = current;
  current = page;
  if (last !== page) await mark(last, false);
  if (marking || stopped) await mark(page, true);
}

async function keepInBackground(page) {
  const context = page.context();
  const worker = context.serviceWorkers().find(w => w.url().endsWith('/group.js'));
  if (!worker) throw Error('WebCodex tab group is not available.');
  // The Playwright defaults activate Chrome on Windows. Use tab activation
  // within our isolated window, leaving the foreground application untouched.
  if (!pages.size) {
    context.newPage = async () => {
      const created = context.waitForEvent('page');
      await worker.evaluate(() => chrome.tabs.create({url:'about:blank',active:true}));
      return created;
    };
  }
  const id = await worker.evaluate(async used => {
    const tabs = await chrome.tabs.query({});
    return tabs.find(tab => !used.includes(tab.id))?.id;
  }, [...pages].map(p => p.webcodexTabId));
  page.webcodexTabId = id;
  page.bringToFront = () => worker.evaluate(tabId => chrome.tabs.update(tabId, {active:true}), id);
}

exports.default = async ({page}) => {
  if (groups) await keepInBackground(page);
  // Page scripts cannot call the isolated control binding to grant permission.
  const session = await page.context().newCDPSession(page);
  sessions.set(page, session);
  await session.send('Runtime.enable');
  await session.send('Runtime.addBinding', {
    name:'__webcodexControl', executionContextName:worldName,
  });
  session.on('Runtime.bindingCalled', async ({name, payload}) => {
    if (page !== current || name !== '__webcodexControl') return;
    clearTimeout(idle);
    marking = tracking = false;
    paused = true;
    stopped = payload !== 'allow';
    await mark(page, stopped);
  });

  pages.add(page);
  page.on('close', () => {
    pages.delete(page);
    if (current === page) void select([...pages].at(-1));
  });
  page.on('domcontentloaded', () => {
    if ((marking || stopped) && current === page) void mark(page, true);
  });
  await select(page);
};

async function show() {
  if (!current) throw Error('Navigate to a page first.');
  const session = await current.context().newCDPSession(current);
  try {
    const {windowId, bounds} = await session.send('Browser.getWindowForTarget');
    if (bounds.windowState === 'minimized')
      await session.send('Browser.setWindowBounds', {windowId, bounds:{windowState:'normal'}});
    await session.send('Page.bringToFront');
  } finally {
    await session.detach();
  }
}

async function activity(on) {
  clearTimeout(idle);
  marking = on;
  await mark(current, on);
}

function write(message) {
  process.stdout.write(JSON.stringify(message) + '\n');
}

async function start() {
  config.browser.launchOptions.headless = false;
  config.browser.launchOptions.args = process.platform === 'win32' ? ['--no-startup-window'] : [];
  config.browser.contextOptions.viewport = null;
  config.browser.initPage = [__filename];
  config.capabilities = ['vision'];
  groups?.configure(config);
  config.outputDir = process.argv[3];
  config.network = {allowedOrigins: process.argv[4].split(';')};
  const server = await createConnection(config);
  const pending = new Map();
  const transport = {
    async start() {},
    async close() {},
    async send(message) {
      const call = pending.get(message.id);
      pending.delete(message.id);
      if (call?.method === 'tools/list' && message.result) {
        message.result.tools.push(...controls);
        const navigate = message.result.tools.find(tool => tool.name === 'browser_navigate');
        if (groups && navigate) navigate.inputSchema.properties.sessionName = {
          type:'string', description:'On first navigation, give the tab group a short emoji-prefixed task name, e.g. 🔎 比較機票.',
        };
      }
      if (call?.method === 'tools/call' && groups && !stopped)
        await groups.label(current).catch(error => console.error(error.message));
      if (call?.method === 'tools/call' && marking) {
        if (tracking) {
          tracking = false;
          await mark(current, true);
        }
        idle = setTimeout(() => void activity(false), 3000);
      }
      write(message);
    },
  };
  await server.connect(transport);
  for await (const line of createInterface({input:process.stdin})) {
    const call = JSON.parse(line);
    if (call.method === 'tools/call') {
      const {name, arguments: args} = call.params;
      const reply = (text, isError=false) => write({jsonrpc:'2.0', id:call.id, result:{isError, content:[{type:'text',text}]}});
      if (stopped) {
        reply('Stopped by the user. Wait until they click Allow in Chrome.', true);
        continue;
      }
      if (paused && name !== 'browser_resume') {
        reply('Manual control active. Wait for the user to return control.', true);
        continue;
      }
      if (controls.some(tool => tool.name === name)) {
        try {
          if (name !== 'browser_resume') await show();
          paused = name === 'browser_handoff';
          await activity(name === 'browser_show');
          if (marking) idle = setTimeout(() => void activity(false), 3000);
          reply(paused ? 'Manual control active.' : 'Automation enabled.');
        } catch (error) { reply(error.message, true); }
        continue;
      }
      if (name === 'browser_navigate' && groups && args?.sessionName !== undefined) {
        groups.setSessionName(args.sessionName);
        delete args.sessionName;
      }
      if (name === 'browser_tabs' && args.action === 'select' && [...pages][args.index])
        await select([...pages][args.index]);
      tracking = /^(browser_(mouse_.*|click|hover|type|fill_form|select_option|press_key))$/.test(name);
      await activity(!['browser_close','browser_take_screenshot'].includes(name));
    }
    if (call.id !== undefined) pending.set(call.id, call);
    transport.onmessage(call);
  }
  if (current && !current.isClosed()) await current.context().close();
  await server.close();
  groups?.cleanup();
}
if (require.main === module) start().catch(error => { console.error(error); process.exitCode = 1; });
