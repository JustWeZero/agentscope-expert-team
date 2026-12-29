"""Reopen the most recent Windows demo in a fresh Chromium profile."""

import sys
from getpass import getpass
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

port, screenshot = sys.argv[1:]
base = f"http://127.0.0.1:{int(port)}/aet/"
password = (
    getpass("Demo password: ") if sys.stdin.isatty() else sys.stdin.readline().strip()
)
with sync_playwright() as playwright:
    browser = playwright.chromium.launch(args=["--disable-background-networking"])
    page = browser.new_page(viewport={"width": 1440, "height": 960})
    page.goto(base)
    page.get_by_test_id("email").fill("owner@example.test")
    page.get_by_test_id("password").fill(password)
    page.get_by_test_id("submit").click()
    page.get_by_role("navigation", name="最近对话").get_by_role("button").first.click()
    expect(page.get_by_test_id("answer")).to_have_text("7")
    page.reload()
    expect(page.get_by_test_id("answer")).to_have_text("7")
    page.screenshot(path=Path(screenshot))
    print("Fresh login, reopen and refresh returned 7")
    browser.close()
