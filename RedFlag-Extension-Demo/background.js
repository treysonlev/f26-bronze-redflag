const DEFAULTS = { enabled: true, autoScan: true, selectionAnalysis: true };
const MENU_ID = "redflag-analyze-selection";

// Rebuild the right-click menu to match the selection-analysis toggle.
// removeAll+create is idempotent, so it is safe to call on every service
// worker wake (the worker can be recycled while the browser stays open).
function ensureMenu(enabled) {
  chrome.contextMenus.removeAll(() => {
    if (!enabled) return;
    chrome.contextMenus.create({
      id: MENU_ID,
      title: "Analyze with RedFlag",
      contexts: ["selection"]
    });
  });
}

async function syncMenu() {
  const settings = await chrome.storage.local.get({ selectionAnalysis: DEFAULTS.selectionAnalysis });
  ensureMenu(settings.selectionAnalysis);
}

chrome.runtime.onInstalled.addListener(async () => {
  const stored = await chrome.storage.local.get(Object.keys(DEFAULTS));
  await chrome.storage.local.set({ ...DEFAULTS, ...stored });
  ensureMenu(stored.selectionAnalysis ?? DEFAULTS.selectionAnalysis);
});

// The service worker restarts after being idle; make sure the menu survives.
syncMenu();

chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && changes.selectionAnalysis) {
    ensureMenu(changes.selectionAnalysis.newValue);
  }
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  if (info.menuItemId !== MENU_ID || !tab?.id) return;
  // The content script reads window.getSelection() itself: service workers
  // cannot touch page DOM. The selection is still active at click time.
  chrome.tabs.sendMessage(tab.id, { type: "REDFLAG_ANALYZE_SELECTION" })
    .catch(() => { /* Page not supported (e.g. chrome:// pages). */ });
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message.type !== "REDFLAG_BADGE") return;
  const tabId = sender.tab?.id;
  if (tabId == null) return;

  const count = Number(message.count) || 0;
  chrome.action.setBadgeBackgroundColor({ tabId, color: "#dc2626" });
  chrome.action.setBadgeText({ tabId, text: count ? String(Math.min(count, 99)) : "" });
  sendResponse({ ok: true });
});
