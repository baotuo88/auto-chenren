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

    def _click_submit(self, page: Page) -> str:
        """触发提交按钮 #Button1 的点击。返回实际使用的点击方式(诊断用)。

        MIS 页面的 .window-mask 遮罩经常盖在按钮上拦截 pointer 事件,
        Playwright 的常规 click 会因可点击性检查一直重试到超时(45s)。
        这里先尝试短超时的常规点击(遮罩已消失时最稳),被拦截就直接派发
        DOM click 事件——DOM 事件不受遮罩的 pointer-events 影响,能强制触发
        ASP.NET WebForms 的 __doPostBack 回发。
        """
        try:
            page.click("#Button1", timeout=3000)
            return "click"
        except Exception:  # noqa: BLE001
            logger.warning("常规点击 #Button1 被遮罩拦截,改用 DOM click 事件强制提交")
            try:
                page.eval_on_selector("#Button1", "el => el.click()")
                return "dom-click"
            except Exception:  # noqa: BLE001
                logger.warning("DOM click 也失败, 尝试 __doPostBack('Button1','')")
                try:
                    page.evaluate("() => __doPostBack('Button1','')")
                    return "dopostback"
                except Exception:  # noqa: BLE001
                    return "failed"

    def _wait_state_approved(self, page: Page, timeout_ms: int = 30000) -> bool:
        """轮询等待 #HFState 变为 '1'(已承认)。

        提交后不依赖点击/导航是否"完成",只看服务器回发后的真实状态。
        这样即便遮罩拦截了常规点击、或 postback 未改变 URL,只要承认真的
        生效了就能识别成功。返回 True 表示已承认,False 表示超时未变。

        注意: 承认提交是 ASP.NET 整页 postback,提交后页面会重载,执行上下文
        会被销毁重建。若用单次 page.wait_for_function 长等,重载会让它抛
        "Execution context was destroyed" 而提前返回 False——明明承认成功了却
        被判失败。因此改成"手写轮询": 每次短查一下 #HFState,查询失败(页面正在
        重载)就当作"还没到"继续等,直到读到 '1' 或整体超时。这样能稳稳穿过
        postback 重载,不被中途的上下文销毁打断。
        """
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            try:
                val = (page.input_value("#HFState", timeout=1000) or "").strip()
                if val == "1":
                    return True
            except Exception:  # noqa: BLE001
                # 页面重载中 / 元素暂时不可用, 稍等再查, 不视为失败。
                pass
            page.wait_for_timeout(500)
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

    def _read_state(self, page: Page) -> str:
        """读取 #HFState 当前值(已 strip)。读不到返回空串。"""
        try:
            return (page.input_value("#HFState") or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _stable_state(self, page: Page, settle_ms: int = 1200) -> str:
        """读取 #HFState 的"稳定"值, 规避 JS 异步回填造成的竞态误判。

        承认页初始 HTML 里 #HFState 可能带默认值(疑似默认 '1'), 页面 JS 查完
        后台确认真实状态后才会覆盖它。#HFpn 与 #HFState 的回填时机不一定同步,
        若在 #HFpn 一有值就抢读 #HFState, 可能读到尚未被纠正的默认值, 把未承认
        的料号误判成"已承认"而跳过提交。

        这里连读两次、中间等 settle_ms: 只有两次读数一致才认为状态已稳定并返回;
        若两次不一致, 说明 JS 仍在回填, 返回后一次(更接近真实)的值。宁可多等一下,
        也不在状态漂移期内下判断。
        """
        first = self._read_state(page)
        page.wait_for_timeout(settle_ms)
        second = self._read_state(page)
        if first != second:
            logger.info(
                "#HFState 读数在 %sms 内发生变化: %r -> %r, 采用后值",
                settle_ms,
                first,
                second,
            )
        return second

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

        # 关键: 用"稳定读数"判断是否已承认, 规避 #HFState 异步回填的竞态。
        # 之前直接读一次 #HFState, 在服务器慢时会读到尚未被 JS 纠正的默认值,
        # 把未承认料号误判为"已承认（无需重复提交）"而跳过真正的提交。
        raw_state = self._read_state(page)
        current_state = self._stable_state(page)
        try:
            accept_ddl = page.input_value("#acceptDDL")
        except Exception:  # noqa: BLE001
            accept_ddl = "?"
        # 诊断日志: 打印进捷径判断时的原始/稳定状态与下拉框值。
        # 放一个"确定未承认"的料号跑一遍, 即可证实 #HFState 的默认语义。
        logger.info(
            "承认页状态诊断 料号=%s HFpn=%s HFState(raw=%r stable=%r) acceptDDL=%r",
            material_code,
            loaded_code,
            raw_state,
            current_state,
            accept_ddl,
        )
        if current_state == "1":
            logger.info("料号 %s 当前状态已是已承认，跳过重复提交", material_code)
            return f"已承认（无需重复提交）: {material_code}"

        page.select_option("#acceptDDL", value="1")
        # 备注留空: 业务上不需要写说明文字。

        # MIS 页面有加载遮罩 .window-mask,ready 后应隐藏。先尽力等它消失,
        # 让后续常规点击走顺;等不到也不放弃,_click_submit 会用 DOM 事件穿透遮罩。
        self._wait_mask_gone(page)

        # 关键: 提交只点一次, 之后只轮询服务器真实状态!
        # 承认提交是 ASP.NET 整页 postback。之前的写法依赖 expect_navigation +
        # 提交后一次性读 #HFState 判定成败——MIS 服务器慢时, postback 已在服务端
        # 生效(承认成功), 但客户端等不到干净的导航/回填, 就抛错判失败, 触发上层
        # 重登重试; 重试再打开承认页读到 HFState=1, 显示"已承认（无需重复提交）"。
        # 结果是: 明明第一次就成功了, 却白白多一次重登+重试, 日志里像"假失败"。
        #
        # 改法: 提交只点一次, 然后用 _wait_state_approved 轮询 #HFState 直到变 '1'。
        # 这只看服务器回发后的真实状态, 不依赖导航是否"干净完成", 只要承认真的
        # 生效就能在超时窗口内识别成功。仍然只点一次, 不会重复承认。
        click_method = self._click_submit(page)

        # 轮询等待服务器把状态改成已承认(30s 窗口, 兼容 MIS 慢)。
        # 期间页面可能整页重载, wait_for_function 在导航后会自动重新求值, 无碍。
        approved = self._wait_state_approved(page, timeout_ms=30000)

        # 诊断: 轮询结束后打印页面真实情况, 看清第一次提交后页面到底变成了什么。
        # (URL 是否跳转、#HFState 元素是否还在、原始值多少、点击方式)。
        try:
            diag_url = page.url
        except Exception:  # noqa: BLE001
            diag_url = "?"
        try:
            hfstate_count = page.locator("#HFState").count()
        except Exception:  # noqa: BLE001
            hfstate_count = -1
        diag_state = self._read_state(page)
        logger.info(
            "提交后诊断 料号=%s 点击方式=%s approved=%s URL=%s "
            "#HFState存在=%s 当前值=%r",
            material_code,
            click_method,
            approved,
            diag_url,
            hfstate_count,
            diag_state,
        )

        # 页面稳定后再做一次料号一致性校验, 避免极端情况下页面漂到别的料号。
        self._wait_mask_gone(page)
        self._wait_hfpn_filled(page)
        if page.locator("#HFpn").count() > 0:
            loaded_after = page.input_value("#HFpn").strip().upper()
            if loaded_after and loaded_after != material_code.strip().upper():
                raise MisApproveError("提交后页面料号不匹配")

        # 以轮询结果为准; 若轮询超时, 再兜底读一次当前稳定状态(可能刚好回填完)。
        if approved or self._stable_state(page) == "1":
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
