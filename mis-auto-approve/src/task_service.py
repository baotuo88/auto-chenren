from __future__ import annotations

import logging
import queue
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from config import build_runtime_cfg
from mail_parser import mark_processed
from mis_approve import MisApproveError, MisClient

logger = logging.getLogger(__name__)

# 会话空闲这么久后主动登出并回收浏览器,避免长时间挂着占资源或被服务端踢下线
SESSION_IDLE_TIMEOUT_SEC = 15 * 60
# 单会话最长复用时间(登录后计时),到期强制重新登录,防止 Cookie 悄悄失效
SESSION_MAX_AGE_SEC = 30 * 60
# 历史成功料号去重窗口(小时): 该窗口内同料号已 success 则直接跳过,不再开浏览器。
# 可通过 mail.duplicate_skip_hours 覆盖; 设为 0 关闭历史去重。
DEFAULT_DUPLICATE_SKIP_HOURS = 24
# 历史任务保留天数: 启动时清理超过该天数的旧任务记录, 防止 tasks 表无限增长。
# 可通过环境变量 TASK_RETENTION_DAYS 覆盖; 设为 0 关闭清理(永久保留)。
DEFAULT_TASK_RETENTION_DAYS = 90


class TaskService:
    def __init__(
        self,
        db_path: str | Path,
        settings_supplier: Callable[[], dict[str, Any]],
        root: Path,
    ):
        self.db_path = Path(db_path)
        self.settings_supplier = settings_supplier
        self.root = root
        self._queue: queue.Queue[str] = queue.Queue()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        # 复用的 Playwright 会话;仅在 worker 线程内读写,避免跨线程
        self._client: MisClient | None = None
        self._client_last_used: float = 0.0
        self._init_db()

    def start(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        self._stop.clear()
        # queued 任务还没开始外部操作,进程重启后可安全恢复到内存队列。
        # running 任务可能已向 MIS 提交,保持 failed 并要求核查,避免自动重复承认。
        pending_ids = self._recover_orphaned_running()
        # 启动时清理过期历史任务, 防止 tasks 表无限增长
        self._cleanup_old_tasks()
        self._queue = queue.Queue()
        self._worker = threading.Thread(target=self._run, name="approval-worker", daemon=True)
        self._worker.start()
        for task_id in pending_ids:
            self._queue.put(task_id)

    def stop(self, timeout: float = 10.0) -> None:
        """通知 worker 退出;正在跑的 Playwright 任务无法中断,但会等它自然结束。"""
        self._stop.set()
        if self._worker and self._worker.is_alive():
            self._worker.join(timeout=timeout)

    def _recover_orphaned_running(self) -> list[str]:
        with self._connect() as conn:
            queued = conn.execute(
                "SELECT id FROM tasks WHERE status = 'queued' ORDER BY created_at, id"
            ).fetchall()
            conn.execute(
                "UPDATE tasks SET status = 'failed', message = ?, updated_at = ? "
                "WHERE status = 'running'",
                ("进程重启,任务被中断", _now()),
            )
        return [str(row["id"]) for row in queued]

    def _retention_days(self) -> int:
        """读取历史任务保留天数配置。异常/未配置时返回默认值; <=0 表示不清理。"""
        try:
            raw = self.settings_supplier() or {}
            val = (raw.get("mail") or {}).get("task_retention_days")
            if val is None:
                return DEFAULT_TASK_RETENTION_DAYS
            return int(val)
        except Exception:  # noqa: BLE001
            return DEFAULT_TASK_RETENTION_DAYS

    def _cleanup_old_tasks(self) -> int:
        """删除超过保留期的历史任务, 防止 tasks 表无限增长。

        保留期由 mail.task_retention_days 配置(默认 90 天); <=0 时跳过清理。
        只按 created_at 判断, 不区分状态——过期记录不再有查询/去重价值。
        返回删除的行数(便于日志观察)。
        """
        days = self._retention_days()
        if days <= 0:
            return 0
        cutoff = (
            datetime.now().astimezone() - timedelta(days=days)
        ).isoformat(timespec="seconds")
        try:
            with self._connect() as conn:
                cur = conn.execute(
                    "DELETE FROM tasks WHERE created_at < ?", (cutoff,)
                )
                deleted = cur.rowcount or 0
            if deleted > 0:
                logger.info("清理 %s 天前的历史任务 %s 条", days, deleted)
            return deleted
        except Exception:  # noqa: BLE001
            logger.exception("清理历史任务失败")
            return 0

    def submit(self, material_code: str, source: str, mail_uid: int | None = None) -> str:
        task_id = uuid.uuid4().hex
        now = _now()
        skip_hours = self._duplicate_skip_hours()
        with self._connect() as conn:
            # 1) 同料号去重: 若已有 queued/running 的同料号任务, 直接落成一条 skipped 记录标注为重复,
            #    既不占用 Playwright 也保留邮件追溯痕迹, mail_uid 也会被 known_mail_uids 记住避免下次再拉。
            #    状态用 skipped 而非 success, 避免重复料号被计入"成功"统计导致数字虚高。
            row = conn.execute(
                "SELECT id FROM tasks WHERE material_code = ? AND status IN ('queued', 'running') "
                "ORDER BY created_at DESC LIMIT 1",
                (material_code,),
            ).fetchone()
            if row is not None:
                conn.execute(
                    "INSERT INTO tasks (id, material_code, source, mail_uid, status, message, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'skipped', ?, ?, ?)",
                    (
                        task_id,
                        material_code,
                        source,
                        mail_uid,
                        f"跳过重复料号(已存在处理中任务 {row['id'][:8]})",
                        now,
                        now,
                    ),
                )
                return task_id

            # 2) 历史成功去重: 过去 skip_hours 小时内已 success 则跳过,不再打开浏览器。
            #    去重依据仍然只看真实的 success (真实承认成功 / MIS 返回"无需重复提交"),
            #    命中后落一条 skipped 记录 (而非 success), 避免重复计入成功统计。
            if skip_hours > 0:
                cutoff = (
                    datetime.now().astimezone() - timedelta(hours=skip_hours)
                ).isoformat(timespec="seconds")
                hist = conn.execute(
                    "SELECT id, created_at FROM tasks "
                    "WHERE material_code = ? AND status = 'success' AND created_at >= ? "
                    "ORDER BY created_at DESC LIMIT 1",
                    (material_code, cutoff),
                ).fetchone()
                if hist is not None:
                    conn.execute(
                        "INSERT INTO tasks (id, material_code, source, mail_uid, status, message, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, 'skipped', ?, ?, ?)",
                        (
                            task_id,
                            material_code,
                            source,
                            mail_uid,
                            f"跳过重复料号({skip_hours}h 内已承认过, 参考 {hist['id'][:8]})",
                            now,
                            now,
                        ),
                    )
                    return task_id

            conn.execute(
                "INSERT INTO tasks (id, material_code, source, mail_uid, status, message, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'queued', '等待执行', ?, ?)",
                (task_id, material_code, source, mail_uid, now, now),
            )
        self._queue.put(task_id)
        return task_id

    def _duplicate_skip_hours(self) -> int:
        """读取"历史成功料号去重窗口"配置(小时)。异常/未配置时返回默认值。"""
        try:
            raw = self.settings_supplier() or {}
            val = (raw.get("mail") or {}).get("duplicate_skip_hours")
            if val is None:
                return DEFAULT_DUPLICATE_SKIP_HOURS
            return max(0, int(val))
        except Exception:  # noqa: BLE001
            return DEFAULT_DUPLICATE_SKIP_HOURS

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def search(
        self,
        status: str | None = None,
        source: str | None = None,
        keyword: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> list[dict[str, Any]]:
        """按条件筛选任务记录(分页), 供任务记录页的日志检索用。

        status: queued/running/success/failed/skipped, None 或 'all' 表示不限。
        source: web/mail, None 或 'all' 表示不限。
        keyword: 料号模糊匹配(不区分大小写)。
        date_from/date_to: 按本地日期(YYYY-MM-DD)过滤 created_at, 含首尾两端; 任一端留空表示不限。
        page: 页码(从 1 开始); page_size: 每页条数。
        """
        page = max(1, int(page))
        page_size = max(1, min(int(page_size), 200))
        clauses, params = self._filter_clauses(
            status, source, keyword, date_from, date_to
        )
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([page_size, (page - 1) * page_size])
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM tasks {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def count(
        self,
        status: str | None = None,
        source: str | None = None,
        keyword: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> int:
        """与 search() 同口径的命中总条数, 供分页计算总页数。"""
        clauses, params = self._filter_clauses(
            status, source, keyword, date_from, date_to
        )
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM tasks {where}", params
            ).fetchone()
        return int(row["cnt"]) if row else 0

    @staticmethod
    def _filter_clauses(
        status: str | None,
        source: str | None,
        keyword: str | None,
        date_from: str | None,
        date_to: str | None,
    ) -> tuple[list[str], list[Any]]:
        """构造 search/stats 共用的 WHERE 子句与参数, 保证两者过滤口径完全一致。

        日期用 substr(created_at,1,10) 比较: created_at 是本地时区 ISO 串,
        前 10 位即 YYYY-MM-DD, 字典序与日期序一致, 可直接做 >=/<= 范围比较。
        """
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if source and source != "all":
            clauses.append("source = ?")
            params.append(source)
        if keyword:
            clauses.append("UPPER(material_code) LIKE ?")
            params.append(f"%{keyword.strip().upper()}%")
        if date_from:
            clauses.append("substr(created_at, 1, 10) >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("substr(created_at, 1, 10) <= ?")
            params.append(date_to)
        return clauses, params

    def stats(
        self,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, int]:
        """按状态统计任务数量, 供任务记录页顶部汇总卡片。

        date_from/date_to: 与 search() 同口径的日期范围, 卡片数字跟随日期筛选变化。
        today_success 例外: 始终统计今天(本地日期)承认成功的料号数量, 不受日期范围影响。
        """
        clauses, params = self._filter_clauses(None, None, None, date_from, date_to)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT status, COUNT(*) AS cnt FROM tasks {where} GROUP BY status",
                params,
            ).fetchall()
            by_status = {row["status"]: int(row["cnt"]) for row in rows}
            today = datetime.now().astimezone().date().isoformat()
            today_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM tasks "
                "WHERE status = 'success' AND substr(created_at, 1, 10) = ?",
                (today,),
            ).fetchone()
        total = sum(by_status.values())
        return {
            "total": total,
            "queued": by_status.get("queued", 0),
            "running": by_status.get("running", 0),
            "success": by_status.get("success", 0),
            "failed": by_status.get("failed", 0),
            "skipped": by_status.get("skipped", 0),
            "today_success": int(today_row["cnt"]) if today_row else 0,
        }

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None

    def known_mail_uids(self, max_failed_retries: int = 3) -> set[int]:
        """已知不需要再投递的 UID 集合。

        包含两类:
        - 已在队列/运行/成功/跳过状态: 避免重复投递
          (skipped 是重复料号的合并记录, 同样代表该 UID 已处理过, 必须计入避免下轮再拉)
        - 失败次数达到 max_failed_retries: 避免无限重试
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT mail_uid, "
                "SUM(CASE WHEN status IN ('queued','running','success','skipped') THEN 1 ELSE 0 END) AS active, "
                "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_cnt "
                "FROM tasks WHERE mail_uid IS NOT NULL GROUP BY mail_uid"
            ).fetchall()
        skip: set[int] = set()
        for row in rows:
            uid = int(row["mail_uid"])
            if (row["active"] or 0) > 0 or (row["failed_cnt"] or 0) >= max_failed_retries:
                skip.add(uid)
        return skip

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    task_id = self._queue.get(timeout=1)
                except queue.Empty:
                    # 队列空闲时检查是否要回收 idle 会话
                    if self._client is not None and (
                        time.monotonic() - self._client_last_used > SESSION_IDLE_TIMEOUT_SEC
                    ):
                        logger.info("MisClient 空闲超过 %ss,回收会话", SESSION_IDLE_TIMEOUT_SEC)
                        self._release_client()
                    continue
                try:
                    self._execute(task_id)
                except Exception:  # noqa: BLE001
                    # A transient storage error (for example SQLite "database is locked")
                    # must not kill the only approval consumer. _execute normally handles
                    # task failures itself, but its initial status update is outside that
                    # method's business-error handling and can still raise here.
                    logger.exception(
                        "承认工作线程处理任务时发生未处理异常 %s，继续消费后续任务",
                        task_id,
                    )
                finally:
                    self._queue.task_done()
        finally:
            # worker 退出时确保浏览器释放
            self._release_client()

    def _get_or_create_client(self, cfg: dict[str, Any]) -> MisClient:
        """拿一个已登录的 MisClient;必要时重建、重登。

        触发重建的情况:
        - 从未创建过
        - 上次登录已超 SESSION_MAX_AGE_SEC
        - 会话检测发现浏览器已死或掉回登录页
        - 配置里 base_url 变了(切换内外网时)
        """
        client = self._client
        target_base = (cfg.get("mis") or {}).get("base_url")
        if client is not None:
            same_base = (client.cfg.get("base_url") == target_base)
            if not same_base:
                logger.info("检测到 MIS base_url 变更,重建会话")
                self._release_client()
                client = None
            elif not client.is_session_alive(max_age_sec=SESSION_MAX_AGE_SEC):
                logger.info("MisClient 会话过期或失活,重新登录")
                self._release_client()
                client = None

        if client is None:
            client = MisClient(cfg)
            try:
                client.open()
                client.login()
            except Exception:
                # 登录失败要立刻释放,不能把半死不活的实例留下来
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass
                raise
            self._client = client
        return client

    def _release_client(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                logger.debug("关闭 MisClient 时忽略异常", exc_info=True)
            self._client = None
            self._client_last_used = 0.0

    def _execute(self, task_id: str) -> None:
        task = self.get(task_id)
        if not task:
            return
        # 根据是否已有活会话给出真实的状态提示,避免让用户误以为每次都在重新登录
        reused = self._client is not None
        self._update(
            task_id,
            "running",
            "复用会话，正在提交承认" if reused else "正在登录 MIS",
        )
        try:
            raw = self.settings_supplier()
            cfg = build_runtime_cfg(raw, raw.get("deploy_mode"))
            try:
                client = self._get_or_create_client(cfg)
                # 若刚才是新建 client,进入这里之前状态还是"正在登录 MIS";
                # 若是复用但底层判定失活重新登录,补一个更准确的提示。
                if reused and client is not self._client:
                    self._update(task_id, "running", "复用会话，正在提交承认")
                message = client.approve_material(task["material_code"])
            except MisApproveError:
                # 复用会话在业务页失败,可能是 Cookie 被踢或页面结构漂移,重登一次再试
                logger.warning("承认失败,尝试重新登录后重试 %s", task_id)
                self._release_client()
                self._update(task_id, "running", "会话失效，正在重新登录 MIS")
                client = self._get_or_create_client(cfg)
                message = client.approve_material(task["material_code"])
            self._client_last_used = time.monotonic()
            self._update(task_id, "success", message)
            if task.get("mail_uid") is not None:
                processed = Path(cfg["mail"].get("processed_file") or "data/processed_uids.txt")
                if not processed.is_absolute():
                    processed = self.root / processed
                mark_processed(processed, int(task["mail_uid"]))
        except Exception as exc:  # noqa: BLE001
            logger.exception("承认任务失败 %s", task_id)
            # 任务失败后,浏览器可能处于奇怪状态(比如卡在错误弹窗),下一条任务重新起
            self._release_client()
            self._update(task_id, "failed", str(exc)[:1000])

    def _update(self, task_id: str, status: str, message: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE tasks SET status = ?, message = ?, updated_at = ? WHERE id = ?",
                (status, message, _now(), task_id),
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS tasks ("
                "id TEXT PRIMARY KEY, material_code TEXT NOT NULL, source TEXT NOT NULL, "
                "mail_uid INTEGER, status TEXT NOT NULL, message TEXT NOT NULL, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            # 去重查询(material_code + status)、UID 查询(mail_uid)、日志检索与统计
            # (created_at 排序)是热点; 数据量涨到几千条后无索引会全表扫描变慢。
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_material_status "
                "ON tasks(material_code, status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_mail_uid ON tasks(mail_uid)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_created_at ON tasks(created_at)"
            )
            # 一次性数据订正: 早期版本把"跳过重复料号"记录也写成 status='success',
            # 导致成功统计虚高。这里把这类历史记录订正为 'skipped'。
            # 用 message 前缀精准匹配, 不会误伤真实成功记录(其 message 为"承认成功:…"等)。
            cur = conn.execute(
                "UPDATE tasks SET status = 'skipped' "
                "WHERE status = 'success' AND message LIKE '跳过重复料号%'"
            )
            if cur.rowcount:
                logger.info("订正历史跳过记录 %s 条: success -> skipped", cur.rowcount)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")
