/* Run with node tests/browser_groups.cjs <path-to-playwright-mcp-cli>. */
const assert = require('node:assert/strict');
const path = require('node:path');
const {createRequire} = require('node:module');
const {chromium} = createRequire(path.resolve(process.argv[2]))('playwright');
const groups = require('../examples/plugins/browser-tools/groups.cjs');

async function check() {
  const config = {browser:{launchOptions:{headless:false, args:['--no-startup-window']}}};
  groups.configure(config);
  const {userDataDir, launchOptions} = config.browser;
  for (let attempt = 0; attempt < 2; attempt++) {
    const context = await chromium.launchPersistentContext(userDataDir, {
      ...launchOptions, serviceWorkers:'block', timeout:8000
    });
    try {
      const worker = context.serviceWorkers()[0] || await context.waitForEvent('serviceworker');
      const first = context.pages()[0] || await context.waitForEvent('page',{timeout:5000});
      await first.goto('data:text/html,<title>Powerlifting</title>');
      await groups.label(first);
      async function readGroup(count, title) {
        return worker.evaluate(async ({count,title}) => {
          for (let n = 0; n < 50; n++) {
            const groups = await chrome.tabGroups.query({title, color:'yellow'});
            const tabs = await chrome.tabs.query({});
            if (groups.length === 1 && tabs.length === count &&
                tabs.every(t => t.groupId === groups[0].id)) return groups[0].id;
            await new Promise(resolve => setTimeout(resolve,100));
          }
          throw Error('Unexpected Chrome group: ' + JSON.stringify(await chrome.tabGroups.query({})));
        }, {count,title});
      }
      const groupId = await readGroup(1, attempt ? '🏋️ 動作分析' : '🔎 Powerlifting');
      groups.setSessionName('🏋️ 動作分析');
      await groups.label(first);
      assert.equal(await readGroup(1, '🏋️ 動作分析'),groupId);
      await worker.evaluate(id => chrome.tabGroups.update(id, {title:'我的筆記'}), groupId);
      const second = await context.newPage();
      await groups.label(second);
      assert.equal(await readGroup(2,'我的筆記'),groupId);
      await second.close();
      assert.equal(await readGroup(1,'我的筆記'), groupId);
    } finally {
      await context.close();
    }
  }
}
check().finally(groups.cleanup);
