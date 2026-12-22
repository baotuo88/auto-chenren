from __future__ import annotations

import logging
import os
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
        context_options: dict[str, Any] = {"ignore_https_errors": True}
        proxy_server = os.getenv("MIS_HTTP_PROXY", "").strip()
        if proxy_server:
            context_options["proxy"] = {"server": proxy_server}
        self._context = self._browser.new_context(**context_options)
        self._page = self._context.new_page()
        self._page.set_default_timeout(int(self.cfg.get("timeout_ms", 30000)))
        # 原生弹窗兜底: 万一某些操作触发浏览器原生 alert/confirm(会阻塞后续
        # page.goto / 点击), 这里统一自动 accept, 避免脚本卡死。MIS 的"操作成功"
        # 提示是页面内自定义 div 弹窗, 不走这里; 此 handler 只兜底原生 alert。
        self._page.on("dialog", lambda d: self._auto_accept_dialog(d))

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

    def _auto_accept_dialog(self, dialog) -> None:
        """自动接受浏览器原生弹窗(alert/confirm/beforeunload)。

        原生弹窗会阻塞后续所有页面操作(page.goto/点击都会挂起), 必须处理掉。
        承认流程里我们总是要"确定/接受", 所以统一 accept。记一条日志便于观察
        到底有没有原生弹窗触发。
        """
        try:
            logger.debug("自动接受原生弹窗 type=%s text=%r", dialog.type, dialog.message)
            dialog.accept()
        except Exception:  # noqa: BLE001
            try:
                dialog.dismiss()
            except Exception:  # noqa: BLE001
                pass

    def _confirm_success_popup(self, page: Page) -> bool:
        """尝试点击 MIS "操作成功" 页面内自定义弹窗的"确定"按钮(原生交互路径)。

        手动操作时, 提交后会弹出一个页面内 div 弹窗(非浏览器原生 alert), 点"确定"
        后回到表格、料号显示为已承认。这里模拟这一步: 找到弹窗上文案为"确定"的
        按钮/元素并点击。找不到或点不到都不报错——因为承认在点"提交"时其实已经
        写库, 这一步只是走通原生交互、让页面状态自然刷新, 真正的成败判定仍以后续
        "重载承认页读 HFState" 为准。返回是否点到了确定按钮(诊断用)。
        """
        # 常见的"确定"按钮形态: input[value=确定] / button / a / span, 覆盖多种写法。
        selectors = [
            "input[type='button'][value='确定']",
            "input[type='submit'][value='确定']",
            "button:has-text('确定')",
            "a:has-text('确定')",
            "span:has-text('确定')",
            "div.ui-dialog-buttonset button",
        ]
        for sel in selectors:
            try:
                loc = page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    loc.first.click(timeout=2000)
                    logger.debug("已点击操作成功弹窗的确定按钮 selector=%s", sel)
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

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
            logger.debug(
                "#HFState 读数在 %sms 内发生变化: %r -> %r, 采用后值",
                settle_ms,
                first,
                second,
            )
        return second

    def _open_approve_page(self, material_code: str) -> tuple[str, str]:
        """打开承认页, 等待 JS 回填, 返回 (页面料号, 稳定状态)。

        关键: 这个 MIS 的承认是"异步生效"——点提交后, 后台会把料号承认掉,
        但当前页面的 #HFState 隐藏域不会被刷新, 会一直停在本次加载时查到的值。
        因此判断真实结果的唯一可靠方式, 就是"重新打开承认页", 让页面 JS 再查
        一次后台。首次检查和提交后确认都复用这个方法。
        """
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
        encoded_code = material_code.replace("-", "$")
        separator = "&" if "?" in approve_url else "?"
        page.goto(
            f"{approve_url}{separator}nobut=1&t0p=1&par={encoded_code}",
            wait_until="domcontentloaded",
        )
        page.wait_for_selector("#HFpn", state="attached")
        # 页面 JS 用 par 参数异步查询后台后才回填 #HFpn / #HFState。
        # 先等遮罩消失、再等 #HFpn 有值, 保证读到的是后台查回来的真实状态。
        self._wait_mask_gone(page)
        self._wait_hfpn_filled(page)
        loaded_code = page.input_value("#HFpn").strip()
        state = self._stable_state(page)
        return loaded_code, state

    def approve_material(self, material_code: str) -> str:
        page = self.page
        want = material_code.strip().upper()

        # 打开承认页, 读取后台查回来的真实状态(方法内已等待 JS 回填)。
        loaded_code, current_state = self._open_approve_page(material_code)
        if loaded_code.upper() != want:
            raise MisApproveError(
                f"承认页料号不匹配: 请求 {material_code}，页面 {loaded_code or '空'}"
            )
        try:
            accept_ddl = page.input_value("#acceptDDL")
        except Exception:  # noqa: BLE001
            accept_ddl = "?"
        logger.debug(
            "承认页状态诊断 料号=%s HFpn=%s HFState(stable=%r) acceptDDL=%r",
            material_code,
            loaded_code,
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

        # 关键: 提交只点一次!
        # 这个 MIS 的承认是"异步生效": 点提交后后台会把料号承认掉, 但当前页面的
        # #HFState 隐藏域不会被刷新, 会一直停在本次加载时查到的旧值('0')。之前
        # 盯着当前页轮询 #HFState 变 '1', 永远等不到, 白等超时后判失败 → 上层
        # 重登重试 → 重试重新打开页面才读到 '1' 显示"已承认"。这就是"假失败+
        # 已承认"的真正原因(实际第一次就承认成功了)。
        #
        # 正确做法: 提交一次后, 用 _open_approve_page 重新打开承认页, 让页面 JS
        # 再查一次后台——只有重载才能读到真实的最新状态。若重载后读到 '1' 即成功。
        self._click_submit(page)

        # 双保险之"原生路径": 手动操作时提交后会弹出页面内"操作成功"弹窗, 点"确定"
        # 才回到表格并刷新状态。这里先尽力走这条原生交互路径(点确定), 让 MIS 按它
        # 自己的流程收尾。点不到也无妨——承认在点"提交"时已写库, 真正判定以下面的
        # "重载承认页读 HFState" 为准。原生浏览器 alert 则由 open() 里注册的
        # _auto_accept_dialog 兜底自动接受, 避免阻塞后续 goto。
        try:
            page.wait_for_timeout(800)
            clicked = self._confirm_success_popup(page)
            logger.debug("提交后确定弹窗点击结果=%s 料号=%s", clicked, material_code)
        except Exception as exc:  # noqa: BLE001
            logger.warning("处理操作成功弹窗时异常(忽略): %s", exc)

        # 给后台一点时间处理异步承认, 再重载确认(最多重试几次, 兼容 MIS 慢)。
        deadline = time.monotonic() + 30.0
        attempt = 0
        while True:
            attempt += 1
            page.wait_for_timeout(1500)
            try:
                reloaded_code, state_after = self._open_approve_page(material_code)
            except Exception as exc:  # noqa: BLE001
                logger.warning("提交后重载承认页失败(第%s次): %s", attempt, exc)
                reloaded_code, state_after = "", ""
            logger.debug(
                "提交后确认 料号=%s 第%s次重载 HFpn=%s HFState=%r",
                material_code,
                attempt,
                reloaded_code,
                state_after,
            )
            if reloaded_code and reloaded_code.upper() != want:
                raise MisApproveError("提交后重载页面料号不匹配")
            if state_after == "1":
                return f"承认成功: {material_code}"
            if time.monotonic() >= deadline:
                break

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
