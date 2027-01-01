"""
UI / end-to-end tests for MeshCore firmware builder.

Uses Playwright (via pytest-playwright) to drive a real browser against the
Flask development server started by the ``live_server`` fixture.  All external
network calls (git, PlatformIO) are never triggered because we never actually
submit a build — we only verify UI state and interactivity.
"""

import io
import queue
import threading
import time
import zipfile
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from playwright.sync_api import Page, expect

import app as app_module
from app import app as flask_app, ARCH_ESP32, ARCH_NRF52
from tests.conftest import FAKE_VARIANTS, make_done_job


# ── Live server fixture ───────────────────────────────────────────────────────

@pytest.fixture(scope="session")
def patch_app_for_ui_tests(tmp_path_factory):
    """
    Patch the Flask app once for the entire UI test session:
      - Disable SSL (tests use plain HTTP)
      - Pre-load variant cache so the UI doesn't attempt git calls
    """
    tmp = tmp_path_factory.mktemp("ui_builds")
    app_module.BUILDS_DIR = tmp
    app_module.VARIANT_CACHE = FAKE_VARIANTS
    app_module.ENV_TO_VARIANT = {
        "heltec_v3_repeater": "heltec_v3",
        "rak4631_repeater": "rak4631",
    }
    app_module.ENV_TYPE_MAP = {
        "heltec_v3_repeater": "repeater",
        "rak4631_repeater": "repeater",
    }
    app_module.ENV_ARCH_MAP = {
        "heltec_v3_repeater": ARCH_ESP32,
        "rak4631_repeater": ARCH_NRF52,
    }
    app_module.BRANCH_ENV_TO_VARIANT = {"main": {
        "heltec_v3_repeater": "heltec_v3",
        "rak4631_repeater": "rak4631",
    }}
    app_module.BRANCH_ENV_TYPE_MAP = {"main": {
        "heltec_v3_repeater": "repeater",
        "rak4631_repeater": "repeater",
    }}
    app_module.BRANCH_ENV_ARCH_MAP = {"main": {
        "heltec_v3_repeater": ARCH_ESP32,
        "rak4631_repeater": ARCH_NRF52,
    }}
    app_module.BRANCH_VARIANT_CACHE = {"main": FAKE_VARIANTS}
    app_module.VARIANT_READY.set()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(app_module, "_get_official_releases", lambda: {})
        yield tmp


@pytest.fixture(scope="session")
def live_server(patch_app_for_ui_tests):
    """Start the Flask app on a free port for the duration of the test session."""
    import socket

    # Find a free port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    flask_app.config["TESTING"] = True
    flask_app.config["SERVER_NAME"] = f"127.0.0.1:{port}"

    server_thread = threading.Thread(
        target=lambda: flask_app.run(
            host="127.0.0.1",
            port=port,
            use_reloader=False,
            ssl_context=None,
        ),
        daemon=True,
    )
    server_thread.start()

    # Wait until the server responds
    import urllib.request as _ur
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            _ur.urlopen(f"http://127.0.0.1:{port}/")
            break
        except Exception:
            time.sleep(0.1)

    yield f"http://127.0.0.1:{port}"


@pytest.fixture(scope="session")
def server_url(live_server):
    return live_server


# ── Helper: inject a done job and return job_id ───────────────────────────────

def inject_nrf52_job(tmp_path):
    job_id = "ui-nrf52-test-job"
    make_done_job(tmp_path, job_id, arch=ARCH_NRF52, env_id="rak4631_repeater")
    return job_id


def inject_esp32_job(tmp_path):
    job_id = "ui-esp32-test-job"
    make_done_job(tmp_path, job_id, arch=ARCH_ESP32, env_id="heltec_v3_repeater")
    return job_id


# ── Page-level tests ──────────────────────────────────────────────────────────

class TestPageLoad:
    def test_page_title_and_heading(self, page: Page, server_url: str):
        page.goto(server_url + "/?mode=custom")
        name = "MeshCore Custom Firmware Flasher and Builder"
        expect(page).to_have_title(name)
        expect(page.get_by_role("heading", level=1, name=name)).to_be_visible()
        expect(page.locator("header p")).to_have_text(
            "Select your hardware, choose a firmware type, customise settings, then build & flash"
        )

    def test_theme_defaults_dark_and_remembers_selection(self, page: Page, server_url: str):
        page.emulate_media(color_scheme="light")
        page.goto(server_url + "/?mode=custom")
        dark = page.get_by_role("button", name="Dark mode", exact=True)
        light = page.get_by_role("button", name="Light mode", exact=True)
        root = page.locator("html")

        expect(root).to_have_css("color-scheme", "dark")
        expect(dark).to_have_attribute("aria-pressed", "true")
        for button in (dark, light):
            expect(button.locator("svg")).to_be_visible()
            expect(button).to_have_text("")

        light.click()
        expect(root).to_have_css("color-scheme", "light")
        page.reload()
        expect(light).to_have_attribute("aria-pressed", "true")
        expect(root).to_have_css("color-scheme", "light")
        expect(page.get_by_role("button", name="Copy Link")).to_be_visible()

        dark.click()
        expect(root).to_have_css("color-scheme", "dark")

    def test_build_button_present(self, page: Page, server_url: str):
        page.goto(server_url + "/?mode=custom")
        build_btn = page.locator("#buildBtn")
        expect(build_btn).to_be_visible()

    def test_branch_selector_present(self, page: Page, server_url: str):
        page.goto(server_url + "/?mode=custom")
        expect(page.locator("#branchSelect")).to_be_visible()

    def test_variant_selector_present(self, page: Page, server_url: str):
        page.goto(server_url + "/?mode=custom")
        expect(page.locator("#variantSelect")).to_be_visible()

    def test_download_btn_hidden_initially(self, page: Page, server_url: str):
        page.goto(server_url + "/?mode=custom")
        expect(page.locator("#downloadBtn")).not_to_be_visible()

    def test_download_zip_btn_hidden_initially(self, page: Page, server_url: str):
        page.goto(server_url + "/?mode=custom")
        expect(page.locator("#downloadZipBtn")).not_to_be_visible()

    def test_flash_container_hidden_initially(self, page: Page, server_url: str):
        page.goto(server_url + "/?mode=custom")
        expect(page.locator("#flashContainer")).not_to_be_visible()

    def test_log_box_present(self, page: Page, server_url: str):
        page.goto(server_url + "/?mode=custom")
        expect(page.locator("#logBox")).to_be_visible()


class TestPrivacyAndCreditsPages:
    def test_privacy_page_loads(self, page: Page, server_url: str):
        page.goto(f"{server_url}/privacy")
        assert page.title() != ""

    def test_credits_page_loads(self, page: Page, server_url: str):
        page.goto(f"{server_url}/credits")
        assert page.title() != ""


class TestApiEndpointsFromBrowser:
    """Exercise JSON API endpoints from the browser context."""

    def test_flags_endpoint(self, page: Page, server_url: str):
        resp = page.request.get(f"{server_url}/api/flags")
        assert resp.ok
        data = resp.json()
        assert isinstance(data, list)
        assert len(data) > 0

    def test_variants_endpoint(self, page: Page, server_url: str):
        resp = page.request.get(f"{server_url}/api/variants?branch=main")
        assert resp.ok
        data = resp.json()
        assert data["status"] == "ready"

    def test_status_404_for_unknown_job(self, page: Page, server_url: str):
        resp = page.request.get(f"{server_url}/api/status/unknown-job")
        assert resp.status == 404

    def test_download_zip_404_for_unknown_job(self, page: Page, server_url: str):
        resp = page.request.get(f"{server_url}/api/download_zip/unknown-job")
        assert resp.status == 404


