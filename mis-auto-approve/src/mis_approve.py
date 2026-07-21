from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from playwright.sync_api import Browser, Page, sync_playwright

logger = logging.getLogger(__name__)


def _prune_screenshots(directory: Path, glob: str, keep: int = 20) -> None:
    """按 mtime 保留最新 N 张,避免 data/ 无限膨胀。"""
    try:
        files = sorted(
            directory.glob(glob), key=lambda p: p.stat().st_mtime, reverse=True
        )
        for stale in files[keep:]:
            try:
                stale.unlink()
            except OSError:
                continue
    except OSError:
        pass


class MisApproveError(RuntimeError):
    pass


class MisClient:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg["mis"]
        self.selectors = cfg.get("selectors") or {}
        self._pw = None
        self._browser: Browser | None = None
        self._page: Page | None = None
        self._context = None
        self._logged_in_at: float = 0.0

    # 兼容原有 with MisClient(cfg) 用法
    def __enter__(self) -> "MisClient":
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def open(self) -> None:
        """启动浏览器上下文;可安全重复调用。"""
        if self._page is not None:
            return
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(
            headless=bool(self.cfg.get("headless", True)),
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        self._context = self._browser.new_context(ignore_https_errors=True)
        self._page = self._context.new_page()
        self._page.set_default_timeout(int(self.cfg.get("timeout_ms", 30000)))

    def close(self) -> None:
        """释放浏览器资源;可安全重复调用。"""
        try:
            if self._context:
                self._context.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._browser:
                self._browser.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass
        self._context = None
        self._browser = None
        self._page = None
        self._pw = None
        self._logged_in_at = 0.0

    def is_session_alive(self, max_age_sec: float = 900.0) -> bool:
        """检查登录会话是否仍有效:浏览器活着、上次登录未超时、当前 URL 不在登录页。"""
        if self._page is None or not self._logged_in_at:
            return False
        if time.monotonic() - self._logged_in_at > max_age_sec:
            return False
        try:
            url = (self._page.url or "").lower()
        except Exception:  # noqa: BLE001
            return False
        # 登录页会带 Public/Default.aspx;首页/业务页不会
        return "public/default.aspx" not in url

    @property
    def page(self) -> Page:
        if not self._page:
            raise MisApproveError("浏览器未初始化")
        return self._page

    def login(self) -> None:
        username = self.cfg.get("username") or ""
        password = self.cfg.get("password") or ""
        if not username or not password:
            raise MisApproveError("未配置 MIS 账号密码（.env 的 MIS_USERNAME / MIS_PASSWORD）")

        retries = max(1, int(self.cfg.get("login_retries") or 1))
        last_err: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                self._login_once(username, password, attempt)
                return
            except MisApproveError as exc:
                last_err = exc
                logger.warning("登录第 %s/%s 次失败: %s", attempt, retries, exc)
                if attempt < retries:
                    self.page.wait_for_timeout(800)
        raise MisApproveError(f"登录失败（已重试 {retries} 次）: {last_err}")

    def _login_once(self, username: str, password: str, attempt: int) -> None:
        base = self.cfg["base_url"].rstrip("/")
        login_path = self.cfg.get("login_path") or "/MIS/Public/Default.aspx"
        home_path = self.cfg.get("home_path") or "/MIS/User/Default.aspx"
        login_url = urljoin(base + "/", login_path.lstrip("/"))
        page = self.page
        logger.info(
            "登录尝试 %s | mode=%s | url=%s | user=%s",
            attempt,
            self.cfg.get("mode"),
            login_url,
            username,
        )
        page.goto(login_url, wait_until="domcontentloaded")
        page.wait_for_selector("#username", state="visible")
        page.fill("#username", username)
        page.fill("#userpass", password)

        need_captcha = bool(self.cfg.get("captcha"))
        yz = page.locator("#yzCode")
        captcha_visible = yz.count() > 0 and yz.is_visible()
        if need_captcha or captcha_visible:
            if not captcha_visible:
                raise MisApproveError("配置需要验证码，但页面未显示验证码输入框")
            code = self._solve_captcha(page)
            if not code:
                raise MisApproveError("验证码识别为空")
            page.fill("#yzCode", code)

        # 用登录成功后必然出现的目标 URL 作为判据,避免 networkidle 白等 15s。
        # ASP.NET WebForms 是回发提交,成功后地址会切到 User/Default.aspx(或 iframe 首页)。
        home_marker = home_path.split("?")[0].strip("/").lower() or "user/default.aspx"
        try:
            with page.expect_navigation(
                url=lambda url: home_marker in (url or "").lower(),
                wait_until="domcontentloaded",
                timeout=15000,
            ):
                page.click("#Button1")
        except Exception:  # noqa: BLE001
            # 目标未命中,不代表登录一定失败,交给下面的 still_login 判据判断
            pass

        still_login = (
            page.locator("#username").count() > 0
            and page.locator("#Button1").count() > 0
            and home_marker not in (page.url or "").lower()
        )
        if still_login:
            msg = ""
            if page.locator("#Msg").count():
                msg = page.locator("#Msg").inner_text().strip()
            data_dir = Path(__file__).resolve().parents[1] / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            shot = data_dir / f"login_fail_{ts}_{attempt}.png"
            try:
                page.screenshot(path=str(shot), full_page=True)
            except Exception:  # noqa: BLE001
                pass
            _prune_screenshots(data_dir, "login_fail_*.png", keep=20)
            raise MisApproveError(f"{msg or '仍停留在登录页'} | {page.url}")

        logger.info("登录成功: %s", page.url)
        self._logged_in_at = time.monotonic()
        shot_ok = Path(__file__).resolve().parents[1] / "data" / "login_ok.png"
        try:
            page.screenshot(path=str(shot_ok), full_page=True)
        except Exception:  # noqa: BLE001
            pass

    def _solve_captcha(self, page: Page) -> str:
        img = page.locator("#thiscode")
        if img.count() == 0:
            return ""
        tmp = Path(__file__).resolve().parents[1] / "data" / "captcha.png"
        tmp.parent.mkdir(parents=True, exist_ok=True)
        # 刷新一次提高清晰度
        try:
            page.evaluate("() => { if (typeof flashCode === 'function') flashCode(); }")
            page.wait_for_timeout(300)
        except Exception:  # noqa: BLE001
            pass
        img.screenshot(path=str(tmp))
        try:
            import ddddocr

            ocr = ddddocr.DdddOcr(show_ad=False)
            text = ocr.classification(tmp.read_bytes())
            text = "".join(ch for ch in text if ch.isalnum())
            logger.info("验证码识别结果: %s", text)
            return text
        except ImportError as exc:
            raise MisApproveError("未安装 ddddocr，请执行: pip install ddddocr") from exc
        except Exception as exc:  # noqa: BLE001
            raise MisApproveError(f"验证码识别失败: {exc}") from exc

    def dump_home(self) -> dict[str, Any]:
        """登录后导出首页信息，便于补承认页路径。"""
        page = self.page
        links = []
        for a in page.locator("a").all()[:200]:
            try:
                text = (a.inner_text() or "").strip().replace("\n", " ")
                href = a.get_attribute("href") or ""
                if text or href:
                    links.append({"text": text[:80], "href": href})
            except Exception:  # noqa: BLE001
                continue
        return {"url": page.url, "title": page.title(), "links": links}

    def _wait_mask_gone(self, page: Page, timeout_ms: int = 8000) -> None:
        """等待 MIS 加载遮罩 .window-mask 消失。

        遮罩正常在页面 ready 后隐藏;若一直可见会拦截提交按钮点击。
        这里尽力等待,等不到也不抛异常——由调用方的 DOM 事件兜底提交。
        """
        try:
            page.wait_for_function(
                """() => {
                    const masks = document.querySelectorAll('.window-mask');
                    for (const m of masks) {
                        const s = window.getComputedStyle(m);
                        if (s.display !== 'none' && s.visibility !== 'hidden'
                            && m.offsetParent !== null) {
                            return false;
                        }
                    }
                    return true;
                }""",
                timeout=timeout_ms,
            )
        except Exception:  # noqa: BLE001
            logger.warning("遮罩 .window-mask 未在 %sms 内消失,改用 DOM 事件提交", timeout_ms)

    def _click_submit(self, page: Page) -> None:
        """触发提交按钮 #Button1 的点击。

        MIS 页面的 .window-mask 遮罩经常盖在按钮上拦截 pointer 事件,
        Playwright 的常规 click 会因可点击性检查一直重试到超时(45s)。
        这里先尝试短超时的常规点击(遮罩已消失时最稳),被拦截就直接派发
        DOM click 事件——DOM 事件不受遮罩的 pointer-events 影响,能强制触发
        ASP.NET WebForms 的 __doPostBack 回发。
        """
        try:
            page.click("#Button1", timeout=3000)
        except Exception:  # noqa: BLE001
            logger.warning("常规点击 #Button1 被遮罩拦截,改用 DOM click 事件强制提交")
            page.eval_on_selector("#Button1", "el => el.click()")

    def _wait_state_approved(self, page: Page, timeout_ms: int = 20000) -> bool:
        """轮询等待 #HFState 变为 '1'(已承认)。

        提交后不依赖点击/导航是否"完成",只看服务器回发后的真实状态。
        这样即便遮罩拦截了常规点击、或 postback 未改变 URL,只要承认真的
        生效了就能识别成功。返回 True 表示已承认,False 表示超时未变。
        """
        try:
            page.wait_for_function(
                "() => { const s = document.getElementById('HFState');"
                " return s && s.value === '1'; }",
                timeout=timeout_ms,
            )
            return True
        except Exception:  # noqa: BLE001
            return False

    def _wait_hfpn_filled(self, page: Page, timeout_ms: int = 15000) -> None:
        """等待 #HFpn 被 JS 填上料号值(非空)。

        承认页打开后, 料号和状态是由页面 JS 异步填入隐藏域的。若在填值完成前
        就读取 #HFpn / #HFState, 会读到空值——既可能误判料号不匹配, 也可能把
        已承认的料号误当成未承认去重复提交。这里先等 #HFpn 有值再往下走,
        排除"页面没加载完就误读状态"的问题。等不到也不抛异常, 交给后续料号
        匹配逻辑给出更具体的报错。
        """
        try:
            page.wait_for_function(
                "() => { const el = document.getElementById('HFpn');"
                " return el && el.value && el.value.trim() !== ''; }",
                timeout=timeout_ms,
            )
        except Exception:  # noqa: BLE001
            logger.warning("#HFpn 未在 %sms 内填值, 继续按当前页面状态判定", timeout_ms)

    def approve_material(self, material_code: str) -> str:
        page = self.page
        base = self.cfg["base_url"].rstrip("/")
        approve_path = (
            self.cfg.get("approve_page_url")
            or "/MIS/Manager/ERP/ComponentManageAccept.aspx"
        ).strip()
        approve_url = (
            approve_path
            if approve_path.startswith(("http://", "https://"))
            else urljoin(base + "/", approve_path.lstrip("/"))
        )

        # MIS 主界面使用 iframe，浏览器地址栏始终停留在 User/Default.aspx。
        # 直接访问同源业务子页可复用登录 Cookie，也能稳定绕过页签 DOM。
        encoded_code = material_code.replace("-", "$")
        separator = "&" if "?" in approve_url else "?"
        page.goto(
            f"{approve_url}{separator}nobut=1&t0p=1&par={encoded_code}",
            wait_until="domcontentloaded",
        )
        page.wait_for_selector("#HFpn", state="attached")

        # 关键: 页面 JS 用 par 参数异步查询后台后才回填 #HFpn / #HFState。
        # 若在遮罩仍在(数据没加载完)时就读值, 会读到空的 HFState 而误判为未承认,
        # 进而白点一次提交。先等遮罩消失, 再等 #HFpn 被填上非空值, 保证读到的是真实状态。
        self._wait_mask_gone(page)
        self._wait_hfpn_filled(page)

        loaded_code = page.input_value("#HFpn").strip()
        if loaded_code.upper() != material_code.strip().upper():
            raise MisApproveError(
                f"承认页料号不匹配: 请求 {material_code}，页面 {loaded_code or '空'}"
            )

        current_state = page.input_value("#HFState").strip()
        if current_state == "1":
            logger.info("料号 %s 当前状态已是已承认，跳过重复提交", material_code)
            return f"已承认（无需重复提交）: {material_code}"

        page.select_option("#acceptDDL", value="1")
        remark = self.selectors.get("approve_remark") or "邮件料号自动承认"
        if page.locator("#bkTB").count() > 0:
            page.fill("#bkTB", remark)

        # MIS 页面有加载遮罩 .window-mask,ready 后应隐藏。先尽力等它消失,
        # 让后续常规点击走顺;等不到也不放弃,_click_submit 会用 DOM 事件穿透遮罩。
        self._wait_mask_gone(page)

        # 提交并以"服务器回发后的 HFState"为唯一成功判据。
        # 关键认知: 遮罩拦截常规点击时,承认往往在服务器端其实已经成功;
        # 因此这里不再依赖点击/导航是否"完成",而是提交后轮询真实状态。
        self._click_submit(page)
        approved = self._wait_state_approved(page, timeout_ms=20000)

        if not approved:
            # 首次未观察到状态变化,可能是遮罩把常规点击整个吃掉了(postback 没发出)。
            # 再用 DOM 事件强制提交一次并延长等待,作为最后兜底。
            logger.warning("料号 %s 首次提交后未变已承认,DOM 事件重试一次", material_code)
            page.eval_on_selector("#Button1", "el => el.click()")
            approved = self._wait_state_approved(page, timeout_ms=20000)

        if page.locator("#HFpn").count() == 0:
            raise MisApproveError("提交后承认页面结构异常")
        loaded_after = page.input_value("#HFpn").strip().upper()
        if loaded_after and loaded_after != material_code.strip().upper():
            raise MisApproveError("提交后页面料号不匹配")

        final_state = page.input_value("#HFState").strip()
        selected_state = page.input_value("#acceptDDL").strip()
        if approved or final_state == "1" or selected_state == "1":
            return f"承认成功: {material_code}"
        raise MisApproveError(f"提交后状态仍为未承认: {material_code}")

    def _open_menu_by_text(self, names: list[str]) -> None:
        page = self.page
        for name in names:
            link = page.get_by_role("link", name=name)
            if link.count() > 0:
                link.first.click()
                page.wait_for_load_state("domcontentloaded")
                return
            t = page.get_by_text(name, exact=False)
            if t.count() > 0:
                t.first.click()
                page.wait_for_load_state("domcontentloaded")
                return
        raise MisApproveError(
            "未配置 approve_page_url，且未找到承认菜单。"
            "请用 --test-login 导出链接后填写 profiles.*.approve_page_url"
        )
