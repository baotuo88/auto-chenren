from __future__ import annotations

import atexit
import math
import os
import re
import secrets
from datetime import timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from config import load_config, probe_reachable, resolve_profile
from mail_worker import MailWorker
from settings_store import SettingsError, SettingsStore, merge_web_settings
from task_service import TaskService


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
CONFIG_PATH = os.getenv("CONFIG_PATH", str(ROOT / "config.yaml"))
SETTINGS_PATH = os.getenv("WEB_SETTINGS_PATH", str(DATA / "settings.enc"))


def _humanize_ago(ts: float | None) -> str:
    """把上次成功轮询的时间戳转成 '3 分钟前' 这类人话; 从未成功过则返回 '尚无成功记录'。"""
    if not ts:
        return "尚无成功记录"
    import time

    delta = int(time.time() - ts)
    if delta < 60:
        return f"{delta} 秒前"
    if delta < 3600:
        return f"{delta // 60} 分钟前"
    if delta < 86400:
        return f"{delta // 3600} 小时前"
    return f"{delta // 86400} 天前"


def _is_stalled(ts: float | None, poll_interval_sec: Any) -> bool:
    """判断轮询是否停摆: 距上次成功超过 (轮询间隔 x 4, 且至少 300 秒) 即视为异常。

    用倍数而非固定阈值, 是为了兼容不同轮询间隔的配置; 从未成功过(ts 为空)时不算停摆,
    避免刚启动尚未跑完第一轮就误报。
    """
    if not ts:
        return False
    import time

    try:
        interval = int(poll_interval_sec or 60)
    except (TypeError, ValueError):
        interval = 60
    threshold = max(interval * 4, 300)
    return (time.time() - ts) > threshold