class TestDownloadButtons:
    """Tests that verify the download and zip-download buttons appear correctly."""

    def test_esp32_download_btn_visible_after_done(
        self, page: Page, server_url: str, tmp_path
    ):
        """For an ESP32 job, the hex/bin download button should be visible."""
        job_id = inject_esp32_job(tmp_path)
        try:
            page.goto(server_url + "/?mode=custom")

            # Simulate what checkFinalStatus does: call the status endpoint
            status_resp = page.request.get(f"{server_url}/api/status/{job_id}")
            assert status_resp.ok
            data = status_resp.json()
            assert data["status"] == "done"
            assert data["has_zip"] is False
        finally:
            with app_module.builds_lock:
                app_module.builds.pop(job_id, None)

    def test_nrf52_status_has_zip(
        self, page: Page, server_url: str, tmp_path
    ):
        """For an nRF52 job, /api/status should report has_zip=true."""
        job_id = inject_nrf52_job(tmp_path)
        try:
            status_resp = page.request.get(f"{server_url}/api/status/{job_id}")
            assert status_resp.ok
            data = status_resp.json()
            assert data["has_zip"] is True
            assert data["zip_filename"].endswith(".zip")
        finally:
            with app_module.builds_lock:
                app_module.builds.pop(job_id, None)

    def test_nrf52_zip_download_returns_zip(
        self, page: Page, server_url: str, tmp_path
    ):
        """For an nRF52 job, /api/download_zip should return a valid zip file."""
        job_id = inject_nrf52_job(tmp_path)
        try:
            zip_resp = page.request.get(f"{server_url}/api/download_zip/{job_id}")
            assert zip_resp.ok
            assert "application/zip" in zip_resp.headers.get("content-type", "")
            zf = zipfile.ZipFile(io.BytesIO(zip_resp.body()))
            assert set(zf.namelist()) == {"manifest.json", "firmware.bin", "firmware.dat"}
        finally:
            with app_module.builds_lock:
                app_module.builds.pop(job_id, None)

    def test_nrf52_zip_download_does_not_wipe_job(
        self, page: Page, server_url: str, tmp_path
    ):
        """Downloading the zip should NOT remove the build job."""
        job_id = inject_nrf52_job(tmp_path)
        try:
            page.request.get(f"{server_url}/api/download_zip/{job_id}")
            with app_module.builds_lock:
                assert job_id in app_module.builds, "Job was unexpectedly removed by zip download"
        finally:
            with app_module.builds_lock:
                app_module.builds.pop(job_id, None)

    def test_esp32_zip_download_returns_400(
        self, page: Page, server_url: str, tmp_path
    ):
        """ESP32 builds should return 400 for the zip endpoint."""
        job_id = inject_esp32_job(tmp_path)
        try:
            resp = page.request.get(f"{server_url}/api/download_zip/{job_id}")
            assert resp.status == 400
        finally:
            with app_module.builds_lock:
                app_module.builds.pop(job_id, None)


class TestBuildButtonBehaviour:
    """Smoke tests for the build form interactions."""

    def test_build_button_disabled_without_env(self, page: Page, server_url: str):
        page.goto(server_url + "/?mode=custom")
        # Variant selector starts with no selection → build btn disabled
        build_btn = page.locator("#buildBtn")
        expect(build_btn).to_be_disabled()

    def test_variant_selector_populated(self, page: Page, server_url: str):
        page.goto(server_url + "/?mode=custom")
        # Wait for variants to load (the fixture pre-populates the cache)
        page.wait_for_function(
            "document.querySelector('#variantSelect').options.length > 1",
            timeout=5000,
        )
        options = page.locator("#variantSelect option")
        assert options.count() > 1

    def test_selecting_variant_shows_env_select(self, page: Page, server_url: str):
        page.goto(server_url + "/?mode=custom")
        page.wait_for_function(
            "document.querySelector('#variantSelect').options.length > 1",
            timeout=5000,
        )
        # Select the first real variant
        page.select_option("#variantSelect", index=1)
        # The role dropdown field should now be visible
        page.wait_for_selector("#envField", state="visible", timeout=3000)
        expect(page.locator("#envField")).to_be_visible()
        expect(page.locator("#envSelect")).to_be_visible()


def test_building_disables_source_and_hardware_selectors(page, server_url):
    page.goto(server_url + "/?mode=custom")
    expect(page.locator("#branchSelect")).to_be_enabled()
    page.evaluate("setBuilding(true)")
    expect(page.locator("#branchSelect")).to_be_disabled()
    expect(page.locator("#variantSelect")).to_be_disabled()


def test_clear_log_leaves_downloads_and_flash_controls(page, server_url):
    page.goto(server_url + "/?mode=custom")
    page.evaluate("""() => {
        appendLog('Build complete');
        for (const id of ['flashContainer', 'consolePanel', 'downloadBtn', 'downloadZipBtn']) {
            document.getElementById(id).classList.add('visible');
        }
        const otherFirmware = document.getElementById('otherFirmware');
        otherFirmware.hidden = false;
        otherFirmware.open = true;
        window._flashBuffer = new ArrayBuffer(16);
    }""")
    page.locator(".log-header").get_by_role("button", name="Clear log").click()
    expect(page.locator("#logBox")).not_to_contain_text("Build complete")
    for item in ["flashContainer", "consolePanel", "downloadBtn", "downloadZipBtn"]:
        expect(page.locator(f"#{item}")).to_be_visible()
    assert page.evaluate("window._flashBuffer.byteLength") == 16


def test_repo_releases_come_first_and_link_waits_for_catalog(page, server_url):
    tag = "bbn-brew-v0.3.2"
    repo = "https://github.com/ElectroMW/MeshCore"
    held = []
    page.route("**/api/branches", lambda route: held.append(route))
    page.route("**/api/releases", lambda route: route.fulfill(json={
        "releases": [tag], "repo_url": "https://github.com/meshcore-dev/MeshCore.git",
    }))
    page.route("**/api/repo-releases", lambda route: route.fulfill(json={
        "releases": [tag], "release_dates": {tag: "2026-12-20"}, "repo_url": f"{repo}.git",
    }))
    page.route("**/api/variants?*", lambda route: route.fulfill(json={
        "status": "ready", "variants": FAKE_VARIANTS,
    }))
    with page.expect_request("**/api/branches"):
        page.goto(f"{server_url}/?branch=repo-release%3A{tag}")
    link = page.locator("#repoLink")
    expect(link).to_be_hidden()
    assert link.get_attribute("href") is None
    assert link.inner_text().strip() == ""

    held[0].fulfill(json={"branches": ["main"], "repo_url": f"{repo}.git"})
    selector = page.locator("#branchSelect")
    expect(selector).to_have_value(f"repo-release:{tag}")
    assert selector.locator("optgroup").evaluate_all("(groups) => groups.map(group => group.label)") == [
        "ElectroMW/MeshCore releases", "Branches", "Official MeshCore releases",
    ]
    expect(selector.locator("optgroup").first.locator("option")).to_have_text(f"{tag} · 2026-12-20")
    expect(link).to_be_visible()
    expect(link).to_have_attribute("href", f"{repo}/releases/tag/{tag}")
    expect(page.locator("#variantSelect option[value='heltec_v3']")).to_have_count(1)


def test_official_release_uses_its_own_variant_selection(page, server_url):
    selection = "release:repeater-v1.19.0"
    page.route("**/api/branches", lambda route: route.fulfill(json={"branches": ["main", "spam9b-any-region"], "branch_commits": {"main": "0123456789"}}))
    page.route("**/api/releases", lambda route: route.fulfill(json={
        "releases": ["repeater-v1.19.0"],
        "release_dates": {"repeater-v1.19.0": "2026-12-05"},
        "repo_url": "https://github.com/meshcore-dev/MeshCore.git",
    }))

    def serve_variants(route):
        variants = FAKE_VARIANTS if "release%3A" in route.request.url else []
        route.fulfill(json={"status": "ready", "variants": variants})

    page.route("**/api/variants?*", serve_variants)
    page.goto(server_url + "/?branch=release%3Arepeater-v1.19.0")
    expect(page.locator("#branchSelect")).to_have_value(selection)
    expect(page.locator("optgroup[label='Official MeshCore releases'] option")).to_have_text("repeater-v1.19.0 · 2026-12-05")
    expect(page.locator("#branchSelect option[value=main]")).to_have_text("main · 0123456")
    expect(page.locator("#variantSelect option[value='heltec_v3']")).to_have_count(1)
    expect(page.locator("#repoLink")).to_have_attribute(
        "href", "https://github.com/meshcore-dev/MeshCore/releases/tag/repeater-v1.19.0"
    )


