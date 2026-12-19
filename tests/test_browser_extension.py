"""Manifest contract for the browser side-panel extension (#2151).

The extension itself runs inside Chrome/Firefox and cannot be exercised by
pytest; these tests pin the pieces that decide whether it loads unpacked
and how broadly it can reach the network: the MV3 shape, the dual
side-panel/sidebar manifests for both browsers, and host permissions
limited to loopback (no open host access / CORS surface).
"""

import json
import pathlib

import pytest

EXT_DIR = pathlib.Path(__file__).resolve().parent.parent / "contrib" / "browser-extension"


@pytest.fixture(scope="module")
def manifest() -> dict:
    return json.loads((EXT_DIR / "manifest.json").read_text())


def test_extension_directory_exists():
    assert (EXT_DIR / "manifest.json").is_file()


def test_manifest_is_mv3(manifest):
    assert manifest["manifest_version"] == 3


def test_chrome_side_panel(manifest):
    panel = manifest["side_panel"]["default_path"]
    assert panel == "panel.html"
    assert (EXT_DIR / panel).is_file()


def test_firefox_sidebar(manifest):
    # Firefox reads `sidebar_action`; Chrome ignores the unknown key. Both
    # browsers must find the same panel page.
    assert manifest["sidebar_action"]["default_panel"] == "panel.html"
    assert (EXT_DIR / "panel.html").is_file()


def test_background_service_worker_exists(manifest):
    assert (EXT_DIR / manifest["background"]["service_worker"]).is_file()


def test_options_page_exists(manifest):
    assert (EXT_DIR / manifest["options_page"]).is_file()


def test_host_permissions_are_loopback_only(manifest):
    # The acceptance criterion "no open CORS to external web origins": the
    # extension may only reach loopback servers, so a misconfigured options
    # value cannot point the stored token at a remote host.
    allowed = {"http://127.0.0.1/*", "http://localhost/*"}
    host_permissions = manifest["host_permissions"]
    assert host_permissions, "extension must declare host_permissions"
    assert set(host_permissions) <= allowed


def test_storage_permission_present(manifest):
    # The panel persists the server URL, token, and last conversation id.
    assert "storage" in manifest["permissions"]


def test_panel_page_loads_the_panel_scripts():
    panel_html = (EXT_DIR / "panel.html").read_text()
    assert "panel.js" in panel_html
    options_html = (EXT_DIR / "options.html").read_text()
    assert "options.js" in options_html
