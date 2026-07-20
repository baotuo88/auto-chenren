from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from config import build_runtime_cfg, load_config, probe_reachable, resolve_profile  # noqa: E402
from mail_parser import fetch_pending_mails, mark_processed  # noqa: E402
from mis_approve import MisClient, MisApproveError  # noqa: E402


def setup_log(log_file: str | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        p = Path(log_file)
        if not p.is_absolute():
            p = ROOT / p
        p.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(p, encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=handlers,
    )


def run_once(cfg: dict, material_code: str | None = None) -> int:
    logger = logging.getLogger("main")
    mail_cfg = cfg.get("mail") or {}
    processed_file = Path(mail_cfg.get("processed_file") or "data/processed_uids.txt")
    if not processed_file.is_absolute():
        processed_file = ROOT / processed_file

    if material_code:
        jobs = [(None, material_code)]
    else:
        if not mail_cfg.get("enabled"):
            logger.error("未指定 --code，且 mail.enabled=false，无法从邮箱拉取")
            return 0
        mails = fetch_pending_mails(cfg)
        if not mails:
            logger.info("无待承认邮件")
            return 0
        jobs = [(m.uid, m.material_code) for m in mails]
        logger.info("待处理 %s 封: %s", len(jobs), [c for _, c in jobs])

    ok = 0
    with MisClient(cfg) as client:
        client.login()
        for uid, code in jobs:
            try:
                msg = client.approve_material(code)
                logger.info(msg)
                if uid is not None:
                    mark_processed(processed_file, uid)
                ok += 1
            except MisApproveError as exc:
                logger.error("承认失败 %s: %s", code, exc)
            except Exception as exc:  # noqa: BLE001
                logger.exception("异常 %s: %s", code, exc)
    return ok


def cmd_probe(cfg: dict) -> None:
    logger = logging.getLogger("main")
    for name, p in (cfg.get("profiles") or {}).items():
        base = p.get("base_url") or ""
        path = p.get("login_path") or "/MIS/Public/Default.aspx"
        ok = probe_reachable(base, path)
        logger.info("探测 %s | %s%s | %s", name, base, path, "可达" if ok else "不可达")
    resolved, mis = resolve_profile(cfg, cfg.get("deploy_mode"))
    logger.info("当前 deploy_mode=%s => 实际使用 %s | %s", cfg.get("deploy_mode"), resolved, mis.get("base_url"))


def cmd_test_login(cfg: dict) -> int:
    logger = logging.getLogger("main")
    logger.info(
        "测试登录 mode=%s base=%s captcha=%s",
        cfg["mis"].get("mode"),
        cfg["mis"].get("base_url"),
        cfg["mis"].get("captcha"),
    )
    try:
        with MisClient(cfg) as client:
            client.login()
            info = client.dump_home()
            out = ROOT / "data" / "home_links.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
            logger.info("登录成功，页面: %s", info.get("url"))
            logger.info("链接已导出: %s（共 %s 条，可搜「承认」）", out, len(info.get("links") or []))
            keywords = ("承认", "物料", "料号", "Material", "Approve")
            hits = [
                x
                for x in (info.get("links") or [])
                if any(k.lower() in (x.get("text") or "").lower() or k.lower() in (x.get("href") or "").lower() for k in keywords)
            ]
            for h in hits[:30]:
                logger.info("候选菜单: %s => %s", h.get("text"), h.get("href"))
            if not hits:
                logger.info("首页未直接看到「承认」相关链接，请登录后手动复制承认页 URL 填到 config")
        return 0
    except MisApproveError as exc:
        logger.error("登录测试失败: %s", exc)
        return 1


def main() -> None:
    parser = argparse.ArgumentParser(
        description="企微邮件触发 MIS 料号自动承认（内网/外网双模式）"
    )
    parser.add_argument("--config", default=None, help="config.yaml 路径")
    parser.add_argument(
        "--mode",
        choices=["internal", "public", "auto"],
        default=None,
        help="运行模式：internal 内网 / public 外网 / auto 自动探测（覆盖 config.deploy_mode）",
    )
    parser.add_argument("--code", default=None, help="直接指定物料代码，跳过读邮件")
    parser.add_argument("--loop", action="store_true", help="轮询邮件持续运行")
    parser.add_argument("--probe", action="store_true", help="探测内网/外网可达性")
    parser.add_argument("--test-login", action="store_true", help="仅测试登录并导出首页链接")
    args = parser.parse_args()

    raw = load_config(args.config)
    if args.mode:
        raw["deploy_mode"] = args.mode

    setup_log((raw.get("notify") or {}).get("log_file"))
    logger = logging.getLogger("main")

    if args.probe:
        cmd_probe(raw)
        return

    cfg = build_runtime_cfg(raw, raw.get("deploy_mode"))
    logger.info(
        "运行环境: %s | %s | captcha=%s",
        cfg.get("deploy_mode_resolved"),
        cfg["mis"].get("base_url"),
        cfg["mis"].get("captcha"),
    )

    if args.test_login:
        raise SystemExit(cmd_test_login(cfg))

    if args.loop and not args.code:
        interval = int((cfg.get("mail") or {}).get("poll_interval_sec") or 60)
        logger.info("轮询模式，间隔 %ss", interval)
        while True:
            run_once(cfg)
            time.sleep(interval)
    else:
        n = run_once(cfg, material_code=args.code)
        logger.info("完成，成功 %s 条", n)


if __name__ == "__main__":
    main()
