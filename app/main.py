import asyncio
import hmac
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import __version__
from app import database as db
from app.artifacts import (
    artifact_abs_path,
    cleanup_expired_artifacts,
    cleanup_stale_images,
    delete_artifact,
    janitor_loop,
)
from app.captcha import generate_captcha, svg_data_uri
from app.config import settings
from app.database import get_job, init_db, list_jobs
from app.image_downloader import normalize_image
from app.security import (
    SESSION_COOKIE,
    clear_login_failures,
    client_ip,
    create_session_token,
    evaluate_login_state,
    new_id,
    register_login_failure,
    verify_credentials,
    verify_session_token,
)
from app.worker import enqueue_job, worker_pool

logger = logging.getLogger("app.main")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

RUNNING_STATUSES = {"PENDING", "DOWNLOADING", "PACKAGING", "CHECKSUM", "UPLOADING"}


class CreateJobRequest(BaseModel):
    image: str = Field(min_length=1, max_length=512)


class LoginRequest(BaseModel):
    username: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=512)
    captcha_id: str = Field(default="", max_length=128)
    captcha_code: str = Field(default="", max_length=16)


def api_error(status_code: int, code: str, message: str, **extra):
    detail = {"code": code, "message": message}
    detail.update(extra)
    raise HTTPException(status_code=status_code, detail=detail)


def get_optional_user(request: Request) -> str | None:
    # 1) 自动化调用：Bearer API Token
    auth = request.headers.get("authorization", "")
    if settings.api_token and auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if hmac.compare_digest(token, settings.api_token):
            return "api-token"
    # 2) 浏览器：签名会话 Cookie
    payload = verify_session_token(request.cookies.get(SESSION_COOKIE))
    if payload:
        return str(payload.get("sub"))
    return None


