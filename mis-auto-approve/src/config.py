from __future__ import annotations

import os
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from urllib.request import ProxyHandler, build_opener, urlopen

import yaml
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]

# probe_reachable 结果缓存：{(base_url, login_path): (expire_at, ok)}
# 概览页 & 每次任务执行都会触发探测，缓存 30s 避免阻塞 web 请求最多 6-8 秒。
_PROBE_CACHE: dict[tuple[str, str], tuple[float, bool]] = {}
_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_TTL_SEC = 30.0


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    load_dotenv(ROOT / ".env")
    cfg_path = Path(path) if path else ROOT / "config.yaml"
    if not cfg_path.exists():
        example = ROOT / "config.example.yaml"
        raise FileNotFoundError(
            f"缺少 {cfg_path}，请执行: cp {example.name} config.yaml"
        )
    with cfg_path.open("r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}

    cred = cfg.setdefault("credentials", {})
    cred["username"] = os.getenv("MIS_USERNAME", cred.get("username") or "").strip()
    cred["password"] = os.getenv("MIS_PASSWORD", cred.get("password") or "").strip()

    mail = cfg.setdefault("mail", {})
    mail["username"] = os.getenv("MAIL_USERNAME", mail.get("username") or "").strip()
    mail["password"] = os.getenv("MAIL_PASSWORD", mail.get("password") or "").strip()

    if "profiles" not in cfg:
        # 兼容旧版扁平 mis 配置
        old = cfg.get("mis") or {}
        mode = (old.get("mode") or cfg.get("deploy_mode") or "public").lower()
        if mode not in ("internal", "public"):
            mode = "public"
        cfg["deploy_mode"] = mode
        cfg["profiles"] = {
            "internal": {
                "base_url": "http://192.168.9.9",
                "login_path": old.get("login_path") or "/MIS/Public/Default.aspx",
                "home_path": "/MIS/User/Default.aspx",
                "approve_page_url": old.get("approve_page_url") or "",
                "captcha": False,
                "headless": old.get("headless", True),
                "timeout_ms": old.get("timeout_ms", 30000),
                "login_retries": 2,
            },
            "public": {
                "base_url": old.get("base_url") or "http://www.cusmade.xyz:8008",
                "login_path": old.get("login_path") or "/MIS/Public/Default.aspx",
                "home_path": "/MIS/User/Default.aspx",
                "approve_page_url": old.get("approve_page_url") or "",
                "captcha": True,
                "headless": old.get("headless", True),
                "timeout_ms": old.get("timeout_ms", 45000),
                "login_retries": 5,
            },
        }
        if old.get("username") and not cred["username"]:
            cred["username"] = old["username"]
        if old.get("password") and not cred["password"]:
            cred["password"] = old["password"]

    return cfg


def probe_reachable(
    base_url: str,
    login_path: str,
    timeout: float = 3.0,
    use_cache: bool = True,
) -> bool:
    """探测目标 URL 是否可达。

    默认走 30s TTL 缓存,避免概览页/任务执行时重复阻塞。
    传 use_cache=False 可强制刷新。
    """
    key = (base_url or "", login_path or "")
    now = time.monotonic()
    if use_cache:
        with _PROBE_CACHE_LOCK:
            cached = _PROBE_CACHE.get(key)
            if cached and cached[0] > now:
                return cached[1]

    url = urljoin(base_url.rstrip("/") + "/", login_path.lstrip("/"))
    try:
        proxy = os.getenv("MIS_HTTP_PROXY", "").strip()
        opener = build_opener(ProxyHandler({"http": proxy, "https": proxy})) if proxy else None
        response = opener.open(url, timeout=timeout) if opener else urlopen(url, timeout=timeout)
        with response as resp:  # noqa: S310
            ok = 200 <= getattr(resp, "status", 200) < 500
    except Exception:  # noqa: BLE001
        ok = False

    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE[key] = (now + _PROBE_TTL_SEC, ok)
    return ok


def clear_probe_cache() -> None:
    """测试或配置变更后手动清缓存。"""
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.clear()


def resolve_profile(cfg: dict[str, Any], mode: str | None = None) -> tuple[str, dict[str, Any]]:
    """
    返回 (实际模式, mis 运行配置)。
    mode: internal | public | auto | None(读 deploy_mode)
    """
    profiles = cfg.get("profiles") or {}
    if not profiles:
        raise ValueError("config 缺少 profiles.internal / profiles.public")

    chosen = (mode or cfg.get("deploy_mode") or "auto").lower().strip()
    if os.getenv("VPN_REQUIRED", "").lower() in {"1", "true", "yes", "on"}:
        chosen = "internal"
    if chosen in ("external", "extranet", "wan"):
        chosen = "public"
    if chosen in ("intranet", "lan"):
        chosen = "internal"

    if chosen == "auto":
        internal = profiles.get("internal") or {}
        public = profiles.get("public") or {}
        if internal and probe_reachable(
            internal.get("base_url") or "",
            internal.get("login_path") or "/MIS/Public/Default.aspx",
        ):
            chosen = "internal"
        elif public and probe_reachable(
            public.get("base_url") or "",
            public.get("login_path") or "/MIS/Public/Default.aspx",
        ):
            chosen = "public"
        else:
            # 都探测失败时默认外网（开发机常见）
            chosen = "public" if public else "internal"

    if chosen not in profiles:
        raise ValueError(f"未知模式 {chosen}，可选: internal / public / auto")

    profile = deepcopy(profiles[chosen])
    cred = cfg.get("credentials") or {}
    profile["username"] = cred.get("username") or ""
    profile["password"] = cred.get("password") or ""
    profile["mode"] = chosen
    # captcha 默认：外网开、内网关
    if "captcha" not in profile:
        profile["captcha"] = chosen == "public"

    approve = (profile.get("approve_page_url") or "").strip()
    if approve and approve.startswith("/"):
        profile["approve_page_url"] = urljoin(profile["base_url"].rstrip("/") + "/", approve.lstrip("/"))

    return chosen, profile


def build_runtime_cfg(cfg: dict[str, Any], mode: str | None = None) -> dict[str, Any]:
    name, mis = resolve_profile(cfg, mode)
    out = deepcopy(cfg)
    out["deploy_mode_resolved"] = name
    out["mis"] = mis
    return out