def test_refresh_restores_firmware_selection_without_putting_flag_values_in_url(page, server_url):
    tag = "bbn-brew-v0.5.0"
    source = f"repo-release:{tag}"
    page.route("**/api/branches", lambda route: route.fulfill(json={"branches": ["main"]}))
    page.route("**/api/releases", lambda route: route.fulfill(json={"releases": []}))
    page.route("**/api/repo-releases", lambda route: route.fulfill(json={"releases": [tag]}))
    page.route("**/api/variants?*", lambda route: route.fulfill(json={
        "status": "ready", "variants": FAKE_VARIANTS,
    }))

    page.goto(server_url + "/?mode=custom&ref=docs#setup")
    history_length = page.evaluate("history.length")
    page.select_option("#branchSelect", source)
    page.select_option("#variantSelect", "heltec_v3")
    page.select_option("#envSelect", "heltec_v3_room_server")
    page.check("#customFlagsChk")
    page.fill("#flag_ADVERT_NAME", "My Room")
    page.fill("#flag_ADMIN_PASSWORD", "private-test-value")
    url = urlsplit(page.url)
    assert parse_qs(url.query) == {
        "mode": ["custom"], "ref": ["docs"], "branch": [source], "variant": ["heltec_v3"],
        "env": ["heltec_v3_room_server"], "flags": ["1"],
    }
    assert url.fragment == "setup"
    assert page.evaluate("history.length") == history_length

    page.reload()
    expect(page.locator("#branchSelect")).to_have_value(source)
    expect(page.locator("#variantSelect")).to_have_value("heltec_v3")
    expect(page.locator("#envSelect")).to_have_value("heltec_v3_room_server")
    expect(page.locator("#customFlagsChk")).to_be_checked()
    expect(page.locator("#flag_ADVERT_NAME")).to_have_value("My Room")
    expect(page.locator("#flag_ADMIN_PASSWORD")).to_have_value("private-test-value")

    page.select_option("#branchSelect", "main")
    assert parse_qs(urlsplit(page.url).query) == {"mode": ["custom"], "ref": ["docs"], "branch": ["main"], "flags": ["1"]}
    page.reload()
    expect(page.locator("#branchSelect")).to_have_value("main")
    expect(page.locator("#variantSelect option[value='heltec_v3']")).to_have_count(1)
    expect(page.locator("#variantSelect")).to_have_value("")
    page.select_option("#variantSelect", "heltec_v3")
    expect(page.locator("#envSelect")).to_have_value("heltec_v3_repeater")
    page.uncheck("#customFlagsChk")
    assert "flags" not in parse_qs(urlsplit(page.url).query)


def test_editing_a_shared_flag_preserves_the_edit_on_refresh(page, server_url):
    params = {
        "branch": "main", "variant": "heltec_v3", "env": "heltec_v3_room_server",
        "flags": "1", "ADVERT_NAME": "Shared Name", "ADVERT_LAT": "52.0",
    }
    page.goto(f"{server_url}/?{urlencode(params)}")
    expect(page.locator("#flag_ADVERT_NAME")).to_have_value("Shared Name")
    page.fill("#flag_ADVERT_NAME", "Edited Name")
    del params["ADVERT_NAME"]
    params["mode"] = "custom"
    expect(page).to_have_url(f"{server_url}/?{urlencode(params)}")
    page.reload()
    expect(page.locator("#flag_ADVERT_NAME")).to_have_value("Edited Name")
    expect(page.locator("#flag_ADVERT_LAT")).to_have_value("52.0")


def test_queue_advances_without_log_stream(page, server_url):
    job = "queue-ui-test"
    status = {"status": "queued", "queue_position": 2}
    page.route("**/api/branches", lambda route: route.fulfill(json={"branches": ["main"]}))
    page.route("**/api/variants?*", lambda route: route.fulfill(json={
        "status": "ready", "variants": FAKE_VARIANTS,
    }))
    page.route("**/api/build", lambda route: route.fulfill(json={"job_id": job}))
    page.route(f"**/api/log/{job}", lambda route: route.abort())
    page.route(f"**/api/status/{job}", lambda route: route.fulfill(json=status))

    page.goto(server_url + "/?mode=custom")
    page.select_option("#variantSelect", "heltec_v3")
    page.select_option("#envSelect", "heltec_v3_repeater")
    page.click("#buildBtn")
    expect(page.locator("#statusBadge")).to_have_text("Queued #2")
    status["queue_position"] = 1
    expect(page.locator("#statusBadge")).to_have_text("Queued #1")
    status["status"] = "running"
    expect(page.locator("#statusBadge")).to_have_text("Running")
    expect(page.locator("#buildBtn")).to_be_disabled()
    status.update(status="error", error="Test build ended")
    expect(page.locator("#statusBadge")).to_have_text("Error")
    expect(page.locator("#buildBtn")).to_be_enabled()


@pytest.mark.parametrize("vendor, header, expected_baudrate, expected_compression", [
    (0x303A, [0xe9, 9], 115200, False),
    (0x10C4, [0xe9, 9], 921600, True),
    (0x303A, [0xff, 9], 115200, None),
    (0x303A, [0xe9, 0], 115200, None),
])
def test_esp32_flash_validates_and_writes_for_selected_port(
    page, server_url, vendor, header, expected_baudrate, expected_compression
):
    page.route("**/api/branches", lambda route: route.fulfill(json={"branches": ["main"]}))
    page.route("**/api/releases", lambda route: route.fulfill(json={"releases": []}))
    page.add_init_script(f"""
        Object.defineProperty(navigator, 'serial', {{ value: {{
            requestPort: async () => ({{ getInfo: () => ({{ usbVendorId: {vendor} }}) }})
        }} }});
    """)
    page.goto(server_url + "/?mode=custom")
    page.evaluate("""
        async ([magic, chipId]) => {
            const data = new Uint8Array(32);
            data[0] = magic;
            data[12] = chipId;
            window._flashBuffer = data.buffer;
            window._esptoolBlobUrl = URL.createObjectURL(new Blob([`
                export class Transport {
                    async disconnect() { window.testDisconnected = true; }
                }
                export class ESPLoader {
                    constructor(options) { window.testBaudrate = options.baudrate; }
                    async main() {
                        this.chip = { BOOTLOADER_FLASH_OFFSET: 0, CHIP_NAME: 'ESP32-S3', IMAGE_CHIP_ID: 9 };
                    }
                    async writeFlash(options) {
                        window.testFlashAddress = options.fileArray[0].address;
                        window.testCompression = options.compress;
                        window.testTypedImage = options.fileArray[0].data instanceof Uint8Array;
                    }
                }
            `], { type: 'application/javascript' }));
            await window.startFlash();
        }
    """, header)
    assert page.evaluate("window.testBaudrate") == expected_baudrate
    assert page.evaluate("window.testDisconnected")
    if expected_compression is None:
        assert page.evaluate("window.testFlashAddress") is None
        expect(page.locator("#flashStatusText")).to_contain_text("Check the selected board")
    else:
        assert page.evaluate("window.testFlashAddress") == 0
        assert page.evaluate("window.testCompression") is expected_compression
        assert page.evaluate("window.testTypedImage")
        expect(page.locator("#flashStatusText")).to_contain_text("Flash complete")


def test_boot_mode_help_matches_selected_hardware(page, server_url):
    instructions = {
        "esp32": "BOOT",
        "nrf52": "twice quickly",
        "rp2040": "BOOTSEL",
        "stm32": "BOOT0",
    }
    variants = [{
        "id": arch, "label": arch, "arch": arch,
        "envs": [{"id": f"{arch}_repeater", "type": "repeater", "label": "Repeater"}],
    } for arch in instructions]
    page.route("**/api/branches", lambda route: route.fulfill(json={"branches": ["main"]}))
    page.route("**/api/variants?*", lambda route: route.fulfill(json={"status": "ready", "variants": variants}))
    page.goto(server_url + "/?mode=custom")
    help_panel = page.locator("#bootInstructions")
    expect(help_panel).to_be_hidden()
    for arch, text in instructions.items():
        page.select_option("#variantSelect", arch)
        if help_panel.get_attribute("open") is None:
            help_panel.locator("summary").click()
        active = help_panel.locator(f"[data-boot-arch='{arch}']")
        expect(active).to_be_visible()
        expect(active).to_contain_text(text)
        expect(help_panel.locator("[data-boot-arch]:visible")).to_have_count(1)
    page.select_option("#variantSelect", "")
    expect(help_panel).to_be_hidden()


