from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from task_service import TaskService


ROOT = Path(__file__).resolve().parents[1]


def _make_service(tmp_path) -> TaskService:
    """构造一个不启动后台线程的 TaskService。"""
    return TaskService(
        db_path=tmp_path / "tasks.db",
        settings_supplier=lambda: {},
        root=tmp_path,
    )


def _raw_status(db_path: Path, task_id: str) -> str:
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    return row[0] if row else ""


def test_submit_creates_queued_task(tmp_path):
    svc = _make_service(tmp_path)
    task_id = svc.submit("WH-A020-CN234", "web")
    task = svc.get(task_id)
    assert task is not None
    assert task["status"] == "queued"
    assert task["material_code"] == "WH-A020-CN234"


def test_known_mail_uids_skips_failed_over_threshold(tmp_path):
    svc = _make_service(tmp_path)
    # 同一 mail_uid 失败三次
    for _ in range(3):
        tid = svc.submit("WH-A020-CN235", "mail", mail_uid=2001)
        svc._update(tid, "failed", "boom")
    # 另一个只失败两次
    for _ in range(2):
        tid = svc.submit("WH-A020-CN236", "mail", mail_uid=2002)
        svc._update(tid, "failed", "boom")

    skip = svc.known_mail_uids(max_failed_retries=3)
    assert 2001 in skip, "达到失败上限的 UID 应被跳过"
    assert 2002 not in skip, "未达到上限的仍可以重投"


def test_known_mail_uids_includes_active(tmp_path):
    svc = _make_service(tmp_path)
    svc.submit("WH-A020-CN234", "mail", mail_uid=3001)  # queued
    skip = svc.known_mail_uids(max_failed_retries=3)
    assert 3001 in skip


def test_recover_orphaned_running_flips_stuck_rows(tmp_path):
    svc = _make_service(tmp_path)
    tid_running = svc.submit("WH-A020-CN234", "web")
    tid_queued = svc.submit("WH-A020-CN235", "web")
    svc._update(tid_running, "running", "in flight")
    recovered = svc._recover_orphaned_running()

    assert _raw_status(svc.db_path, tid_running) == "failed"
    assert _raw_status(svc.db_path, tid_queued) == "queued"
    assert recovered == [tid_queued]


def test_stop_is_noop_when_not_started(tmp_path):
    svc = _make_service(tmp_path)
    # 不应抛异常
    svc.stop(timeout=0.1)


def test_worker_continues_after_unexpected_task_exception(tmp_path):
    svc = _make_service(tmp_path)
    first = svc.submit("WH-A020-CN237", "web")
    second = svc.submit("WH-A020-CN238", "web")
    second_processed = threading.Event()
    processed: list[str] = []

    def execute(task_id: str) -> None:
        processed.append(task_id)
        if task_id == first:
            raise sqlite3.OperationalError("database is locked")
        second_processed.set()

    svc._execute = execute  # type: ignore[method-assign]
    svc.start()
    try:
        assert second_processed.wait(timeout=2), "worker stopped after the first task error"
        assert processed == [first, second]
        assert svc._worker is not None and svc._worker.is_alive()
    finally:
        svc.stop(timeout=1)


def test_start_restores_persisted_queued_tasks(tmp_path):
    svc = _make_service(tmp_path)
    task_id = svc.submit("WH-A020-CN239", "web")
    # 模拟旧进程内存队列丢失,数据库里的 queued 记录仍然存在。
    lost_id = svc._queue.get_nowait()
    assert lost_id == task_id
    svc._queue.task_done()
    processed = threading.Event()
    svc._execute = lambda queued_id: processed.set()  # type: ignore[method-assign]

    svc.start()
    try:
        assert processed.wait(timeout=2), "worker did not restore the persisted queued task"
        assert _raw_status(svc.db_path, task_id) == "queued"
    finally:
        svc.stop(timeout=1)
