from __future__ import annotations

import json
import os
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from threading import RLock
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from werkzeug.security import check_password_hash, generate_password_hash


class SettingsError(RuntimeError):
    pass


class SettingsStore:
    def __init__(self, path: str | Path, key: str, defaults: dict[str, Any]):
        if not key:
            raise SettingsError("缺少 WEB_CONFIG_KEY")
        try:
            self._fernet = Fernet(key.encode("ascii"))
        except Exception as exc:  # noqa: BLE001
            raise SettingsError("WEB_CONFIG_KEY 必须是有效的 Fernet 密钥") from exc
        self.path = Path(path)
        self.defaults = deepcopy(defaults)
        self._lock = RLock()
        # mtime + size 组合作为缓存 key,避免每个请求都解密 Fernet
        self._cache_stat: tuple[float, int] | None = None
        self._cache_data: dict[str, Any] | None = None

    def initialize(self, admin_password: str) -> None:
        with self._lock:
            if self.path.exists():
                return
            if not admin_password:
                raise SettingsError("首次启动需要 WEB_ADMIN_PASSWORD")
            if len(admin_password) < 10:
                raise SettingsError("管理员密码至少 10 位")
            data = deepcopy(self.defaults)
            data["admin_password_hash"] = generate_password_hash(admin_password)
            self._write(data)

    def load(self) -> dict[str, Any]:
        with self._lock:
            if not self.path.exists():
                raise SettingsError(f"配置存储不存在: {self.path}")
            stat = self.path.stat()
            stat_key = (stat.st_mtime, stat.st_size)
            if self._cache_data is not None and self._cache_stat == stat_key:
                return deepcopy(self._cache_data)
            try:
                decrypted = self._fernet.decrypt(self.path.read_bytes())
                data = json.loads(decrypted.decode("utf-8"))
            except (InvalidToken, ValueError, json.JSONDecodeError) as exc:
                raise SettingsError("配置解密失败，请检查 WEB_CONFIG_KEY") from exc
            self._cache_stat = stat_key
            self._cache_data = deepcopy(data)
            return data

    def save(self, values: dict[str, Any]) -> None:
        with self._lock:
            current = self.load()
            merged = deepcopy(values)
            merged["admin_password_hash"] = current["admin_password_hash"]
            self._write(merged)

    def verify_admin(self, password: str) -> bool:
        password_hash = self.load().get("admin_password_hash") or ""
        return bool(password_hash and check_password_hash(password_hash, password))

    def change_admin_password(self, password: str) -> None:
        if len(password) < 10:
            raise SettingsError("管理员密码至少 10 位")
        with self._lock:
            data = self.load()
            data["admin_password_hash"] = generate_password_hash(password)
            self._write(data)

    def public_view(self) -> dict[str, Any]:
        data = self.load()
        data.pop("admin_password_hash", None)
        credentials = data.setdefault("credentials", {})
        credentials["password_configured"] = bool(credentials.get("password"))
        credentials["password"] = ""
        mail = data.setdefault("mail", {})
        mail["password_configured"] = bool(mail.get("password"))
        mail["password"] = ""
        return data

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        token = self._fernet.encrypt(
            json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        temp = self.path.with_suffix(self.path.suffix + ".tmp")
        temp.write_bytes(token)
        os.replace(temp, self.path)
        # 写完立即失效缓存,下次 load 会重新读盘
        self._cache_stat = None
        self._cache_data = None


def merge_web_settings(
    current: dict[str, Any],
    form: dict[str, str],
    section: str = "all",
) -> dict[str, Any]:
    data = deepcopy(current)
    if section not in {"all", "network", "mis", "mail", "security"}:
        raise SettingsError("未知配置分组")

    if section in {"all", "network"}:
        mode = form.get("deploy_mode", data.get("deploy_mode") or "auto")
        if mode not in {"internal", "public", "auto"}:
            raise SettingsError("部署模式无效")
        data["deploy_mode"] = mode
        for name in ("internal", "public"):
            profile = data.setdefault("profiles", {}).setdefault(name, {})
            base_url = form.get(f"{name}_base_url", "").strip().rstrip("/")
            if not base_url.startswith(("http://", "https://")):
                raise SettingsError(f"{name} 地址必须以 http:// 或 https:// 开头")
            profile["base_url"] = base_url
            profile["captcha"] = form.get(f"{name}_captcha") == "on"
            profile["headless"] = True
            profile.setdefault("login_path", "/MIS/Public/Default.aspx")
            profile.setdefault("home_path", "/MIS/User/Default.aspx")
            profile.setdefault(
                "approve_page_url", "/MIS/Manager/ERP/ComponentManageAccept.aspx"
            )

    if section in {"all", "mis"}:
        credentials = data.setdefault("credentials", {})
        username = form.get("mis_username", "").strip()
        if not username:
            raise SettingsError("MIS 用户名不能为空")
        credentials["username"] = username
        if form.get("mis_password"):
            credentials["password"] = form["mis_password"]

    if section in {"all", "mail"}:
        mail = data.setdefault("mail", {})
        mail["enabled"] = form.get("mail_enabled") == "on"
        mail["imap_host"] = form.get("imap_host", "").strip()
        mail["imap_port"] = _bounded_int(form.get("imap_port"), 1, 65535, "IMAP 端口")
        mail["username"] = form.get("mail_username", "").strip()
        mail["folder"] = form.get("mail_folder", "INBOX").strip() or "INBOX"
        mail["poll_interval_sec"] = _bounded_int(
            form.get("poll_interval_sec"), 15, 3600, "轮询间隔"
        )
        # 单轮最多拉取的最近邮件数: 与 UNSEEN 未读搜索取并集后去重。
        # 值越大越能兜住"已被点开(变已读)且积压较多"的邮件, 代价是每轮多拉几封做判定。
        mail["max_fetch"] = _bounded_int(
            form.get("mail_max_fetch"), 10, 500, "单轮最大拉取数", default=50
        )
        # 邮件起始时间: 空字符串表示不限制, 只收比它更新的邮件
        # 前端用 <input type="datetime-local">, 值形如 "2026-07-21T08:00"(本地时区语义)
        since_raw = (form.get("mail_since") or "").strip()
        if since_raw:
            # 简单校验: 只接受 datetime-local 格式或 ISO 格式
            try:
                datetime.fromisoformat(since_raw)
            except ValueError as exc:
                raise SettingsError("邮件起始时间格式不正确") from exc
            mail["since"] = since_raw
        else:
            mail["since"] = ""
        if form.get("mail_password"):
            mail["password"] = form["mail_password"]
        if mail["enabled"] and not all(
            [mail["imap_host"], mail["username"], mail.get("password")]
        ):
            raise SettingsError("启用邮箱时必须配置 IMAP 地址、账号和密码")

    return data


def _bounded_int(
    value: str | None,
    minimum: int,
    maximum: int,
    label: str,
    default: int | None = None,
) -> int:
    """把表单字符串转成受限整数。

    value 为空(缺失/空串)时: 若提供了 default 则回退到 default, 否则报错。
    这样新增的可选字段(如 max_fetch)在表单未带该字段时不会导致整个保存失败。
    """
    raw = (value or "").strip()
    if not raw and default is not None:
        return default
    try:
        result = int(raw)
    except ValueError as exc:
        raise SettingsError(f"{label}必须是整数") from exc
    if not minimum <= result <= maximum:
        raise SettingsError(f"{label}范围为 {minimum}-{maximum}")
    return result