@pytest.mark.parametrize("upstream_available", [True, False])
def test_source_selector_waits_for_both_catalogs(page, server_url, upstream_available):
    held_requests = []
    page.route("**/api/branches", lambda route: route.fulfill(json={"branches": ["main"]}))
    page.route("**/api/releases", lambda route: held_requests.append(route))
    page.route("**/api/variants?*", lambda route: route.fulfill(json={"status": "ready", "variants": FAKE_VARIANTS}))
    with page.expect_response("**/api/branches"), page.expect_request("**/api/releases"):
        page.goto(server_url + "/?mode=custom")
    selector = page.locator("#branchSelect")
    expect(selector).to_be_disabled()
    expect(selector.locator("option")).to_have_text("Loading branches and releases…")
    assert len(held_requests) == 1
    if upstream_available:
        held_requests[0].fulfill(json={"releases": ["repeater-v1.19.0"]})
        expect(selector.locator("option")).to_have_text(["main", "repeater-v1.19.0"])
        expect(page.locator("#releaseLoadNote")).to_be_hidden()
    else:
        held_requests[0].fulfill(status=502)
        expect(selector.locator("option")).to_have_text(["main"])
        expect(page.locator("#releaseLoadNote")).to_be_visible()
    expect(selector).to_be_enabled()


def test_bbn_button_and_legacy_link_select_renamed_branch(page, server_url):
    page.route("**/api/branches", lambda route: route.fulfill(json={"branches": ["main", "bbn-brew"]}))
    page.route("**/api/variants?*", lambda route: route.fulfill(json={"status": "ready", "variants": FAKE_VARIANTS}))
    page.goto(server_url + "/?branch=spam9b-any-region")
    expect(page.locator("#branchSelect")).to_have_value("bbn-brew")
    shortcut = page.get_by_role("link", name="BBN Firmware")
    expect(shortcut).to_be_visible()
    expect(shortcut).to_have_attribute("href", "?branch=bbn-brew")
    page.select_option("#branchSelect", "main")
    shortcut.click()
    expect(page.locator("#branchSelect")).to_have_value("bbn-brew")


@pytest.mark.parametrize("width", [320, 390])
def test_mobile_source_controls_fit_and_branch_hash_links_to_github(page, server_url, width):
    branch = "feature/add-default-region-scope-support"
    commit = "a" * 40
    page.set_viewport_size({"width": width, "height": 720})
    page.route("**/api/branches", lambda route: route.fulfill(json={
        "branches": [branch], "branch_commits": {branch: commit},
        "repo_url": "https://github.com/ElectroMW/MeshCore.git",
    }))
    page.route("**/api/variants?*", lambda route: route.fulfill(json={"status": "ready", "variants": FAKE_VARIANTS}))
    page.goto(server_url + "/?mode=custom")
    link = page.locator("#branchHashLink")
    expect(link).to_have_text("aaaaaaa")
    expect(link).to_have_attribute("href", f"https://github.com/ElectroMW/MeshCore/tree/{branch}")
    expect(link).to_have_attribute("target", "_blank")
    expect(link).to_have_attribute("title", f"Open {branch} on GitHub in a new tab · {commit}")
    expect(page.locator("#branchSelect")).to_have_value(branch)
    assert page.evaluate("document.documentElement.scrollWidth") == width


def test_nrf52_flash_and_uf2_use_the_finished_build_architecture(page, server_url, tmp_path):
    job_id = inject_nrf52_job(tmp_path)
    uf2 = tmp_path / "firmware.uf2"
    uf2.write_bytes(b"UF2")
    app_module.builds[job_id]["uf2_path"] = str(uf2)
    page.goto(server_url + "/?mode=custom")
    page.evaluate("""async jobId => {
        currentArch = 'esp32';
        window.testDfuPackets = [];
        window.testDfuSignals = [];
        window.testDfuClosed = false;
        let inputController;
        const port = {
            getInfo() { return {usbVendorId: 0x239a, usbProductId: 0x0029}; },
            async open(options) {
                this.baudRate = options.baudRate;
                if (options.baudRate === 1200) window.testResetBaud = options.baudRate;
                else window.testDfuBaud = options.baudRate;
                this.readable = new ReadableStream({start(controller) { inputController = controller; }});
                this.writable = new WritableStream({write(bytes) {
                    const frame = [];
                    for (let i = 1; i < bytes.length - 1; ++i) {
                        frame.push(bytes[i] === 0xdb ? (bytes[++i] === 0xdc ? 0xc0 : 0xdb) : bytes[i]);
                    }
                    const body = frame.slice(4, -2);
                    window.testDfuPackets.push(body[0]);
                    if (body[0] === 3) window.testDfuStart = [...bytes];
                    const ack = (((frame[0] & 7) + 1) % 8) << 3;
                    inputController.enqueue(new Uint8Array([0xc0, ack, 0]));
                    inputController.enqueue(new Uint8Array([0, (-ack) & 255, 0xc0]));
                }});
            },
            async setSignals(signals) { window.testDfuSignals.push([this.baudRate, signals.dataTerminalReady]); },
            async close() { window.testDfuClosed = true; },
        };
        Object.defineProperty(navigator, 'serial', {
            configurable: true, value: {async requestPort() { return port; }},
        });
        const status = await (await fetch('/api/status/' + jobId)).json();
        await checkFinalStatus(jobId, status);
    }""", job_id)
    expect(page.locator("#flashNote")).to_contain_text("Recommended: click Enter DFU Mode")
    expect(page.locator("#downloadBtn")).not_to_be_visible()
    expect(page.locator("#downloadUf2Btn")).not_to_be_visible()
    page.get_by_text("Use a UF2 file instead", exact=True).click()
    expect(page.locator("#uf2Fallback")).to_contain_text("Tap RESET twice quickly")
    expect(page.locator("#downloadZipBtn")).not_to_be_visible()
    expect(page.locator("#downloadHexBtn")).not_to_be_visible()
    with page.expect_download() as download:
        page.get_by_role("button", name="Download UF2", exact=True).click()
    assert download.value.suggested_filename == "meshcore_rak4631_repeater.uf2"
    page.get_by_text("Bluetooth update (DFU ZIP) and other files", exact=True).click()
    expect(page.locator("#downloadZipBtn")).to_be_visible()
    expect(page.locator("#downloadHexBtn")).to_be_visible()
    with page.expect_download() as download:
        page.locator("#downloadZipBtn").click()
    assert download.value.suggested_filename == "meshcore_rak4631_repeater.zip"
    with page.expect_download() as download:
        page.locator("#downloadHexBtn").click()
    assert download.value.suggested_filename == "meshcore_rak4631_repeater.hex"
    page.locator("#dfuBtn").click()
    expect(page.locator("#flashStatusText")).to_contain_text("select the new port")
    assert page.evaluate("window.testResetBaud") == 1200
    page.locator("#flashBtn").click()
    expect(page.locator("#flashStatusText")).to_contain_text("Flash complete")
    expect(page.locator("#consoleBox")).to_contain_text("Selected USB device 239a:0029")
    assert page.evaluate("window.testDfuPackets") == [3, 1, 4, 5]
    assert page.evaluate("window.testDfuSignals") == [[1200, True], [1200, False], [115200, True]]
    # START packet for the 11-byte fixture, including SLIP framing and CRC-16.
    assert bytes(page.evaluate("window.testDfuStart")) == bytes.fromhex(
        "c0 d1 4e 01 e0 03 00 00 00 04 00 00 00 00 00 00 00 00 00 00 00 0b 00 00 00 74 b1 c0"
    )
    assert page.evaluate("window.testDfuBaud") == 115200
    assert page.evaluate("window.testDfuClosed")