def create_app(test_config: dict[str, Any] | None = None) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(ROOT / "templates"),
        static_folder=str(ROOT / "static"),
    )
    app.config.update(
        SECRET_KEY=os.getenv("WEB_SESSION_SECRET", ""),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.getenv("WEB_COOKIE_SECURE", "false").lower() == "true",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        MAX_CONTENT_LENGTH=64 * 1024,
    )
    if test_config:
        app.config.update(test_config)
    if not app.config["SECRET_KEY"]:
        raise RuntimeError("缺少 WEB_SESSION_SECRET")

    defaults = load_config(app.config.get("CONFIG_PATH", CONFIG_PATH))
    if app.config.get("DEPLOY_MODE"):
        defaults["deploy_mode"] = app.config["DEPLOY_MODE"]
    elif os.getenv("DEPLOY_MODE"):
        defaults["deploy_mode"] = os.getenv("DEPLOY_MODE")
    store = SettingsStore(
        app.config.get("SETTINGS_PATH", SETTINGS_PATH),
        app.config.get("CONFIG_KEY", os.getenv("WEB_CONFIG_KEY", "")),
        defaults,
    )
    store.initialize(
        app.config.get("ADMIN_PASSWORD", os.getenv("WEB_ADMIN_PASSWORD", ""))
    )

    tasks = TaskService(
        app.config.get("TASK_DB_PATH", DATA / "tasks.db"), store.load, ROOT
    )
    mail_worker = MailWorker(store.load, tasks, ROOT)
    if not app.config.get("TESTING"):
        # 多 worker 时只在 index=0 启动后台线程,避免多个 MailWorker 抢同一 IMAP 账号。
        # gunicorn 未设置 WEB_WORKER_INDEX 时默认启动(单 worker 场景兼容)。
        worker_index = os.getenv("WEB_WORKER_INDEX")
        if worker_index in (None, "", "0"):
            # tasks.start() 内部会先把上次遗留的 running/queued 复原成 failed
            tasks.start()
            mail_worker.start()

            def _graceful_shutdown() -> None:
                mail_worker.stop(timeout=3.0)
                tasks.stop(timeout=8.0)

            atexit.register(_graceful_shutdown)

    app.extensions["settings_store"] = store
    app.extensions["task_service"] = tasks
    app.extensions["mail_worker"] = mail_worker

    @app.before_request
    def ensure_csrf() -> None:
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
            if not token or not secrets.compare_digest(token, session["csrf_token"]):
                abort(400, "CSRF 校验失败")

    @app.context_processor
    def template_context() -> dict[str, Any]:
        return {"csrf_token": session.get("csrf_token", "")}

    def _status_context() -> dict[str, Any]:
        settings = store.public_view()
        resolved, profile = resolve_profile(store.load(), settings.get("deploy_mode"))
        reachable = probe_reachable(
            profile.get("base_url", ""),
            profile.get("login_path") or "/MIS/Public/Default.aspx",
            timeout=2,
        )
        return {
            "settings": settings,
            "tasks": tasks.recent(),
            "resolved_mode": resolved,
            "resolved_base_url": profile.get("base_url") or "",
            "mis_reachable": reachable,
            "mail_status": mail_worker.status,
            "mail_error": mail_worker.last_error,
            "mail_last_success": _humanize_ago(mail_worker.last_success_ts),
            "mail_stalled": _is_stalled(
                mail_worker.last_success_ts,
                (store.load().get("mail") or {}).get("poll_interval_sec"),
            ),
            "mail_last_fetched": mail_worker.last_fetched,
            "mail_last_submitted": mail_worker.last_submitted,
        }

    @app.get("/login")
    def login_page():
        if session.get("authenticated"):
            return redirect(url_for("overview"))
        return render_template("login.html")

    @app.post("/login")
    def login_submit():
        password = request.form.get("password", "")
        if store.verify_admin(password):
            session.clear()
            session["authenticated"] = True
            session["csrf_token"] = secrets.token_urlsafe(32)
            session.permanent = True
            return redirect(url_for("overview"))
        flash("管理密码错误", "error")
        return render_template("login.html"), 401

    @app.post("/logout")
    @_login_required
    def logout():
        session.clear()
        return redirect(url_for("login_page"))

    @app.get("/")
    @_login_required
    def overview():
        ctx = _status_context()
        return render_template("overview.html", active_nav="overview", **ctx)

    @app.get("/approve")
    @_login_required
    def approve_page():
        return render_template("approve.html", active_nav="approve")

    def _read_filters():
        """从查询参数读取筛选 + 分页条件, 供 /history 与 /api/tasks 共用。"""
        status = request.args.get("status", "all")
        source = request.args.get("source", "all")
        keyword = request.args.get("q", "").strip()
        date_from = request.args.get("date_from", "").strip()
        date_to = request.args.get("date_to", "").strip()
        try:
            page = max(1, int(request.args.get("page", 1)))
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = int(request.args.get("page_size", 20))
        except (TypeError, ValueError):
            page_size = 20
        if page_size not in (20, 50, 100):
            page_size = 20
        return status, source, keyword, date_from, date_to, page, page_size

    def _paged_result():
        """按当前筛选返回 (记录列表, 统计, 分页信息)。"""
        status, source, keyword, date_from, date_to, page, page_size = _read_filters()
        total = tasks.count(
            status=status,
            source=source,
            keyword=keyword,
            date_from=date_from or None,
            date_to=date_to or None,
        )
        total_pages = max(1, math.ceil(total / page_size)) if total else 1
        page = min(page, total_pages)
        rows = tasks.search(
            status=status,
            source=source,
            keyword=keyword,
            date_from=date_from or None,
            date_to=date_to or None,
            page=page,
            page_size=page_size,
        )
        stats = tasks.stats(date_from=date_from or None, date_to=date_to or None)
        pagination = {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
            "has_prev": page > 1,
            "has_next": page < total_pages,
            "start": (page - 1) * page_size + 1 if total else 0,
            "end": min(page * page_size, total),
        }
        return rows, stats, pagination, (status, source, keyword, date_from, date_to)

    @app.get("/history")
    @_login_required
    def history_page():
        rows, stats, pagination, filters = _paged_result()
        status, source, keyword, date_from, date_to = filters
        return render_template(
            "history.html",
            active_nav="history",
            tasks=rows,
            stats=stats,
            pagination=pagination,
            filter_status=status,
            filter_source=source,
            filter_keyword=keyword,
            filter_date_from=date_from,
            filter_date_to=date_to,
        )

    SETTINGS_SECTIONS = {
        "network": {
            "title": "网络路由",
            "desc": "配置部署模式、内网/外网 MIS 地址与验证码开关。",
            "index": "04A / NETWORK",
        },
        "mis": {
            "title": "MIS 账号",
            "desc": "配置 AD 登录账号。密码留空将保留已加密保存的值。",
            "index": "04B / MIS",
        },
        "mail": {
            "title": "企业邮箱",
            "desc": "配置 IMAP 与邮件自动承认轮询。",
            "index": "04C / MAIL",
        },
        "security": {
            "title": "控制台安全",
            "desc": "修改 Web 管理密码。",
            "index": "04D / SECURITY",
        },
    }

    def _render_settings(section: str):
        meta = SETTINGS_SECTIONS[section]
        return render_template(
            "settings.html",
            active_nav="settings",
            settings_section=section,
            section_title=meta["title"],
            section_desc=meta["desc"],
            section_index=meta["index"],
            settings=store.public_view(),
        )

    @app.get("/settings")
    @_login_required
    def settings_page():
        return redirect(url_for("settings_section", section="network"))

    @app.get("/settings/<section>")
    @_login_required
    def settings_section(section: str):
        if section not in SETTINGS_SECTIONS:
            abort(404)
        return _render_settings(section)

    @app.post("/settings/<section>")
    @_login_required
    def save_settings_section(section: str):
        if section not in SETTINGS_SECTIONS:
            abort(404)
        try:
            if section == "security":
                new_admin_password = request.form.get("new_admin_password", "")
                if not new_admin_password:
                    raise SettingsError("请输入新的管理密码")
                store.change_admin_password(new_admin_password)
                flash("管理密码已更新", "success")
            else:
                updated = merge_web_settings(
                    store.load(), request.form.to_dict(), section=section
                )
                store.save(updated)
                flash(f"{SETTINGS_SECTIONS[section]['title']}已保存", "success")
        except SettingsError as exc:
            flash(str(exc), "error")
        return redirect(url_for("settings_section", section=section))

    @app.post("/tasks")
    @_login_required
    def create_task():
        material_code = request.form.get("material_code", "").strip().upper()
        confirmed_code = request.form.get("confirmed_code", "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9]+(?:-[A-Z0-9]+)+", material_code):
            return jsonify({"ok": False, "error": "料号格式无效"}), 400
        if confirmed_code != material_code:
            return jsonify({"ok": False, "error": "二次确认料号不一致"}), 400
        task_id = tasks.submit(material_code, "web")
        return jsonify({"ok": True, "task_id": task_id}), 202

    @app.get("/api/tasks/<task_id>")
    @_login_required
    def task_detail(task_id: str):
        task = tasks.get(task_id)
        if not task:
            return jsonify({"ok": False, "error": "任务不存在"}), 404
        return jsonify({"ok": True, "task": task})

    @app.get("/api/tasks")
    @_login_required
    def task_list():
        rows, stats, pagination, _ = _paged_result()
        return jsonify(
            {
                "ok": True,
                "tasks": rows,
                "stats": stats,
                "pagination": pagination,
            }
        )

    @app.get("/healthz")
    def healthz():
        return jsonify({"status": "ok"})

    return app


def _login_required(view: Callable):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("authenticated"):
            return redirect(url_for("login_page"))
        return view(*args, **kwargs)

    return wrapped
