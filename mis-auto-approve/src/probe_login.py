"""探测登录页字段与验证码，不执行真实登录。"""
from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from playwright.sync_api import sync_playwright


def main() -> None:
    base = sys.argv[1] if len(sys.argv) > 1 else "http://www.cusmade.xyz:8008"
    login = urljoin(base.rstrip("/") + "/", "MIS/Public/Default.aspx")
    out = ROOT / "data" / "login_probe.png"
    out.parent.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(login, wait_until="domcontentloaded", timeout=30000)
        fields = {
            "username": page.locator("#username").count(),
            "userpass": page.locator("#userpass").count(),
            "yzCode": page.locator("#yzCode").count(),
            "Button1": page.locator("#Button1").count(),
            "thiscode": page.locator("#thiscode").count(),
        }
        page.screenshot(path=str(out), full_page=True)
        print("url:", page.url)
        print("fields:", fields)
        print("title:", page.title())
        print("screenshot:", out)
        browser.close()


if __name__ == "__main__":
    main()