@pytest.mark.parametrize("reply, expected", [
    ([], "The selected port returned no bytes."),
    ([0xc0, 0x10, 0, 0, 0, 0xc0], "returned 6 bytes without a valid DFU acknowledgement."),
])
def test_nrf52_dfu_timeout_identifies_handshake_and_port_response(page, server_url, reply, expected):
    page.goto(server_url + "/?mode=custom")
    result = page.evaluate("""async reply => {
        const { flashNrf52 } = await import('/static/nrf52-dfu.mjs');
        let inputController;
        let writes = 0;
        let closed = false;
        const port = {
            async open() {},
            async setSignals() {},
            async close() { closed = true; },
            readable: new ReadableStream({start(controller) { inputController = controller; }}),
            writable: new WritableStream({write() {
                writes++;
                if (reply.length) inputController.enqueue(Uint8Array.from(reply));
            }}),
        };
        try {
            await flashNrf52(port, Uint8Array.of(1, 0, 0, 0, 0x42, 0x24).buffer, () => {});
        } catch (error) {
            return {message: error.message, writes, closed};
        }
    }""", reply)
    assert "initial handshake" in result["message"]
    assert expected in result["message"]
    assert result["writes"] == 1
    assert result["closed"]


@pytest.mark.parametrize("has_zip", [True, False])
def test_nrf52_keeps_a_primary_download_when_uf2_is_unavailable(page, server_url, tmp_path, has_zip):
    job_id = inject_nrf52_job(tmp_path)
    if not has_zip:
        app_module.builds[job_id]["zip_path"] = None
    page.goto(server_url + "/?mode=custom")
    page.evaluate("""async jobId => {
        Object.defineProperty(navigator, 'serial', {configurable: true, value: undefined});
        const status = await (await fetch('/api/status/' + jobId)).json();
        await checkFinalStatus(jobId, status);
    }""", job_id)

    expect(page.locator("#downloadBtn")).to_have_text("Download DFU ZIP" if has_zip else "Download HEX")
    expect(page.locator("#downloadBtn")).to_be_visible()
    expect(page.locator("#downloadNote")).not_to_be_visible()
    if has_zip:
        expect(page.locator("#otherFirmware")).to_be_visible()
        expect(page.locator("#downloadHexBtn")).not_to_be_visible()
        # The DFU ZIP is the main download here, so the section holds only the other files.
        page.get_by_text("Other firmware files", exact=True).click()
        expect(page.locator("#downloadHexBtn")).to_be_visible()
    else:
        expect(page.locator("#otherFirmware")).not_to_be_visible()

@pytest.mark.parametrize("button", ["#dfuBtn", "#flashBtn"])
def test_nrf52_usb_failure_opens_uf2_instructions(page, server_url, tmp_path, button):
    job_id = inject_nrf52_job(tmp_path)
    uf2 = tmp_path / "firmware.uf2"
    uf2.write_bytes(b"UF2")
    app_module.builds[job_id]["uf2_path"] = str(uf2)
    page.goto(server_url + "/?mode=custom")
    page.evaluate("""async jobId => {
        Object.defineProperty(navigator, 'serial', {
            configurable: true,
            value: { async requestPort() { throw new Error('USB port unavailable'); } },
        });
        const status = await (await fetch('/api/status/' + jobId)).json();
        await checkFinalStatus(jobId, status);
    }""", job_id)
    expect(page.locator("#downloadUf2Btn")).not_to_be_visible()
    page.locator(button).click()
    expect(page.locator("#flashStatusText")).to_contain_text("USB port unavailable")
    expect(page.locator("#downloadUf2Btn")).to_be_visible()
    expect(page.locator("#uf2Fallback")).to_contain_text("Tap RESET twice quickly")


def test_nrf52_uf2_is_primary_when_browser_has_no_web_serial(page, server_url, tmp_path):
    job_id = inject_nrf52_job(tmp_path)
    uf2 = tmp_path / "firmware.uf2"
    uf2.write_bytes(b"UF2")
    app_module.builds[job_id]["uf2_path"] = str(uf2)
    page.goto(server_url + "/?mode=custom")
    page.evaluate("""async jobId => {
        Object.defineProperty(navigator, 'serial', {configurable: true, value: undefined});
        const status = await (await fetch('/api/status/' + jobId)).json();
        await checkFinalStatus(jobId, status);
    }""", job_id)
    expect(page.locator("#flashBtn")).not_to_be_visible()
    expect(page.locator("#downloadBtn")).to_have_text("Download UF2")
    expect(page.locator("#downloadNote")).to_contain_text("Tap RESET twice quickly")


def test_prebuilt_is_default_and_refresh_restores_image_without_a_custom_build(page, server_url):
    tag = "bbn-brew-v0.8.0"
    empty_tag = "bbn-brew-v0.7.0"
    board = "RAK_4631_repeater"
    uf2 = f"{board}--nrf52.uf2"
    page.add_init_script("Object.defineProperty(navigator, 'serial', {value: undefined})")
    page.route("**/api/prebuilt", lambda route: route.fulfill(json={"families": [
        {"id": "bbn", "label": "BBN Brew (NOC Schema 2 + various features)", "releases": [empty_tag, tag], "image_releases": [tag],
         "meshcore_versions": {tag: "v1.19.0"}},
        {"id": "noc01", "label": "NOC Schema 1 (NOC + JHubert’s filters + JHubert’s Spamguard model)", "releases": [], "source_branch": "repeater-filter-noc-schema-01"},
        {"id": "noc02", "label": "NOC Schema 2 (NOC + JHubert’s filters + Dale’s Spam 9 Model)", "releases": []},
    ]}))
    page.route(f"**/api/prebuilt/{tag}", lambda route: route.fulfill(json={"targets": [
        {"env": board, "label": "RAK4631 · Repeater", "arch": "nrf52", "assets": {"uf2": uf2}},
    ]}))
    page.route(f"**/api/prebuilt/{tag}/{uf2}", lambda route: route.fulfill(body=b"UF2 fixture"))
    page.route(f"**/api/prebuilt/{empty_tag}", lambda route: route.fulfill(json={"targets": []}))
    requests = []
    page.on("request", lambda req: requests.append(urlsplit(req.url).path))
    page.goto(server_url)
    expect(page.get_by_role("radio", name="Flash a prebuilt image")).to_be_checked()
    expect(page.locator("#buildBtn")).to_be_hidden()
    expect(page.locator("#prebuiltRelease")).to_have_value(tag)
    expect(page.locator(f'#prebuiltRelease option[value="{tag}"]')).to_have_text(f"{tag} (MeshCore v1.19.0)")
    expect(page.locator(f'#prebuiltRelease option[value="{empty_tag}"]')).to_have_text(empty_tag)
    page.select_option("#prebuiltHardware", "RAK4631 · Repeater")   # no hardware/role in the data: label, role Default
    expect(page.locator("#prebuiltRole")).to_have_value(board)
    expect(page.locator("#statusBadge")).to_have_text("Ready")
    with page.expect_download() as download:
        page.get_by_role("button", name="Download UF2", exact=True).click()
    assert download.value.suggested_filename == uf2
    page.reload()
    expect(page.locator("#prebuiltRole")).to_have_value(board)
    expect(page.locator("#statusBadge")).to_have_text("Ready")
    page.select_option("#prebuiltRelease", empty_tag)
    expect(page.get_by_role("link", name="Build this release from source")).to_have_attribute(
        "href", f"?mode=custom&branch=repo-release%3A{empty_tag}"
    )
    page.select_option("#prebuiltFamily", "noc01")
    expect(page.locator("#prebuiltNote")).to_contain_text("No released images")
    expect(page.get_by_role("link", name="Build this firmware from source")).to_have_attribute(
        "href", "?mode=custom&branch=repeater-filter-noc-schema-01"
    )
    expect(page.locator("#flashContainer")).to_be_hidden()
    assert "/api/build" not in requests
    assert "/api/branches" not in requests
    page.get_by_role("radio", name="Custom builds").check()
    expect(page.locator("#buildBtn")).to_be_visible()