def require_user(request: Request) -> str:
    user = get_optional_user(request)
    if not user:
        raise HTTPException(
            status_code=401,
            detail={"code": "UNAUTHORIZED", "message": "未登录或会话已过期"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    init_db()
    if settings.auth_password == "admin123":
        logger.warning("正在使用默认密码 admin123，请在 .env 中修改 AUTH_PASSWORD")
    if not settings.session_secret:
        logger.warning("未设置 SESSION_SECRET，当前由登录密码派生会话密钥")
    if not settings.upload_url:
        logger.warning("未设置 UPLOAD_URL，创建的任务会在上传阶段失败")

    await worker_pool.start()
    janitor_task = asyncio.create_task(janitor_loop(), name="janitor")
    try:
        yield
    finally:
        janitor_task.cancel()
        try:
            await janitor_task
        except asyncio.CancelledError:
            pass
        await worker_pool.stop()


app = FastAPI(
    title="Docker Image Transfer",
    version=__version__,
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------

@app.get("/", include_in_schema=False)
async def page_index():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/login", include_in_schema=False)
async def page_login():
    return FileResponse(STATIC_DIR / "login.html", headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# 健康检查
# ---------------------------------------------------------------------------

@app.get("/api/v1/health")
async def health():
    return {"status": "ok", "version": __version__}


# ---------------------------------------------------------------------------
# 登录鉴权
# ---------------------------------------------------------------------------

@app.get("/api/v1/auth/status")
async def auth_status(request: Request):
    ip = client_ip(request)
    state = evaluate_login_state(ip)
    user = get_optional_user(request)
    max_attempts = max(1, settings.login_max_attempts)
    return {
        "authenticated": bool(user),
        "username": user,
        "captcha_required": state["failed_count"] >= 1,
        "failed_count": state["failed_count"],
        "remaining_attempts": max(0, max_attempts - state["failed_count"]),
        "max_attempts": max_attempts,
        "lock_hours": settings.login_lock_hours,
        "locked": state["lock_seconds"] > 0,
        "locked_until": state["locked_until"],
        "lock_seconds": state["lock_seconds"],
        "captcha_ttl": settings.captcha_ttl_seconds,
    }


@app.get("/api/v1/auth/captcha")
async def auth_captcha(request: Request):
    ip = client_ip(request)
    state = evaluate_login_state(ip)
    if state["lock_seconds"] > 0:
        api_error(
            423, "IP_LOCKED",
            "登录失败次数过多，当前 IP 已被锁定",
            locked_until=state["locked_until"],
            lock_seconds=state["lock_seconds"],
        )

    captcha_id = new_id()
    answer, svg = generate_captcha()
    db.create_captcha(captcha_id, answer, ip, settings.captcha_ttl_seconds)
    return {
        "captcha_id": captcha_id,
        "image": svg_data_uri(svg),
        "expires_in": settings.captcha_ttl_seconds,
    }


@app.post("/api/v1/auth/login")
async def auth_login(payload: LoginRequest, request: Request, response: Response):
    ip = client_ip(request)
    max_attempts = max(1, settings.login_max_attempts)

    state = evaluate_login_state(ip)
    if state["lock_seconds"] > 0:
        api_error(
            423, "IP_LOCKED",
            "登录失败次数过多，当前 IP 已被锁定，请稍后再试",
            locked_until=state["locked_until"],
            lock_seconds=state["lock_seconds"],
        )

    # 第一次输错后，后续每次登录都必须通过验证码
    if state["failed_count"] >= 1:
        if not payload.captcha_id or not payload.captcha_code.strip():
            api_error(400, "CAPTCHA_REQUIRED", "请输入验证码", captcha_required=True)

        answer = db.consume_captcha(payload.captcha_id, ip)
        if answer is None:
            api_error(
                400, "CAPTCHA_INVALID", "验证码已过期，请刷新后重试",
                captcha_required=True,
            )
        if not hmac.compare_digest(answer.upper(), payload.captcha_code.strip().upper()):
            api_error(
                400, "CAPTCHA_INVALID", "验证码错误，请重新输入",
                captcha_required=True,
            )

    if not verify_credentials(payload.username, payload.password):
        new_state = register_login_failure(ip)
        if new_state["lock_seconds"] > 0:
            api_error(
                423, "IP_LOCKED",
                f"登录失败次数过多，当前 IP 已被锁定 {settings.login_lock_hours} 小时",
                locked_until=new_state["locked_until"],
                lock_seconds=new_state["lock_seconds"],
            )
        remaining = max(0, max_attempts - new_state["failed_count"])
        api_error(
            401, "INVALID_CREDENTIALS",
            f"用户名或密码错误，还可尝试 {remaining} 次，下次登录需要输入验证码",
            remaining_attempts=remaining,
            captcha_required=True,
        )

    clear_login_failures(ip)
    token, ttl = create_session_token(settings.auth_username)
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=ttl,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )
    return {"ok": True, "username": settings.auth_username, "expires_in": ttl}


@app.post("/api/v1/auth/logout")
async def auth_logout(response: Response):
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


# ---------------------------------------------------------------------------
# 任务接口
# ---------------------------------------------------------------------------

@app.post("/api/v1/jobs")
async def create_task(request: CreateJobRequest, user: str = Depends(require_user)):
    try:
        image = normalize_image(request.image)
    except ValueError as exc:
        api_error(400, "INVALID_IMAGE", str(exc))

    running = sum(1 for job in list_jobs(500) if job["status"] in RUNNING_STATUSES)
    job_id = await enqueue_job(image)
    job = get_job(job_id)
    job["queued_ahead"] = max(0, running)
    return job


@app.get("/api/v1/jobs")
async def query_jobs(limit: int = 100, user: str = Depends(require_user)):
    return list_jobs(max(1, min(limit, 500)))


@app.get("/api/v1/jobs/{job_id}")
async def query_task(job_id: str, user: str = Depends(require_user)):
    job = get_job(job_id)
    if not job:
        api_error(404, "NOT_FOUND", "任务不存在")
    return job


@app.post("/api/v1/jobs/{job_id}/cancel")
async def cancel_task(job_id: str, user: str = Depends(require_user)):
    job, error = await worker_pool.cancel(job_id)
    if error == "not_found":
        api_error(404, "NOT_FOUND", "任务不存在")
    if error == "terminal":
        api_error(409, "NOT_CANCELLABLE", "任务已结束，无法取消")
    return job


@app.post("/api/v1/jobs/cleanup-failed")
async def cleanup_failed_tasks(user: str = Depends(require_user)):
    deleted = db.delete_jobs_by_status(("FAILED", "CANCELLED"))
    return {"deleted": deleted}


@app.delete("/api/v1/jobs/{job_id}")
async def delete_task(job_id: str, user: str = Depends(require_user)):
    job = get_job(job_id)
    if not job:
        api_error(404, "NOT_FOUND", "任务不存在")
    if job["status"] not in ("SUCCESS", "FAILED", "CANCELLED"):
        api_error(409, "NOT_DELETABLE", "任务执行中，无法删除记录")
    db.delete_job(job_id)
    return {"deleted": 1, "job_id": job_id}


@app.post("/api/v1/jobs/{job_id}/retry")
async def retry_task(job_id: str, user: str = Depends(require_user)):
    job = get_job(job_id)
    if not job:
        api_error(404, "NOT_FOUND", "任务不存在")
    if job["status"] not in ("FAILED", "CANCELLED"):
        api_error(409, "NOT_RETRYABLE", "只有失败或已取消的任务可以重试")
    try:
        image = normalize_image(job["image"])
    except ValueError as exc:
        api_error(400, "INVALID_IMAGE", str(exc))

    running = sum(1 for item in list_jobs(500) if item["status"] in RUNNING_STATUSES)
    new_id = await enqueue_job(image)
    new_job = get_job(new_id)
    new_job["queued_ahead"] = max(0, running)
    new_job["retry_of"] = job_id
    return new_job


# ---------------------------------------------------------------------------
# 镜像列表
# ---------------------------------------------------------------------------

@app.get("/api/v1/images")
async def query_images(limit: int = 500, user: str = Depends(require_user)):
    return db.list_images(max(1, min(limit, 1000)))


@app.post("/api/v1/images/cleanup")
async def cleanup_images(user: str = Depends(require_user)):
    removed = cleanup_stale_images(force=True)
    return {"removed": removed}


# ---------------------------------------------------------------------------
# 导出列表（TAR 包）
# ---------------------------------------------------------------------------

def _artifact_out(artifact: dict) -> dict:
    item = dict(artifact)
    item.pop("rel_path", None)
    expires_at = db.parse_dt(item.get("expires_at"))
    now = db.utcnow()
    if expires_at is not None:
        remain_seconds = int((expires_at - now).total_seconds())
        item["remaining_seconds"] = max(0, remain_seconds)
        item["remaining_days"] = max(0, (max(0, remain_seconds) + 86399) // 86400)
        item["expired"] = remain_seconds <= 0
    else:
        item["remaining_seconds"] = 0
        item["remaining_days"] = 0
        item["expired"] = True
    return item


@app.get("/api/v1/artifacts")
async def query_artifacts(limit: int = 500, user: str = Depends(require_user)):
    artifacts = db.list_artifacts(max(1, min(limit, 1000)))
    return [_artifact_out(item) for item in artifacts]


@app.get("/api/v1/artifacts/{artifact_id}/download")
async def download_artifact(artifact_id: str, user: str = Depends(require_user)):
    artifact = db.get_artifact(artifact_id)
    if not artifact:
        api_error(404, "NOT_FOUND", "TAR 包不存在或已被清理")

    try:
        path = artifact_abs_path(artifact["rel_path"])
    except ValueError:
        api_error(400, "INVALID_PATH", "TAR 包路径不合法")

    if not os.path.isfile(path):
        api_error(404, "FILE_MISSING", "TAR 包文件不存在，可能已被清理")

    db.record_artifact_download(artifact_id)
    db.touch_image_download(artifact["image"])
    return FileResponse(
        path,
        media_type="application/gzip",
        filename=artifact["filename"],
        headers={"Cache-Control": "no-store"},
    )


@app.delete("/api/v1/artifacts/{artifact_id}")
async def remove_artifact(artifact_id: str, user: str = Depends(require_user)):
    if not delete_artifact(artifact_id):
        api_error(404, "NOT_FOUND", "TAR 包不存在或已被清理")
    return {"ok": True, "artifact_id": artifact_id}


@app.post("/api/v1/artifacts/cleanup")
async def cleanup_artifacts(user: str = Depends(require_user)):
    deleted = cleanup_expired_artifacts()
    return {"deleted": deleted}
