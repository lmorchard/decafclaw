// DecafClaw Side Panel — background service worker (#2151).
//
// Cross-browser entry point: Chrome (and Firefox 128+) expose the
// `sidePanel` API; older Firefox exposes `sidebarAction` instead. Firefox
// defines `browser` (promise-based); Chrome defines `chrome`. Preferring
// `browser` keeps Firefox on its native API and falls through to `chrome`
// everywhere else.
const api = globalThis.browser ?? globalThis.chrome;

api.runtime.onInstalled.addListener((details) => {
  if (details.reason === 'install') {
    // First run: ask for the server URL and token before the panel opens.
    api.runtime.openOptionsPage();
  }
  if (api.sidePanel && typeof api.sidePanel.setPanelBehavior === 'function') {
    // Chrome, and Firefox 128+: the toolbar button opens the panel.
    api.sidePanel.setPanelBehavior({ openPanelOnActionClick: true });
  } else if (api.action && api.sidebarAction && typeof api.sidebarAction.open === 'function') {
    // Firefox without the sidePanel API: a toolbar click must open the
    // sidebar programmatically.
    api.action.onClicked.addListener(() => {
      api.sidebarAction.open();
    });
  }
});