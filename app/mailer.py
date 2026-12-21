"""SMTP изпращане по настройките на конкретната фирма. Паролата се пази криптирана."""
import base64
import hashlib
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from cryptography.fernet import Fernet, InvalidToken

import db

_fernet = None


def _f():
    global _fernet
    if _fernet is None:
        key = base64.urlsafe_b64encode(hashlib.sha256(("smtp:" + db.secret_key()).encode()).digest())
        _fernet = Fernet(key)
    return _fernet


def encrypt(pw: str) -> str:
    return _f().encrypt(pw.encode()).decode() if pw else ""


def decrypt(tok: str) -> str:
    if not tok:
        return ""
    try:
        return _f().decrypt(tok.encode()).decode()
    except InvalidToken:
        return ""


def smtp_ready(s: dict) -> bool:
    return bool(s.get("smtp_host") and (s.get("smtp_from") or s.get("smtp_user")))


def send(s: dict, to: list[str], subject: str, body: str, cc=None, attachments=(), reply_to=None):
    """attachments: [(filename, bytes, maintype, subtype)]"""
    if not smtp_ready(s):
        raise RuntimeError("SMTP не е настроен за тази фирма.")
    sender = s.get("smtp_from") or s.get("smtp_user")
    msg = EmailMessage()
    msg["From"] = formataddr((s.get("smtp_from_name") or s.get("company_name") or "", sender))
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1] if "@" in sender else None)
    msg.set_content(body)
    for fname, data, maintype, subtype in attachments:
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=fname)

    rcpt = list(to) + list(cc or [])
    if s.get("smtp_bcc_self") == "1":
        rcpt.append(sender)
    host, port = s["smtp_host"], int(s.get("smtp_port") or 587)
    sec = s.get("smtp_security", "starttls")
    ctx = ssl.create_default_context()
    if sec == "ssl":
        server = smtplib.SMTP_SSL(host, port, context=ctx, timeout=20)
    else:
        server = smtplib.SMTP(host, port, timeout=20)
    try:
        server.ehlo()
        if sec == "starttls":
            server.starttls(context=ctx)
            server.ehlo()
        pw = decrypt(s.get("smtp_password", ""))
        if s.get("smtp_user"):
            server.login(s["smtp_user"], pw)
        server.send_message(msg, from_addr=sender, to_addrs=rcpt)
    finally:
        try:
            server.quit()
        except Exception:
            pass


def fill(template: str, values: dict) -> str:
    out = template or ""
    for k, v in values.items():
        out = out.replace("{" + k + "}", str(v))
    return out
