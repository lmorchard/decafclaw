"""Manifest contract for the browser extension (#2782).

The extension itself runs inside Chrome/Firefox and cannot be exercised by
pytest; these tests pin the pieces that decide whether it loads unpacked and
how broadly it can reach the network: the MV3 shape, the *per-platform*
manifest pair (``manifest.chrome.json`` / ``manifest.firefox.json``), and
host permissions limited to loopback.

The pair must agree on everything except the platform keys — a key that
drifts between the two files means one browser silently loses a behavior the
other kept. This test fails against the #2724 tree at ``f9a4c121``, which
shipped a single ``manifest.json``: the platform-specific files do not exist
there, and the fixtures error out.
"""

import json
import pathlib

import pytest

EXT_DIR = pathlib.Path(__file__).resolve().parent.parent / "contrib" / "browser-extension"


def _load(name: str) -> dict:
    return json.loads((EXT_DIR / name).read_text())


@pytest.fixture(scope="module")
def chrome_manifest() -> dict:
    return _load("manifest.chrome.json")


@pytest.fixture(scope="module")
def firefox_manifest() -> dict:
    return _load("manifest.firefox.json")


def test_chrome_manifest_exists():
    assert (EXT_DIR / "manifest.chrome.json").is_file()


def test_firefox_manifest_exists():
    assert (EXT_DIR / "manifest.firefox.json").is_file()


def test_chrome_declares_side_panel(chrome_manifest):
    # Acceptance criterion 1: the Chrome manifest declares the `sidePanel`
    # permission and a `side_panel` entry; without the permission,
    # sidePanel.setPanelBehavior and the toolbar-click path are dead.
    assert "sidePanel" in chrome_manifest["permissions"]
    assert chrome_manifest["side_panel"]["default_path"] == "panel.html"
    assert chrome_manifest["background"]["service_worker"] == "background.js"
    assert (EXT_DIR / "panel.html").is_file()
    assert (EXT_DIR / "background.js").is_file()


def test_firefox_declares_sidebar_and_event_page(firefox_manifest):
    # Acceptance criterion 1: Firefox declares `sidebar_action` and
    # `background.scripts` (a non-persistent event page) and must NOT declare
    # `background.service_worker` — Firefox does not support service workers,
    # so a `service_worker` key means the background never starts.
    assert firefox_manifest["sidebar_action"]["default_panel"] == "panel.html"
    assert firefox_manifest["background"]["scripts"] == ["background.js"]
    assert "service_worker" not in firefox_manifest["background"]
    assert "side_panel" not in firefox_manifest
    assert "sidePanel" not in firefox_manifest.get("permissions", [])


# Keys whose values are allowed to differ between the two manifests: they ARE
# the platform-specific pieces the pair exists to express.
PLATFORM_KEYS = {"background", "permissions", "side_panel", "sidebar_action", "browser_specific_settings"}


def test_manifests_agree_except_platform_keys(chrome_manifest, firefox_manifest):
    chrome_keys = set(chrome_manifest)
    firefox_keys = set(firefox_manifest)
    # Every Chrome-only key must be a platform key (side_panel); every
    # Firefox-only key likewise (sidebar_action, browser_specific_settings).
    assert chrome_keys - firefox_keys <= PLATFORM_KEYS
    assert firefox_keys - chrome_keys <= PLATFORM_KEYS
    for key in (chrome_keys & firefox_keys) - PLATFORM_KEYS:
        assert chrome_manifest[key] == firefox_manifest[key], f"manifest key {key!r} drifted between platforms"
    # The only permission Chrome adds over Firefox is sidePanel.
    assert sorted(chrome_manifest["permissions"]) == sorted([*firefox_manifest["permissions"], "sidePanel"])


def test_host_permissions_are_loopback_only(chrome_manifest, firefox_manifest):
    # The extension may only reach loopback servers, so a misconfigured
    # options value cannot point the stored token at a remote host.
    allowed = {"http://127.0.0.1/*", "http://localhost/*"}
    for manifest in (chrome_manifest, firefox_manifest):
        host_permissions = manifest.get("host_permissions") or []
        assert host_permissions, "extension must declare host_permissions"
        assert set(host_permissions) <= allowed


def test_both_manifests_are_mv3(chrome_manifest, firefox_manifest):
    assert chrome_manifest["manifest_version"] == 3
    assert firefox_manifest["manifest_version"] == 3


def test_referenced_page_files_exist(chrome_manifest, firefox_manifest):
    for manifest in (chrome_manifest, firefox_manifest):
        background = manifest["background"]
        entry = background.get("service_worker") or (background.get("scripts") or [None])[0]
        assert entry and (EXT_DIR / entry).is_file()
        options_page = manifest.get("options_page")
        if options_page:
            assert (EXT_DIR / options_page).is_file()


def test_panel_and_options_pages_load_their_scripts():
    panel_html = (EXT_DIR / "panel.html").read_text()
    assert "panel.js" in panel_html
    options_html = (EXT_DIR / "options.html").read_text()
    assert "options.js" in options_html
