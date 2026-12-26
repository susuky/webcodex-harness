const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
let profile;

exports.configure = ({browser}) => {
  // Branded Chrome no longer accepts unpacked extensions. Use the Chrome for
  // Testing binary installed by Playwright, never an existing user profile.
  const launch = browser.launchOptions;
  const cache = process.env.PLAYWRIGHT_BROWSERS_PATH || path.join(process.env.LOCALAPPDATA, 'ms-playwright');
  const binary = fs.readdirSync(cache).filter(d => /^chromium-\d+$/.test(d))
    .sort((a,b) => Number(b.slice(9)) - Number(a.slice(9)))
    .map(d => path.join(cache, d, 'chrome-win64', 'chrome.exe')).find(p => fs.existsSync(p));
  if (!binary) throw Error('Install Chrome for Testing with playwright install chromium.');
  const extension = path.join(__dirname, 'tab-group');
  launch.executablePath = binary;
  delete launch.channel;
  launch.args.push('--disable-extensions-except=' + extension, '--load-extension=' + extension);
  browser.isolated = false;
  profile = fs.mkdtempSync(path.join(os.tmpdir(), 'webcodex-chrome-'));
  browser.userDataDir = profile;
};

exports.cleanup = () => {
  if (profile) fs.rmSync(profile, {recursive:true, force:true, maxRetries:5});
};

let taskName, topic;
const assigned = new Map();
function shortName(value) {
  return [...value.replace(/\s+/g,' ').trim()].slice(0,32).join('');
}
exports.setSessionName = name => {
  if (typeof name === 'string' && name.trim()) taskName = shortName(name);
};
exports.label = async page => {
  if (!page || page.isClosed()) return;
  if (!taskName && !topic && !page.url().startsWith('about:')) {
    const title = await page.title();
    if (title && !/^https?:\/\//i.test(title)) topic = shortName('🔎 ' + title);
  }
  const title = taskName || topic;
  if (!title) return;
  const worker = page.context().serviceWorkers().find(w => w.url().endsWith('/group.js'));
  if (!worker) return;
  const updated = await worker.evaluate(async ({title, prior}) => {
    await refresh();
    const result = [];
    for (const id of groups.values()) {
      const group = await chrome.tabGroups.get(id);
      // If the user changed the label, leave it alone.
      if (group.title !== (prior[id] ?? 'WebCodex')) continue;
      if (group.title !== title) await chrome.tabGroups.update(id, {title});
      result.push(id);
    }
    return result;
  }, {title, prior:Object.fromEntries(assigned)});
  for (const id of updated) assigned.set(id, title);
};