@pytest.mark.parametrize("width", [360, 1280])
def test_backup_warning_is_shown_before_download_and_flash(page, server_url, width):
    """Everyone sees the backup warning, with working steps, before they can flash."""
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(server_url)
    warning = page.locator("#backupWarning")
    expect(warning).to_be_visible()
    expect(warning).to_contain_text("Back up first.")
    expect(page.get_by_text("get prv.key").first).to_be_hidden()
    warning.locator("summary").click()
    expect(warning.locator("ol")).to_be_visible()
    for command in ("get prv.key", "get name", "get radio", "get acl", "region", "set prv.key", "reboot"):
        expect(warning).to_contain_text(command)
    assert page.evaluate("""() => {
        const after = Node.DOCUMENT_POSITION_FOLLOWING, box = document.getElementById('backupWarning');
        return ['downloadBtn', 'flashContainer', 'uf2Fallback', 'otherFirmware'].every(
            id => box.compareDocumentPosition(document.getElementById(id)) & after);
    }""")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize("width", [360, 1280])
def test_startup_time_notice_is_shown_by_the_flash_button(page, server_url, width):
    """People are told to wait a minute before deciding a board isn't working."""
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(server_url)
    note = page.locator("#startupNote")
    expect(note).to_be_visible()
    expect(note).to_contain_text("wait a full minute")
    assert page.evaluate("""() => document.getElementById('flashContainer').compareDocumentPosition(
        document.getElementById('startupNote')) & Node.DOCUMENT_POSITION_FOLLOWING""")
    assert page.content().count("llow a minute for") == 2
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


# ── Known gotchas ─────────────────────────────────────────────────────────────

def _gotcha_variants():
    return [{
        "id": arch, "label": arch, "arch": arch,
        "envs": [{"id": f"{arch}_repeater", "type": "repeater", "label": "Repeater"}],
    } for arch in ("esp32", "nrf52", "stm32")]


def _route_custom(page, branches):
    page.route("**/api/branches", lambda route: route.fulfill(json={"branches": branches}))
    page.route("**/api/variants?*", lambda route: route.fulfill(
        json={"status": "ready", "variants": _gotcha_variants()}))


