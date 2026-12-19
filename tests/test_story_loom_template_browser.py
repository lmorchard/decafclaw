"""Browser checks for the story-loom starter artifact (#1593, review of PR #2721).

The template has no server of its own: it talks to Television through
``/sdk/v1/resources.js``. These tests serve the real ``index.html``,
``loom.css``, and ``loom.js`` from a throwaway directory and stand in for
that SDK module, so the page exercises its own rendering and state logic
without a Television install.
"""

import contextlib
import functools
import http.server
import pathlib
import shutil
import threading

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATE_DIR = REPO_ROOT / "templates" / "artifacts" / "story-loom"

pytestmark = pytest.mark.browser

# Minimal in-memory stand-in for /sdk/v1/resources.js. It keeps the nested
# store under `state.data`, emits snapshots on subscribe, and republishes all
# subscribers after a write. `window.__loomTest` lets a test seed data, change
# access, and revoke the share the way the server would.
SDK_STUB = """
const state = { access: "read-write", missingStore: false, data: {} };
const accessListeners = [];
const valueListeners = new Map();

function clone(value) {
  return value === undefined ? undefined : structuredClone(value);
}

function lookup(path) {
  let node = state.data;
  for (const part of path.split("/")) {
    if (node === null || typeof node !== "object" || !(part in node)) return undefined;
    node = node[part];
  }
  return node;
}

function setValue(path, value) {
  const parts = path.split("/");
  let node = state.data;
  for (const part of parts.slice(0, -1)) {
    if (node[part] === null || typeof node[part] !== "object") node[part] = {};
    node = node[part];
  }
  if (value === undefined) delete node[parts[parts.length - 1]];
  else node[parts[parts.length - 1]] = clone(value);
}

function emit(path) {
  const entry = valueListeners.get(path);
  if (!entry) return;
  if (state.missingStore) {
    entry.error?.({ code: "no-store", message: "This page has no JSON store." });
    return;
  }
  const value = lookup(path);
  entry.callback({
    exists: () => value !== undefined,
    val: () => clone(value),
    metadata: { hasPendingWrites: false },
  });
}

function emitAll() {
  for (const path of valueListeners.keys()) emit(path);
}

export function getStore() {
  return "stub-db";
}

export function ref(_db, path) {
  return { path };
}

export function onValue(reference, callback, error) {
  valueListeners.set(reference.path, { callback, error });
  queueMicrotask(() => emit(reference.path));
  return () => valueListeners.delete(reference.path);
}

export function onAccessChanged(callback) {
  accessListeners.push(callback);
  queueMicrotask(() => callback(state.access));
}

export function onConnectionStatusChanged(callback) {
  queueMicrotask(() => callback("connected"));
}

export function push(reference, value) {
  const key = `key-${valueListeners.size}-${Object.keys(lookup(reference.path) ?? {}).length}`;
  setValue(`${reference.path}/${key}`, value);
  emitAll();
  return Promise.resolve({ key });
}

export function set(reference, value) {
  setValue(reference.path, value);
  emitAll();
  return Promise.resolve();
}

export function update(reference, values) {
  for (const [key, value] of Object.entries(values)) setValue(`${reference.path}/${key}`, value);
  emitAll();
  return Promise.resolve();
}

export function remove(reference) {
  setValue(reference.path, undefined);
  emitAll();
  return Promise.resolve();
}

export function runTransaction(reference, mutate) {
  const next = mutate(clone(lookup(reference.path)));
  if (next !== undefined) setValue(reference.path, next);
  emitAll();
  return Promise.resolve();
}

window.__loomTest = {
  seed(data) {
    state.data = data;
    emitAll();
  },
  grant(access) {
    state.access = access;
    for (const callback of accessListeners) callback(access);
  },
  revoke() {
    // What a revoked share looks like: access goes away, and the next store
    // read fails with no-store rather than returning empty data.
    state.access = null;
    state.missingStore = true;
    for (const callback of accessListeners) callback(null);
    emitAll();
  },
};
"""

SEEDED_STORE = {
    "config": {"lanes": {"draft": {"name": "Drafts", "color": "blue", "order": 1}}},
    "cards": {"c1": {"lane": "draft", "title": "Cold open", "body": "Two words", "tags": ["act-one"], "order": 1}},
}


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".html": "text/html",
        ".css": "text/css",
        ".js": "text/javascript",
    }

    def __init__(self, *args, directory=None, **kwargs):
        super().__init__(*args, directory=directory, **kwargs)

    def log_message(self, format, *args):
        pass


@pytest.fixture
def loom_site(tmp_path):
    """Copy the real template into a temp dir and add the SDK stand-in."""
    site = tmp_path / "site"
    site.mkdir()
    for name in ("index.html", "loom.css", "loom.js"):
        shutil.copy(TEMPLATE_DIR / name, site / name)
    sdk = site / "sdk" / "v1" / "resources.js"
    sdk.parent.mkdir(parents=True)
    sdk.write_text(SDK_STUB)
    return site


@contextlib.contextmanager
def serve(site):
    handler = functools.partial(_QuietHandler, directory=str(site))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        thread.join(timeout=10)
        server.server_close()


@pytest.fixture
def loom_page(loom_site, chromium):
    with serve(loom_site) as base:
        context = chromium.new_context(viewport={"width": 1280, "height": 900})
        try:
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base + "/")
            page.wait_for_function("window.__loomTest !== undefined")
            page.wait_for_function("document.querySelector('#loom-status').textContent !== 'Loading…'")
            yield page
            assert not errors, errors
        finally:
            context.close()


def test_read_only_share_renders_a_view_only_drawer(loom_page):
    page = loom_page
    page.evaluate("(data) => window.__loomTest.seed(data)", SEEDED_STORE)
    page.evaluate("() => window.__loomTest.grant('read')")

    page.wait_for_selector(".loom-card")
    page.click(".loom-card")
    page.wait_for_selector("#loom-drawer.open")
    assert page.locator("#loom-card-title").input_value() == "Cold open"

    # No editing affordance may remain: every drawer control is disabled and
    # Delete is hidden, matching the board's own read-only state.
    for selector in ("#loom-card-title", "#loom-card-body", "#loom-card-tags", "#loom-card-lane"):
        assert page.locator(selector).is_disabled(), f"{selector} should be disabled on a read-only share"
    assert page.locator("#loom-card-delete").is_hidden()
    assert page.locator("#loom-status").text_content() == "Read-only"
    assert page.locator("#loom-add-lane").is_hidden()


def test_revoked_share_keeps_the_no_access_welcome(loom_page):
    page = loom_page
    page.wait_for_selector("#loom-welcome", state="visible")
    assert page.locator("#loom-welcome-title").text_content() == "Your loom is empty"

    page.evaluate("() => window.__loomTest.revoke()")

    assert page.locator("#loom-welcome").is_visible()
    assert page.locator("#loom-welcome-title").text_content() == "No access"
    body = page.locator("#loom-welcome-body").text_content()
    assert "share link" in body
    assert "Register the folder as a path artifact" not in body
    assert page.locator("#loom-welcome-recipe").is_hidden()
    assert page.locator("#loom-status").text_content() == "This page no longer has access to the board."
    assert page.locator("#loom-board").is_hidden()
