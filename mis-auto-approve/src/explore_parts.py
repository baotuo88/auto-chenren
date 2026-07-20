"""登录后打开零件管理页，导出搜索与承认相关 DOM，便于固化选择器。"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from config import build_runtime_cfg, load_config  # noqa: E402
from mis_approve import MisClient  # noqa: E402


def main() -> None:
    code = sys.argv[1] if len(sys.argv) > 1 else "WH-A029-CN234"
    mode = sys.argv[2] if len(sys.argv) > 2 else "public"
    raw = load_config()
    raw["deploy_mode"] = mode
    cfg = build_runtime_cfg(raw, mode)
    base = cfg["mis"]["base_url"].rstrip("/")
    parts_url = f"{base}/MIS/Manager/ERP/ComponentManage.aspx"
    out_dir = ROOT / "data"
    out_dir.mkdir(parents=True, exist_ok=True)

    with MisClient(cfg) as client:
        client.login()
        page = client.page
        page.goto(parts_url, wait_until="domcontentloaded")
        page.wait_for_timeout(1500)
        page.screenshot(path=str(out_dir / "parts_page.png"), full_page=True)

        # 收集 input
        inputs = []
        for el in page.locator("input").all()[:80]:
            try:
                inputs.append(
                    {
                        "id": el.get_attribute("id"),
                        "name": el.get_attribute("name"),
                        "type": el.get_attribute("type"),
                        "placeholder": el.get_attribute("placeholder"),
                        "value": el.get_attribute("value"),
                        "visible": el.is_visible(),
                    }
                )
            except Exception:  # noqa: BLE001
                pass

        buttons = []
        for el in page.locator("input[type=submit], input[type=button], button, a").all()[:120]:
            try:
                text = (el.inner_text() or el.get_attribute("value") or "").strip()
                if not text:
                    continue
                buttons.append(
                    {
                        "tag": el.evaluate("e => e.tagName"),
                        "id": el.get_attribute("id"),
                        "name": el.get_attribute("name"),
                        "href": el.get_attribute("href"),
                        "text": text[:60],
                        "visible": el.is_visible(),
                    }
                )
            except Exception:  # noqa: BLE001
                pass

        # 尝试找料号输入并查询
        filled = False
        for cand in [
            "input[id*='Part' i]",
            "input[name*='Part' i]",
            "input[id*='PN' i]",
            "input[name*='PN' i]",
            "input[id*='Code' i]",
            "input[name*='料号']",
            "input[type='text']:visible",
        ]:
            loc = page.locator(cand)
            if loc.count() == 0:
                continue
            target = loc.first
            if not target.is_visible():
                continue
            target.fill(code)
            filled = True
            break

        # 点查询
        clicked_query = False
        for label in ["查询", "搜索", "Search"]:
            btn = page.get_by_role("button", name=label)
            if btn.count() == 0:
                btn = page.locator(f"input[type=submit][value='{label}']")
            if btn.count() == 0:
                btn = page.get_by_text(label, exact=True)
            if btn.count() > 0 and btn.first.is_visible():
                btn.first.click()
                clicked_query = True
                break
        page.wait_for_timeout(2000)
        page.screenshot(path=str(out_dir / "parts_search.png"), full_page=True)

        html = page.content()
        approve_links = re.findall(
            r"<a[^>]{0,200}>(?:\s*)承认(?:\s*)</a>|<a[^>]+承认[^>]*>",
            html,
            flags=re.I,
        )
        # 更稳：抓所有含「承认」的 a
        approve_els = []
        for a in page.locator("a").all():
            try:
                t = (a.inner_text() or "").strip()
                if "承认" in t:
                    approve_els.append(
                        {
                            "text": t,
                            "href": a.get_attribute("href"),
                            "id": a.get_attribute("id"),
                            "onclick": a.get_attribute("onclick"),
                        }
                    )
            except Exception:  # noqa: BLE001
                pass

        body_snip = page.locator("body").inner_text()[:3000]
        result = {
            "parts_url": parts_url,
            "final_url": page.url,
            "title": page.title(),
            "filled_code": code,
            "filled": filled,
            "clicked_query": clicked_query,
            "inputs": inputs,
            "buttons_sample": buttons[:80],
            "approve_els": approve_els,
            "approve_html_hits": approve_links[:20],
            "body_snip": body_snip,
        }
        (out_dir / "parts_explore.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps({k: result[k] for k in [
            "parts_url", "final_url", "title", "filled", "clicked_query",
            "approve_els"
        ]}, ensure_ascii=False, indent=2))
        print("inputs_with_id:")
        for i in inputs:
            if i.get("id") and i.get("visible"):
                print(i)


if __name__ == "__main__":
    main()
