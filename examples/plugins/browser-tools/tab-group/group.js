// This extension is loaded only in a fresh WebCodex profile.
const groups = new Map();
let pending = Promise.resolve();

async function groupTabs(startup) {
  const windows = await chrome.windows.getAll({windowTypes:['normal']});
  if (startup && !windows.length)
    windows.push(await chrome.windows.create({url:'about:blank', focused:false}));
  for (const win of windows) {
    const tabs = await chrome.tabs.query({windowId:win.id, pinned:false});
    const ids = tabs.filter(t => t.groupId === chrome.tabGroups.TAB_GROUP_ID_NONE).map(t => t.id);
    const existing = await chrome.tabGroups.query({windowId:win.id});
    const group = existing.find(g => g.id === groups.get(win.id)) || existing[0];
    if (group) groups.set(win.id, group.id);
    if (!ids.length) continue;
    const id = await chrome.tabs.group(group
      ? {tabIds:ids, groupId:group.id}
      : {tabIds:ids, createProperties:{windowId:win.id}});
    groups.set(win.id, id);
    if (!group) await chrome.tabGroups.update(id, {title:'WebCodex', color:'yellow'});
  }
}

function refresh(startup = false) {
  pending = pending.then(() => groupTabs(startup)).catch(error => console.error(error.message));
  return pending;
}
chrome.runtime.onInstalled.addListener(() => refresh(true));
chrome.runtime.onStartup.addListener(() => refresh(true));
chrome.tabs.onCreated.addListener(() => refresh());
chrome.tabs.onAttached.addListener(() => refresh());
chrome.tabs.onActivated.addListener(() => refresh());
chrome.windows.onRemoved.addListener(id => groups.delete(id));
