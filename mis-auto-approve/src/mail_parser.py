from __future__ import annotations

import email
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.header import decode_header
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterable

from imapclient import IMAPClient

logger = logging.getLogger(__name__)


@dataclass
class ApproveMail:
    uid: int
    subject: str
    material_code: str
    body: str


def _decode_mime(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="ignore")
    parts = decode_header(value)
    out = []
    for text, enc in parts:
        if isinstance(text, bytes):
            out.append(text.decode(enc or "utf-8", errors="ignore"))
        else:
            out.append(text)
    return "".join(out)


def extract_material_code(text: str, pattern: str) -> str | None:
    m = re.search(pattern, text, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # 兜底：常见料号形态 WH-A029-CN234
    m2 = re.search(r"\b([A-Z]{1,5}-[A-Z0-9]+(?:-[A-Z0-9]+)+)\b", text)
    return m2.group(1) if m2 else None


def load_processed(path: Path) -> set[str]:
    if not path.exists():
        return set()
    return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def mark_processed(path: Path, uid: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(f"{uid}\n")


def _parse_since(value: str | None) -> datetime | None:
    """把 mail.since 字符串解析成带时区的 datetime, 无效则返回 None。

    支持格式:
    - "2026-07-21T08:00" (HTML datetime-local, 视为本地时区)
    - "2026-07-21 08:00" / "2026-07-21 08:00:00"
    - "2026-07-21T08:00:00+08:00" (完整 ISO 8601)
    """
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    # 兼容 HTML datetime-local (无秒无时区), 用本地时区解释
    candidates = [text, text.replace("T", " ")]
    for candidate in candidates:
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is None:
                dt = dt.astimezone()
            return dt
        except ValueError:
            continue
    return None


def fetch_pending_mails(cfg: dict, skip_uids: set[int] | None = None) -> list[ApproveMail]:
    """从 IMAP 拉取待处理邮件。

    使用 BODY.PEEK 避免自动置 \\Seen；调用方需要在承认成功后再显式标记。
    skip_uids 传入调用方已知不需要重复处理的 uid（包括已处理与队列中的），
    可减少 fetch 次数并避免 mail_worker 重复投递失败邮件。

    mail.since 若配置了起始时间, 会做两层过滤:
    1) IMAP SINCE (只精确到日): 收窄 fetch 数量, 减少 IO
    2) 应用层按邮件 Date 头精确到分钟: 排除 since 当天但更早时段的邮件
    """
    mail_cfg = cfg["mail"]
    processed_path = Path(mail_cfg["processed_file"])
    if not processed_path.is_absolute():
        processed_path = Path(__file__).resolve().parents[1] / processed_path
    processed = load_processed(processed_path)
    if skip_uids:
        processed = processed | {str(uid) for uid in skip_uids}
    keywords: Iterable[str] = mail_cfg.get("subject_keywords") or ["需要承认"]
    regex = mail_cfg.get("material_code_regex") or r"物料代码[：:]\s*([A-Z0-9\-]+)"
    since_dt = _parse_since(mail_cfg.get("since"))

    results: list[ApproveMail] = []
    # 必须给 IMAP 设 socket 超时: 否则某次连接在网络抖动/服务器空闲踢连接时会永久
    # 阻塞在 read 上, 使 mail_worker 线程"活着但永不返回"——表现为邮件轮询在某一刻
    # 静默停摆(不抛异常/不打日志), 而 Web 仍正常。超时后抛异常, 被 _run 捕获并下一轮重试。
    imap_timeout = float(mail_cfg.get("imap_timeout_sec") or 30)
    with IMAPClient(
        mail_cfg["imap_host"],
        port=int(mail_cfg.get("imap_port", 993)),
        ssl=True,
        timeout=imap_timeout,
    ) as client:
        client.login(mail_cfg["username"], mail_cfg["password"])
        client.select_folder(mail_cfg.get("folder") or "INBOX")

        # IMAP SINCE 只精确到日, 用 since 当天 00:00 UTC 收窄搜索窗口。
        # 应用层再按 Date 头做分钟级过滤。
        base_criteria: list = []
        if since_dt is not None:
            base_criteria = ["SINCE", since_dt.date()]

        # 双路搜索合并, 消除"手动点开导致漏检":
        # 1) UNSEEN: 抓所有未读——保证没被人点开过的邮件一封不漏(即便掉出最近 N 封窗口)
        # 2) 最近 N 封 ALL: 兜住"已被人手动点开、已从未读消失"的邮件(用户最初担心的场景)
        # 两批取并集后逐封按 UID 去重(processed_uids.txt + 数据库), 已读/未读不再参与判定。
        max_fetch = max(1, int(mail_cfg.get("max_fetch") or 50))
        unseen_uids = (
            client.search(base_criteria + ["UNSEEN"]) if base_criteria else client.search(["UNSEEN"])
        )
        all_uids = client.search(base_criteria + ["ALL"]) if base_criteria else client.search(["ALL"])
        recent_uids = all_uids[-max_fetch:]
        uids = sorted(set(unseen_uids) | set(recent_uids))

        for uid in uids:
            if str(uid) in processed:
                continue
            # BODY.PEEK[] 不置 \Seen,原始邮件保持未读,方便运维人工确认
            fetch_resp = client.fetch([uid], ["BODY.PEEK[]"]).get(uid) or {}
            raw = fetch_resp.get(b"BODY[]") or fetch_resp.get(b"RFC822")
            if not raw:
                continue
            msg = email.message_from_bytes(raw)
            # since 精确过滤: 若邮件 Date 早于 since_dt, 直接跳过
            if since_dt is not None:
                date_hdr = msg.get("Date")
                if date_hdr:
                    try:
                        mail_dt = parsedate_to_datetime(date_hdr)
                        if mail_dt is not None:
                            if mail_dt.tzinfo is None:
                                mail_dt = mail_dt.replace(tzinfo=timezone.utc)
                            if mail_dt < since_dt:
                                continue
                    except (TypeError, ValueError):
                        # Date 头解析失败时保守放行, 交给关键字/正则过滤
                        pass
            subject = _decode_mime(msg.get("Subject"))
            body = _get_body(msg)
            blob = f"{subject}\n{body}"
            if not any(k in blob for k in keywords):
                continue
            code = extract_material_code(blob, regex)
            if not code:
                continue
            results.append(ApproveMail(uid=int(uid), subject=subject, material_code=code, body=body))
    return results


def _get_body(msg: email.message.Message) -> str:
    if msg.is_multipart():
        chunks = []
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype in ("text/plain", "text/html"):
                payload = part.get_payload(decode=True) or b""
                charset = part.get_content_charset() or "utf-8"
                chunks.append(payload.decode(charset, errors="ignore"))
        return "\n".join(chunks)
    payload = msg.get_payload(decode=True) or b""
    charset = msg.get_content_charset() or "utf-8"
    return payload.decode(charset, errors="ignore")
