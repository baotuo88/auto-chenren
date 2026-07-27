from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from mail_parser import fetch_pending_mails, load_processed
from task_service import TaskService

logger = logging.getLogger(__name__)


class MailWorker:
    def __init__(
        self,
        settings_supplier: Callable[[], dict[str, Any]],
        tasks: TaskService,
        root: Path,
    ):
        self.settings_supplier = settings_supplier
        self.tasks = tasks
        self.root = root
        self.status = "等待启动"
        self.last_error = ""
        # 上次成功完成一轮轮询的 Unix 时间戳(epoch 秒)。前端据此判断是否停摆:
        # 即便 status 显示"正在检查邮箱", 只要该时间超过轮询间隔数倍未更新, 即为卡死。
        self.last_success_ts: float | None = None
        # 上一轮轮询的处理数, 供前端概览显示"上轮: 命中 x / 新投递 y"。
        self.last_fetched = 0
        self.last_submitted = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="mail-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self.status = "邮件轮询已停止"

    def _run(self) -> None:
        while not self._stop.is_set():
            interval = 60
            try:
                cfg = self.settings_supplier()
                mail = cfg.get("mail") or {}
                interval = max(15, int(mail.get("poll_interval_sec") or 60))
                if not mail.get("enabled"):
                    self.status = "邮件轮询已关闭"
                    logger.info("邮件轮询已关闭 (mail.enabled=false)，跳过本轮，%ds 后重试", interval)
                else:
                    self.status = "正在检查邮箱"
                    processed_path = Path(mail.get("processed_file") or "data/processed_uids.txt")
                    if not processed_path.is_absolute():
                        processed_path = self.root / processed_path
                    known = load_processed(processed_path)
                    max_retries = int(mail.get("max_failed_retries") or 3)
                    skip_uids = self.tasks.known_mail_uids(max_retries)
                    fetched = 0
                    submitted = 0
                    skipped = 0
                    for item in fetch_pending_mails(cfg):
                        fetched += 1
                        if str(item.uid) in known or item.uid in skip_uids:
                            skipped += 1
                            continue
                        self.tasks.submit(item.material_code, "mail", item.uid)
                        submitted += 1
                    logger.info(
                        "邮件轮询完成: 命中待处理 %d 封, 去重跳过 %d 封, 新投递 %d 封 (间隔 %ds)",
                        fetched,
                        skipped,
                        submitted,
                        interval,
                    )
                    self.status = "邮件轮询正常"
                    self.last_error = ""
                    self.last_success_ts = time.time()
                    self.last_fetched = fetched
                    self.last_submitted = submitted
            except Exception as exc:  # noqa: BLE001
                logger.exception("邮箱轮询失败")
                self.status = "邮件轮询失败"
                self.last_error = str(exc)[:500]
            self._stop.wait(interval)
