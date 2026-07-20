from __future__ import annotations

import email
import re
from dataclasses import dataclass
from email.header import decode_header
from pathlib import Path
from typing import Iterable

from imapclient import IMAPClient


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


def fetch_pending_mails(cfg: dict, skip_uids: set[int] | None = None) -> list[ApproveMail]:
    """从 IMAP 拉取待处理邮件。

    使用 BODY.PEEK 避免自动置 \\Seen；调用方需要在承认成功后再显式标记。
    skip_uids 传入调用方已知不需要重复处理的 uid（包括已处理与队列中的），
    可减少 fetch 次数并避免 mail_worker 重复投递失败邮件。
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

    results: list[ApproveMail] = []
    with IMAPClient(mail_cfg["imap_host"], port=int(mail_cfg.get("imap_port", 993)), ssl=True) as client:
        client.login(mail_cfg["username"], mail_cfg["password"])
        client.select_folder(mail_cfg.get("folder") or "INBOX")
        uids = client.search(["UNSEEN"])
        if not uids:
            uids = client.search(["ALL"])[-50:]

        for uid in uids:
            if str(uid) in processed:
                continue
            # BODY.PEEK[] 不置 \Seen,原始邮件保持未读,方便运维人工确认
            fetch_resp = client.fetch([uid], ["BODY.PEEK[]"]).get(uid) or {}
            raw = fetch_resp.get(b"BODY[]") or fetch_resp.get(b"RFC822")
            if not raw:
                continue
            msg = email.message_from_bytes(raw)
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