@pytest.mark.parametrize("width", [360, 1280])
def test_gotcha_list_is_visible_before_the_firmware_choice(page, server_url, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(server_url)
    box = page.locator("#backupWarning")
    expect(box).to_be_visible()
    for text in ("Back up first.", "Try it first on a repeater you can reach",
                 "Heltec V4, RAK4631 and SenseCAP Solar P1", "exact board and radio chip",
                 "Never choose a full erase"):
        expect(box).to_contain_text(text)
    expect(box.locator("> ul > li")).to_have_count(4)
    # It comes before the firmware choice and every download or flash control.
    assert page.evaluate("""() => {
        const box = document.getElementById('backupWarning'), after = Node.DOCUMENT_POSITION_FOLLOWING;
        return ['prebuiltFamily', 'variantSelect', 'downloadBtn', 'flashContainer']
            .every(id => box.compareDocumentPosition(document.getElementById(id)) & after);
    }""")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def shown(page, group):
    """Text of the gotcha points a visitor can currently see in one group."""
    return page.evaluate(
        "id => [...document.querySelectorAll(`#${id} li:not([hidden])`)].map(li => li.textContent).join(' | ')",
        group)


def test_gotcha_groups_with_no_board_show_only_general_points(page, server_url):
    page.goto(server_url + "/?mode=custom")
    expect(page.locator("#gotchasBefore")).to_be_visible()
    before = shown(page, "gotchasBefore")
    assert "v1.19.0 or later" in before and before.count("|") == 0
    for text in ("--esp32-wifi-update.bin", "--nrf52.zip", "transmit power"):
        assert text not in before
    assert shown(page, "gotchasDuring").count("|") == 0
    assert shown(page, "gotchasAfter").count("|") == 2
    expect(page.locator("#stm32Note")).to_be_hidden()


def test_gotchas_follow_the_selected_board_in_custom_builds(page, server_url):
    _route_custom(page, ["main", "bbn-brew"])
    page.goto(server_url + "/?mode=custom&branch=main")
    expect(page.locator("#variantSelect option")).to_have_count(4)
    page.select_option("#variantSelect", "esp32")
    assert "--esp32-wifi-update.bin" in shown(page, "gotchasBefore")
    assert "--nrf52.zip" not in shown(page, "gotchasBefore")
    assert "stuck at 100%" in shown(page, "gotchasDuring")
    assert "Bluetooth update" not in shown(page, "gotchasDuring")
    page.select_option("#variantSelect", "nrf52")
    assert "--nrf52.zip" in shown(page, "gotchasBefore")
    assert "--esp32-wifi-update.bin" not in shown(page, "gotchasBefore")
    assert "5 to 10 minutes" in shown(page, "gotchasDuring")
    assert "stuck at 100%" not in shown(page, "gotchasDuring")
    expect(page.locator("#stm32Note")).to_be_hidden()
    page.select_option("#variantSelect", "stm32")
    expect(page.locator("#stm32Note")).to_be_visible()
    expect(page.locator("#stm32Note")).to_contain_text("Wio-E5")
    page.select_option("#variantSelect", "")
    expect(page.locator("#stm32Note")).to_be_hidden()


@pytest.mark.parametrize("env, limit", [
    ("Station_G2_repeater", "19 dBm"), ("Xiao_nrf52_E22P_repeater", "20 dBm"),
    ("ikoka_nano_nrf_e22p_30dbm_room_server", "20 dBm"), ("meshnology_w12_companion_radio_ble", "13 dBm"),
    ("heltec_v4_repeater", None), ("Station_G3_ESP32_repeater", None),
    ("ikoka_nano_nrf_30dbm_repeater", None), ("Xiao_nrf52_repeater", None),
])
def test_power_limit_shows_only_for_boards_that_have_one(page, server_url, env, limit):
    _route_custom(page, ["main", "bbn-brew"])
    page.route("**/api/variants?*", lambda route: route.fulfill(json={"status": "ready", "variants": [
        {"id": "board", "label": "Board", "arch": "esp32", "envs": [{"id": env, "type": "repeater", "label": "Repeater"}]}]}))
    note = page.locator("#txLimitNote")
    page.goto(server_url + "/?mode=custom&branch=bbn-brew")
    expect(page.locator("#variantSelect option")).to_have_count(2)
    assert "transmit power" not in shown(page, "gotchasBefore")
    page.select_option("#variantSelect", "board")
    before = shown(page, "gotchasBefore")
    if limit:
        assert f"limited to {limit}" in before
    else:
        assert "transmit power" not in before
    assert "0.3" not in before
    # Other firmware doesn't enforce the limit.
    page.select_option("#branchSelect", "main")
    expect(page.locator("#variantSelect option")).to_have_count(2)
    page.select_option("#variantSelect", "board")
    expect(note).to_have_attribute("hidden", "")


def test_gotchas_follow_the_prebuilt_family_and_board(page, server_url):
    page.route("**/api/prebuilt", lambda route: route.fulfill(json={"families": [
        {"id": "bbn", "label": "BBN Brew", "releases": ["bbn-brew-v0.8.0"], "image_releases": ["bbn-brew-v0.8.0"]},
        {"id": "noc02", "label": "Other", "releases": ["v1"], "image_releases": ["v1"]},
    ]}))
    targets = [{"env": "rak", "label": "RAK4631", "arch": "nrf52", "assets": {"uf2": "rak--nrf52.uf2"}},
               {"env": "Station_G2_repeater", "label": "Station G2", "arch": "esp32", "assets": {"bin": "g2--esp32.bin"}}]
    for tag in ("bbn-brew-v0.8.0", "v1"):
        page.route(f"**/api/prebuilt/{tag}", lambda route: route.fulfill(json={"targets": targets}))
    page.route("**/api/prebuilt/*/*-*", lambda route: route.fulfill(body=b"FW"))
    page.goto(server_url)
    expect(page.locator("#prebuiltFamily")).to_have_value("bbn")
    expect(page.locator("#prebuiltHardware option")).to_have_count(3)
    page.select_option("#prebuiltHardware", "Station G2")
    expect(page.locator("#prebuiltRole")).to_have_value("Station_G2_repeater")
    assert "limited to 19 dBm" in shown(page, "gotchasBefore")
    page.select_option("#prebuiltHardware", "RAK4631")
    expect(page.locator("#statusBadge")).to_have_text("Ready")
    assert "--nrf52.zip" in shown(page, "gotchasBefore")
    assert "5 to 10 minutes" in shown(page, "gotchasDuring")
    assert "amplifier" not in shown(page, "gotchasBefore")
    page.select_option("#prebuiltFamily", "noc02")
    assert "amplifier" not in shown(page, "gotchasBefore")


@pytest.mark.parametrize("width", [360, 1280])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_gotcha_sections_fit_and_are_keyboard_reachable(page, server_url, width, theme):
    page.set_viewport_size({"width": width, "height": 900})
    page.add_init_script(f"localStorage.setItem('meshcore-flasher-theme', '{theme}')")
    page.goto(server_url)
    for id in ("gotchasBefore", "gotchasDuring", "gotchasAfter"):
        summary = page.locator(f"#{id} summary")
        summary.focus()
        page.keyboard.press("Enter")
        expect(page.locator(f"#{id}")).to_have_attribute("open", "")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    # No text sticks out of its box when everything is open.
    assert page.evaluate("""() => [...document.querySelectorAll('.gotcha-more, #backupWarning')]
        .every(box => box.scrollWidth <= box.clientWidth + 1)""")


def test_gotcha_text_is_plain_and_says_nothing_twice(page, server_url):
    html = page.request.get(server_url).text()
    start = html.index('id="backupWarning"')
    section = html[start:html.index('id="downloadBtn"')] + html[html.index('id="gotchasDuring"'):html.index('id="uf2Fallback"')]
    assert "—" not in section and "–" not in section and " - " not in section
    assert "legal" not in section.lower()
    assert "not built yet" not in section
    assert html.count("Back up first") == 1
    assert html.count("full minute") == 1


@pytest.mark.parametrize("branch, env, vl, flags", [
    ("bbn-brew", "Station_G2_repeater", True, True),
    ("bbn-brew", "Station_G3_ESP32_repeater", False, True),
    ("bbn-brew", "heltec_v4_repeater", False, False),
    ("repo-release:bbn-brew-v0.8.0", "Station_G2_logging_repeater", True, True),
    ("repo-release:bbn-brew-v0.7.0", "Station_G2_repeater", False, False),
    ("main", "Station_G2_repeater", False, False),
])
def test_station_g2_g3_build_notes_only_on_bbn_080(page, server_url, branch, env, vl, flags):
    page.route("**/api/branches", lambda route: route.fulfill(json={"branches": ["main", branch]}))
    page.route("**/api/variants?*", lambda route: route.fulfill(json={"status": "ready", "variants": [
        {"id": "board", "label": "Board", "arch": "esp32", "envs": [{"id": env, "type": "repeater", "label": "Repeater"}]}]}))
    page.goto(server_url + "/?mode=custom&branch=" + branch)
    expect(page.locator("#variantSelect option")).to_have_count(2)
    page.select_option("#variantSelect", "board")
    before = shown(page, "gotchasBefore")
    assert ("VL53L0X" in before) == vl
    assert ("-fno-exceptions" in before) == flags


# ── fl-1: hardware and role menus, board filter, OTA links ────────────────────

FL1_TAG = "bbn-brew-v0.8.0"
FL1_TARGETS = [
    {"env": "heltec_t114_repeater", "hardware": "Heltec T114", "role": "Repeater", "label": "Heltec T114 · Repeater",
     "arch": "nrf52", "assets": {"zip": "t114r--nrf52.zip", "uf2": "t114r--nrf52.uf2", "hex": "t114r--nrf52.hex"}},
    {"env": "heltec_t114_room_server", "hardware": "Heltec T114", "role": "Room Server", "label": "Heltec T114 · Room Server",
     "arch": "nrf52", "assets": {"zip": "t114s--nrf52.zip", "uf2": "t114s--nrf52.uf2", "hex": "t114s--nrf52.hex"}},
    {"env": "heltec_v4_repeater", "hardware": "Heltec V4", "role": "Repeater", "label": "Heltec V4 · Repeater",
     "arch": "esp32", "assets": {"bin": "v4--esp32.bin", "wifi_update": "v4--esp32-wifi-update.bin"}},
    {"env": "heltec_v4_room_server", "hardware": "Heltec V4", "role": "Room Server", "label": "Heltec V4 · Room Server",
     "arch": "esp32", "assets": {"bin": "v4s--esp32.bin"}},
    {"env": "rak_repeater", "hardware": "RAK4631", "role": "Repeater", "label": "RAK4631 · Repeater",
     "arch": "nrf52", "assets": {"uf2": "rak--nrf52.uf2"}},
    {"env": "oldboard", "label": "Old board", "arch": "esp32", "assets": {"bin": "old--esp32.bin"}},
]


@pytest.fixture()
def fl1_page(page, server_url):
    errors = []
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.add_init_script("Object.defineProperty(navigator, 'serial', {value: undefined})")
    page.route("**/api/prebuilt", lambda route: route.fulfill(json={"families": [
        {"id": "bbn", "label": "BBN Brew", "releases": [FL1_TAG], "image_releases": [FL1_TAG]}]}))
    page.route(f"**/api/prebuilt/{FL1_TAG}", lambda route: route.fulfill(json={"targets": FL1_TARGETS}))
    page.route(f"**/api/prebuilt/{FL1_TAG}/*", lambda route: route.fulfill(body=b"FILE"))
    page.goto(server_url)
    expect(page.locator("#prebuiltHardware option")).to_have_count(5)
    page.fl1_errors = errors
    return page


def test_hardware_menu_lists_each_board_once_and_role_follows(fl1_page):
    page = fl1_page
    names = page.locator("#prebuiltHardware option").all_text_contents()
    assert names == ["Select hardware", "Heltec T114", "Heltec V4", "Old board", "RAK4631"]
    expect(page.locator("#prebuiltRole")).to_be_disabled()
    expect(page.locator("#prebuiltRole")).to_have_value("")
    page.select_option("#prebuiltHardware", "Heltec T114")
    assert page.locator("#prebuiltRole option").all_text_contents() == ["Select role", "Repeater", "Room Server"]
    expect(page.locator("#prebuiltRole")).to_have_value("")
    page.select_option("#prebuiltRole", "heltec_t114_room_server")
    expect(page.locator("#statusBadge")).to_have_text("Ready")
    # Changing board keeps the same role if the new board has it, and the URL names the env.
    page.select_option("#prebuiltHardware", "Heltec V4")
    expect(page.locator("#prebuiltRole")).to_have_value("heltec_v4_room_server")
    assert "board=heltec_v4_room_server" in page.url
    # A board with one role chooses it by itself; one with no role data falls back to Default.
    page.select_option("#prebuiltHardware", "RAK4631")
    expect(page.locator("#prebuiltRole")).to_have_value("rak_repeater")
    page.select_option("#prebuiltHardware", "Old board")
    assert page.locator("#prebuiltRole option").all_text_contents() == ["Select role", "Default"]
    expect(page.locator("#prebuiltRole")).to_have_value("oldboard")
    # A role the new board lacks leaves the role empty and the firmware cleared.
    page.select_option("#prebuiltHardware", "Heltec T114")
    expect(page.locator("#prebuiltRole")).to_have_value("")
    expect(page.locator("#flashContainer")).to_be_hidden()
    assert page.fl1_errors == []


def test_board_in_the_url_restores_hardware_and_role(page, server_url, fl1_page):
    fl1_page.goto(server_url + "/?mode=prebuilt&type=bbn&tag=" + FL1_TAG + "&board=heltec_v4_room_server")
    expect(fl1_page.locator("#prebuiltHardware")).to_have_value("Heltec V4")
    expect(fl1_page.locator("#prebuiltRole")).to_have_value("heltec_v4_room_server")


@pytest.mark.parametrize("typed, expected", [
    ("t114", ["Heltec T114"]), ("T-114", ["Heltec T114"]), ("heltec t1", ["Heltec T114"]),
    ("HELTEC", ["Heltec T114", "Heltec V4"]), ("zzz", []),
])
def test_prebuilt_filter_matches_ignoring_case_spaces_and_hyphens(fl1_page, typed, expected):
    page = fl1_page
    box = page.locator("#prebuiltHardwareFilter")
    expect(box).to_have_attribute("type", "search")
    expect(box).to_have_attribute("enterkeyhint", "search")
    expect(box).to_have_attribute("placeholder", "Type part of a board name")
    box.fill(typed)
    shown = page.locator("#prebuiltHardware option").all_text_contents()[1:]
    assert shown == (expected or ["No board matches"])
    if not expected:
        expect(page.locator("#prebuiltHardware option").last).to_be_disabled()
    box.fill("")
    expect(page.locator("#prebuiltHardware option")).to_have_count(5)


def test_prebuilt_filter_keeps_a_matching_choice_and_drops_a_hidden_one(fl1_page):
    page = fl1_page
    page.select_option("#prebuiltHardware", "Heltec V4")
    page.select_option("#prebuiltRole", "heltec_v4_repeater")
    expect(page.locator("#statusBadge")).to_have_text("Ready")
    page.locator("#prebuiltHardwareFilter").fill("v4")
    expect(page.locator("#prebuiltHardware")).to_have_value("Heltec V4")
    expect(page.locator("#prebuiltRole")).to_have_value("heltec_v4_repeater")
    expect(page.locator("#prebuiltFamily")).to_have_value("bbn")
    expect(page.locator("#prebuiltRelease")).to_have_value(FL1_TAG)
    page.locator("#prebuiltHardwareFilter").fill("rak")
    expect(page.locator("#prebuiltHardware")).to_have_value("")
    expect(page.locator("#flashContainer")).to_be_hidden()
    expect(page.locator("#prebuiltFamily")).to_have_value("bbn")
    expect(page.locator("#prebuiltRelease")).to_have_value(FL1_TAG)
    page.keyboard.press("Tab")
    page.keyboard.press("ArrowDown")
    assert page.fl1_errors == []


def test_custom_variant_filter_works_the_same_way(page, server_url):
    _route_custom(page, ["main"])
    page.goto(server_url + "/?mode=custom&branch=main")
    expect(page.locator("#variantSelect option")).to_have_count(4)
    box = page.locator("#variantSelectFilter")
    expect(box).to_have_attribute("type", "search")
    box.fill("NRF-52")
    assert page.locator("#variantSelect option").all_text_contents() == ["-- Select hardware --", "nrf52 (NRF52)"]
    page.select_option("#variantSelect", "nrf52")
    expect(page.locator("#envSelect")).to_have_value("nrf52_repeater")
    box.fill("nrf")
    expect(page.locator("#variantSelect")).to_have_value("nrf52")
    box.fill("nomatch")
    assert page.locator("#variantSelect option").all_text_contents()[-1] == "No board matches"
    expect(page.locator("#variantSelect")).to_have_value("")
    box.fill("")
    expect(page.locator("#variantSelect option")).to_have_count(4)


def test_bluetooth_ota_link_on_nrf52_opens_the_details_and_works_again(fl1_page):
    page = fl1_page
    link = page.get_by_role("button", name="Update over Bluetooth (OTA) instead?")
    page.select_option("#prebuiltHardware", "RAK4631")
    expect(page.locator("#statusBadge")).to_have_text("Ready")
    expect(link).to_be_hidden()           # no zip for this target
    page.select_option("#prebuiltHardware", "Heltec T114")
    page.select_option("#prebuiltRole", "heltec_t114_repeater")
    expect(page.locator("#statusBadge")).to_have_text("Ready")
    expect(link).to_be_visible()
    expect(page.locator("#otherFirmwareSummary")).to_have_text("Bluetooth update (DFU ZIP) and other files")
    assert page.evaluate("""() => document.getElementById('otaLink').compareDocumentPosition(
        document.getElementById('dfuBtn')) & Node.DOCUMENT_POSITION_FOLLOWING""")
    for _ in range(2):
        link.click()
        expect(page.locator("#otherFirmware")).to_have_attribute("open", "")
        expect(page.locator("#downloadZipBtn")).to_be_focused()
        expect(page.locator("#otaNote")).to_contain_text("nRF Device Firmware Update")
        expect(page.locator("#otaNote")).to_contain_text("start ota")
        expect(page.locator("#wifiNote")).to_be_hidden()
        expect(page.locator("#downloadWifiBtn")).to_be_hidden()
        page.locator("#otherFirmware summary").click()
        expect(page.locator("#otherFirmware")).not_to_have_attribute("open", "")
    with page.expect_download() as download:
        link.click()
        page.locator("#downloadZipBtn").click()
    assert download.value.suggested_filename == "t114r--nrf52.zip"
    assert page.fl1_errors == []


def test_wifi_ota_link_only_on_esp32_with_the_wifi_file(fl1_page):
    page = fl1_page
    link = page.get_by_role("button", name="Update over Wi-Fi (OTA) instead?")
    page.select_option("#prebuiltHardware", "Heltec V4")
    page.select_option("#prebuiltRole", "heltec_v4_room_server")     # no wifi file
    expect(page.locator("#statusBadge")).to_have_text("Ready")
    expect(link).to_be_hidden()
    expect(page.get_by_role("button", name="Update over Bluetooth (OTA) instead?")).to_be_hidden()
    expect(page.locator("#wifiNote")).to_be_hidden()
    page.select_option("#prebuiltRole", "heltec_v4_repeater")
    expect(page.locator("#statusBadge")).to_have_text("Ready")
    expect(link).to_be_visible()
    expect(page.locator("#otherFirmwareSummary")).to_have_text("Wi-Fi update file and other files")
    link.click()
    expect(page.locator("#otherFirmware")).to_have_attribute("open", "")
    expect(page.locator("#downloadWifiBtn")).to_be_focused()
    for text in ("MeshCore-OTA", "Started: http://192.168.4.1/update", "start ota", "Use the --esp32.bin file only over USB"):
        expect(page.locator("#wifiNote")).to_contain_text(text)
    expect(page.locator("#otaNote")).to_be_hidden()
    expect(page.locator("#downloadZipBtn")).to_be_hidden()
    # The USB file stays the main download.
    expect(page.locator("#downloadBtn")).to_have_text("Download firmware")
    with page.expect_download() as download:
        page.locator("#downloadWifiBtn").click()
    assert download.value.suggested_filename == "v4--esp32-wifi-update.bin"
    # Moving to an nRF52 board swaps the wording back.
    page.select_option("#prebuiltHardware", "Heltec T114")
    page.select_option("#prebuiltRole", "heltec_t114_repeater")
    expect(page.locator("#otherFirmwareSummary")).to_have_text("Bluetooth update (DFU ZIP) and other files")
    expect(link).to_be_hidden()
    assert page.fl1_errors == []


def test_no_bluetooth_ota_link_for_an_nrf52_companion_radio(page, server_url):
    # `start ota` exists only on repeaters and room servers, so a companion's DFU ZIP is just another file.
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.add_init_script("Object.defineProperty(navigator, 'serial', {value: undefined})")
    targets = [{"env": "heltec_t114_companion_radio_ble", "hardware": "Heltec T114",
                "role": "Companion Radio \u2013 BLE", "label": "Heltec T114 \u00b7 Companion Radio \u2013 BLE",
                "arch": "nrf52", "assets": {"zip": "t114c--nrf52.zip", "uf2": "t114c--nrf52.uf2"}}]
    page.route("**/api/prebuilt", lambda route: route.fulfill(json={"families": [
        {"id": "bbn", "label": "BBN Brew", "releases": [FL1_TAG], "image_releases": [FL1_TAG]}]}))
    page.route(f"**/api/prebuilt/{FL1_TAG}", lambda route: route.fulfill(json={"targets": targets}))
    page.route(f"**/api/prebuilt/{FL1_TAG}/*", lambda route: route.fulfill(body=b"FILE"))
    page.goto(server_url)
    page.select_option("#prebuiltHardware", "Heltec T114")
    expect(page.locator("#prebuiltRole")).to_have_value("heltec_t114_companion_radio_ble")
    expect(page.locator("#statusBadge")).to_have_text("Ready")
    expect(page.locator("#otaLink")).to_be_hidden()
    expect(page.locator("#otaNote")).to_be_hidden()
    expect(page.locator("#otherFirmwareSummary")).to_have_text("Other firmware files")
    expect(page.locator("#downloadZipBtn")).to_be_attached()
    assert errors == []
