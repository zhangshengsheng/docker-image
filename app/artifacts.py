"""TAR 包存储、下载清理与镜像定期清理。"""
import asyncio
import logging
import os
import re
import shutil
from datetime import timedelta

from app import database as db
from app.config import settings

logger = logging.getLogger("app.artifacts")


def artifacts_root() -> str:
    return os.path.realpath(os.path.join(settings.data_dir, "artifacts"))


def artifact_abs_path(rel_path: str) -> str:
    """把数据库中的相对路径解析为数据目录内的绝对路径，防止路径穿越。"""
    root = os.path.realpath(settings.data_dir)
    full = os.path.realpath(os.path.join(root, *rel_path.split("/")))
    if full != root and not full.startswith(root + os.sep):
        raise ValueError("非法的归档路径")
    return full


def safe_image_filename(image: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", image).strip("._") or "image"
    return name[:120]


def store_artifact(job_id: str, image: str, source_file: str, sha256: str) -> dict:
    """把压缩包从任务临时目录移动到持久化归档目录，并登记到导出列表。"""
    filename = f"{safe_image_filename(image)}_{job_id[:8]}.tar.gz"
    rel_path = f"artifacts/{job_id}/{filename}"
    dest = artifact_abs_path(rel_path)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.move(source_file, dest)

    size = os.path.getsize(dest)
    expires_at = (
        db.utcnow() + timedelta(days=max(1, settings.artifact_retention_days))
    ).isoformat()
    db.create_artifact(
        artifact_id=job_id,
        job_id=job_id,
        image=image,
        filename=filename,
        rel_path=rel_path,
        size=size,
        sha256=sha256,
        expires_at=expires_at,
    )
    return db.get_artifact(job_id)


def _remove_files(rel_path: str):
    try:
        full = artifact_abs_path(rel_path)
    except ValueError:
        logger.warning("跳过非法归档路径: %s", rel_path)
        return
    try:
        os.remove(full)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("删除归档文件失败 %s: %s", full, exc)
        return

    parent = os.path.dirname(full)
    root = artifacts_root()
    if os.path.dirname(parent) == root:
        try:
            os.rmdir(parent)
        except OSError:
            pass


def cleanup_expired_artifacts() -> int:
    """删除超过保留期（默认 30 天）的 TAR 包及其记录。"""
    expired = db.list_expired_artifacts(db.now())
    deleted = 0
    for artifact in expired:
        _remove_files(artifact["rel_path"])
        db.delete_artifact(artifact["artifact_id"])
        deleted += 1
    if deleted:
        logger.info("已清理 %s 个过期 TAR 包", deleted)
    return deleted


def delete_artifact(artifact_id: str) -> bool:
    artifact = db.get_artifact(artifact_id)
    if not artifact:
        return False
    _remove_files(artifact["rel_path"])
    db.delete_artifact(artifact_id)
    return True


def cleanup_stale_images(force: bool = False) -> int:
    """不用的镜像超过半年（默认 180 天）清理一次；默认受清理间隔限制。"""
    now = db.utcnow()
    if not force:
        last = db.parse_dt(db.get_meta("last_image_cleanup"))
        interval = timedelta(days=max(1, settings.image_cleanup_interval_days))
        if last is not None and now - last < interval:
            return 0

    cutoff = now - timedelta(days=max(1, settings.image_unused_retention_days))
    removed = db.delete_stale_images(cutoff.isoformat())
    db.set_meta("last_image_cleanup", now.isoformat())
    if removed:
        logger.info("已清理 %s 条超过 %s 天未使用的镜像记录", removed, settings.image_unused_retention_days)
    return removed


async def janitor_loop():
    """后台维护任务：定期清理过期 TAR 包，并按周期清理半年未使用的镜像记录。"""
    while True:
        try:
            cleanup_expired_artifacts()
            cleanup_stale_images()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("清理任务异常")
        await asyncio.sleep(max(60, settings.artifact_cleanup_interval_minutes * 60))
