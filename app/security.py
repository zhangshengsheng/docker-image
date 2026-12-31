"""登录鉴权：密码校验、签名会话、按 IP 的失败计数与锁定。"""
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from datetime import timedelta

from fastapi import Request

from app import database as db
from app.config import settings

logger = logging.getLogger("app.security")

SESSION_COOKIE = "dit_session"


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def client_ip(request: Request) -> str:
    if settings.trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                return first
        real_ip = request.headers.get("x-real-ip", "").strip()
        if real_ip:
            return real_ip
    return request.client.host if request.client else "unknown"


def verify_credentials(username: str, password: str) -> bool:
    user_ok = hmac.compare_digest(
        (username or "").encode("utf-8"),
        settings.auth_username.encode("utf-8"),
    )
    pass_ok = hmac.compare_digest(
        (password or "").encode("utf-8"),
        settings.auth_password.encode("utf-8"),
    )
    return user_ok and pass_ok


# ---------------------------------------------------------------------------
# 会话令牌（HMAC-SHA256 签名，HttpOnly Cookie）
# ---------------------------------------------------------------------------

def _secret_key() -> bytes:
    if settings.session_secret:
        return settings.session_secret.encode("utf-8")
    return hashlib.sha256(
        ("docker-image-transfer:" + settings.auth_password).encode("utf-8")
    ).digest()


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _sign(payload: str) -> str:
    return hmac.new(_secret_key(), payload.encode("ascii"), hashlib.sha256).hexdigest()


def create_session_token(username: str) -> tuple[str, int]:
    """返回 (token, 有效期秒数)。"""
    ttl = max(1, settings.session_ttl_hours) * 3600
    now_ts = int(time.time())
    payload = _b64encode(
        json.dumps(
            {"sub": username, "iat": now_ts, "exp": now_ts + ttl},
            separators=(",", ":"),
        ).encode("utf-8")
    )
    return f"{payload}.{_sign(payload)}", ttl


def verify_session_token(token: str | None) -> dict | None:
    if not token or "." not in token:
        return None
    payload, signature = token.rsplit(".", 1)
    if not hmac.compare_digest(signature, _sign(payload)):
        return None
    try:
        data = json.loads(_b64decode(payload))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if int(data.get("exp", 0)) <= int(time.time()):
        return None
    if data.get("sub") != settings.auth_username:
        return None
    return data


# ---------------------------------------------------------------------------
# 登录失败计数 / IP 锁定
# ---------------------------------------------------------------------------

_EMPTY_STATE = {"failed_count": 0, "locked_until": None, "lock_seconds": 0}


def evaluate_login_state(ip: str) -> dict:
    """返回当前 IP 的失败状态；锁定过期或失败记录过期时自动清零。"""
    row = db.get_login_attempt(ip)
    if not row:
        return dict(_EMPTY_STATE)

    now = db.utcnow()
    locked_until = db.parse_dt(row.get("locked_until"))
    if locked_until and locked_until > now:
        return {
            "failed_count": row["failed_count"],
            "locked_until": locked_until.isoformat(),
            "lock_seconds": int((locked_until - now).total_seconds()) + 1,
        }

    last_failed = db.parse_dt(row.get("last_failed_at"))
    expired = locked_until is not None and locked_until <= now
    stale = (
        last_failed is not None
        and now - last_failed > timedelta(hours=settings.login_lock_hours)
    )
    if expired or stale:
        db.reset_login_attempts(ip)
        return dict(_EMPTY_STATE)

    return {
        "failed_count": row["failed_count"],
        "locked_until": None,
        "lock_seconds": 0,
    }


def register_login_failure(ip: str) -> dict:
    row = db.record_login_failure(
        ip,
        max_attempts=max(1, settings.login_max_attempts),
        lock_hours=max(1, settings.login_lock_hours),
    )
    if row["locked_until"]:
        logger.warning("IP %s 登录失败达到上限，已锁定至 %s", ip, row["locked_until"])
    else:
        logger.warning("IP %s 登录失败，累计 %s 次", ip, row["failed_count"])
    return evaluate_login_state(ip)


def clear_login_failures(ip: str):
    db.reset_login_attempts(ip)


def new_id() -> str:
    return secrets.token_urlsafe(16)
