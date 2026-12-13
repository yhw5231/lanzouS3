"""Optional Chrome checks. Run explicitly with pytest tests/console_browser.py."""
import pytest
from playwright.sync_api import expect, sync_playwright

from conftest import PASSWORD


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(channel="chrome", headless=True)
        yield chrome
        chrome.close()


@pytest.fixture
def page(browser):
    tab = browser.new_page(locale="zh-CN")
    errors = []
    tab.on("pageerror", lambda error: errors.append(str(error)))
    yield tab
    tab.close()
    assert not errors


def login(page, gateway):
    page.goto(gateway["url"] + "/admin")
    page.locator("#admin-password").fill(PASSWORD)
    page.locator("#login-form button[type=submit]").click()


def check_width(page, width):
    page.set_viewport_size({"width": width, "height": 800})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_console_first_run_and_mixed_upload(page, gateway):
    gateway["app"].state.db.set("gateway", {"max_size_mb": 1})
    check_width(page, 320)
    login(page, gateway)
    expect(page.locator("#empty-settings")).to_have_text("配置连接")
    expect(page.locator("#upload-button")).to_be_disabled()
    page.locator("#empty-settings").click()
    expect(page.locator("#settings-page")).to_be_visible()
    check_width(page, 320)
    page.locator("[data-page=files]").click()
    page.locator("#new-bucket").click()
    page.locator("#new-bucket-name").fill("demo")
    page.locator("#bucket-form button[type=submit]").click()
    expect(page.locator("#bucket-select")).to_have_value("demo")
    expect(page.locator("#empty-state")).to_contain_text("当前桶还没有文件")
    expect(page.locator("#delete-bucket")).to_be_enabled()

    page.route("**/api/objects/upload?*", lambda route: route.fulfill(
        status=503, json={"message": "模拟上传失败"}), times=1)
    page.locator("#file-picker").set_input_files([
        {"name": name, "mimeType": "text/plain", "buffer": b"a" * size}
        for name, size in [("large.txt", 1048577), ("error.txt", 3), ("中文 +%&.txt", 4), ("small.txt", 2)]
    ])
    expect(page.locator("#upload-summary")).to_contain_text("成功 2 个，失败 2 个")
    expect(page.locator("#upload-failures")).to_contain_text("large.txt：超出 1 MiB")
    expect(page.locator("#upload-failures")).to_contain_text("error.txt：模拟上传失败")
    expect(page.locator("#file-rows tr")).to_have_count(2)
    expect(page.locator("#delete-bucket")).to_be_disabled()
    page.locator("#sort").select_option("-size")
    expect(page.locator(".key-title").first).to_have_text("中文 +%&.txt")
    page.locator("#file-rows .text-button").first.click()
    expect(page.locator("#link-key")).to_have_text("demo/中文 +%&.txt")
    check_width(page, 320)
    page.locator("#close-dialog").click()
    page.locator("#sync-remote").click()
    expect(page.locator(".object-status").first).to_have_text("正常")
    page.locator("#status-filter").select_option("unchecked")
    expect(page.locator("#empty-settings")).to_have_text("清除筛选")
    page.locator("#empty-settings").click()
    expect(page.locator("#file-rows tr")).to_have_count(2)
    page.locator("#logout").click()
    expect(page.locator("#login-view")).to_be_visible()
    expect(page.locator("#file-rows tr")).to_have_count(0)


def test_console_long_name_and_retries(page, gateway, tmp_path):
    storage = gateway["app"].state.storage
    storage.create_bucket("library")
    source = tmp_path / "entry"
    source.write_bytes(b"test")
    key = "x" * 1024
    storage.scope("library").put(key, source, "text/plain", {})
    page.route("**/api/config", lambda route: route.fulfill(status=503, json={"message": "配置不可用"}), times=1)
    login(page, gateway)
    expect(page.locator("#config-error")).to_contain_text("配置不可用")
    page.locator("#retry-config").click()
    expect(page.locator(".key-title")).to_have_text(key)
    for width in (320, 390, 620, 820, 821, 1024, 1440):
        check_width(page, width)
    page.route("**/api/objects?*", lambda route: route.fulfill(status=503, json={"message": "列表不可用"}), times=1)
    page.locator("#refresh").click()
    expect(page.locator("#empty-state")).to_contain_text("列表不可用")
    page.locator("#empty-settings").click()
    expect(page.locator(".key-title")).to_have_text(key)
