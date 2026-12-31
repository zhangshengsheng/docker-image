import asyncio
import hashlib
import logging
import os
import shutil
import threading
import time
import uuid
from typing import Callable

from app.artifacts import artifact_abs_path, store_artifact
from app.config import settings
from app.database import (
    ACTIVE_STATUSES,
    TERMINAL_STATUSES,
    create_job,
    get_job,
    list_pending_jobs,
    reset_interrupted_jobs,
    update_job,
)
from app.errors import JobCancelled
from app.image_downloader import download_image
from app.packager import package_image
from app.uploader import upload_file

logger = logging.getLogger("app.worker")

# 各阶段在总进度中的区间（百分比）
STAGE_DOWNLOAD = (0, 45)
STAGE_PACKAGE = (45, 70)
STAGE_CHECKSUM = (70, 80)
STAGE_UPLOAD = (80, 100)


def fmt_bytes(num: float | int | None) -> str:
    if num is None:
        return "0 B"
    value = float(num)
    if value < 1024:
        return f"{int(value)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024.0
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
    return f"{value:.1f} TB"


class StageProgress:
    """把阶段内进度换算为总进度百分比并节流写入数据库（线程安全）。"""

    def __init__(self, job_id: str, status: str, base: int, span: int, label: str):
        self.job_id = job_id
        self.status = status
        self.base = base
        self.span = span
        self.label = label
        self.total: int | None = None
        self._last_emit = 0.0
        self._lock = threading.Lock()

    def _emit(self, current: int, force: bool = False):
        now = time.monotonic()
        if not force and now - self._last_emit < 0.35:
            return
        self._last_emit = now

        if self.total and self.total > 0:
            fraction = max(0.0, min(0.985, current / self.total))
            stage_pct = int(round(fraction * 100))
            percent = int(self.base + self.span * fraction)
            text = (
                f"{self.label} {stage_pct}% · "
                f"{fmt_bytes(current)} / {fmt_bytes(self.total)}"
            )
        else:
            percent = int(self.base)
            text = (
                f"{self.label}"
                if current == 0
                else f"{self.label} · 已接收 {fmt_bytes(current)}"
            )

        try:
            update_job(
                self.job_id,
                status=self.status,
                progress=text,
                percent=percent,
            )
        except Exception:
            logger.debug("进度更新失败 job=%s", self.job_id, exc_info=True)

    def report(self, current: int, total: int | None = None, force: bool = False):
        if total:
            self.total = total
        with self._lock:
            self._emit(current, force)


def sha256_file(
    path: str,
    on_progress: Callable[[int, int], None] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> str:
    digest = hashlib.sha256()
    total = os.path.getsize(path)
    done = 0
    last_report = 0.0
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(8 * 1024 * 1024), b""):
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelled("任务已取消")
            digest.update(chunk)
            done += len(chunk)
            if on_progress is not None:
                now = time.monotonic()
                if now - last_report >= 0.4:
                    last_report = now
                    on_progress(done, total)
    if on_progress is not None:
        on_progress(total, total)
    return digest.hexdigest()


def check_disk_space():
    need = max(0, settings.min_free_disk_mb) * 1024 * 1024
    if need <= 0:
        return
    os.makedirs(settings.data_dir, exist_ok=True)
    free = shutil.disk_usage(settings.data_dir).free
    if free < need:
        raise RuntimeError(
            f"磁盘剩余空间不足：剩余 {free // 1024 // 1024} MB，要求至少 {settings.min_free_disk_mb} MB"
        )


class WorkerPool:
    """基于 SQLite 轮询的持久化 Worker：重启后可重新接手未完成任务。"""

    def __init__(self):
        self._tasks: dict[str, asyncio.Task] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._poll_task: asyncio.Task | None = None
        self._wake: asyncio.Event | None = None
        self._stopping = False
        self._dispatch_lock: asyncio.Lock | None = None

    def wake(self):
        if self._wake is not None:
            self._wake.set()

    async def start(self):
        self._stopping = False
        self._wake = asyncio.Event()
        self._dispatch_lock = asyncio.Lock()
        self._recover()
        self._poll_task = asyncio.create_task(self._poll_loop(), name="worker-poll")
        logger.info("Worker 已启动，最大并发 %s", settings.max_concurrent)

    def _recover(self):
        jobs_dir = os.path.join(settings.data_dir, "jobs")
        if os.path.isdir(jobs_dir):
            for name in os.listdir(jobs_dir):
                shutil.rmtree(os.path.join(jobs_dir, name), ignore_errors=True)
        recovered = reset_interrupted_jobs()
        if recovered:
            logger.info("已将 %s 个中断任务重新排回队列", recovered)

    async def stop(self):
        self._stopping = True
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass

        for event in list(self._cancel_events.values()):
            event.set()
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        logger.info("Worker 已停止")

    async def _poll_loop(self):
        while not self._stopping:
            try:
                await self._dispatch()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("调度循环异常")
            try:
                assert self._wake is not None
                await asyncio.wait_for(self._wake.wait(), timeout=1.0)
                self._wake.clear()
            except asyncio.TimeoutError:
                pass

    async def _dispatch(self):
        assert self._dispatch_lock is not None
        async with self._dispatch_lock:
            if self._stopping:
                return
            capacity = max(0, settings.max_concurrent) - len(self._tasks)
            if capacity <= 0:
                return
            for job in list_pending_jobs(capacity):
                job_id = job["job_id"]
                if job_id in self._tasks:
                    continue
                self._start_job(job_id, job["image"])

    def _start_job(self, job_id: str, image: str):
        cancel_event = asyncio.Event()
        self._cancel_events[job_id] = cancel_event
        task = asyncio.create_task(
            self._run_job(job_id, image, cancel_event), name=f"job-{job_id}"
        )
        self._tasks[job_id] = task

    async def _run_job(self, job_id: str, image: str, cancel_event: asyncio.Event):
        work_dir = os.path.join(settings.data_dir, "jobs", job_id)
        os.makedirs(work_dir, exist_ok=True)
        tar_file = os.path.join(work_dir, "image.tar")
        gzip_file = os.path.join(work_dir, "image.tar.gz")
        d_base, d_end = STAGE_DOWNLOAD
        p_base, p_end = STAGE_PACKAGE
        c_base, c_end = STAGE_CHECKSUM
        u_base, u_end = STAGE_UPLOAD

        try:
            update_job(
                job_id,
                status="DOWNLOADING",
                progress="正在下载镜像 0%",
                percent=d_base,
                error="",
            )
            logger.info("任务 %s 开始: %s", job_id, image)
            check_disk_space()

            download_progress = StageProgress(
                job_id, "DOWNLOADING", d_base, d_end - d_base, "正在下载镜像"
            )
            await download_image(
                image, tar_file, cancel_event, on_progress=download_progress.report
            )

            tar_size = os.path.getsize(tar_file)
            max_bytes = int(settings.max_image_size_gb * 1024 * 1024 * 1024)
            if max_bytes > 0 and tar_size > max_bytes:
                raise RuntimeError(
                    f"镜像归档 {tar_size // 1024 // 1024} MB 超过上限 "
                    f"{settings.max_image_size_gb} GB"
                )

            update_job(
                job_id,
                status="PACKAGING",
                progress="正在压缩镜像 0%",
                percent=p_base,
            )
            check_disk_space()
            package_progress = StageProgress(
                job_id, "PACKAGING", p_base, p_end - p_base, "正在压缩镜像"
            )
            await package_image(
                tar_file, gzip_file, cancel_event,
                on_progress=package_progress.report,
            )
            if cancel_event.is_set():
                raise JobCancelled("任务已取消")
            # 压缩完成后删除未压缩 tar，降低磁盘峰值与后续上传占用
            try:
                os.remove(tar_file)
            except OSError:
                pass

            update_job(
                job_id,
                status="CHECKSUM",
                progress="正在计算 SHA256 0%",
                percent=c_base,
            )
            checksum_progress = StageProgress(
                job_id, "CHECKSUM", c_base, c_end - c_base, "正在计算 SHA256"
            )
            digest = await asyncio.to_thread(
                sha256_file, gzip_file, checksum_progress.report, cancel_event
            )
            size = os.path.getsize(gzip_file)
            if cancel_event.is_set():
                raise JobCancelled("任务已取消")

            # 压缩包转存到持久化导出目录（默认保留 30 天，可在“导出列表”下载）
            artifact = store_artifact(job_id, image, gzip_file, digest)
            archive_file = artifact_abs_path(artifact["rel_path"])

            update_job(
                job_id,
                status="UPLOADING",
                progress="正在上传镜像 0%",
                percent=u_base,
                sha256=digest,
                file_size=size,
            )
            upload_progress = StageProgress(
                job_id, "UPLOADING", u_base, u_end - u_base, "正在上传镜像"
            )
            result = await upload_file(
                archive_file, image, job_id, cancel_event,
                on_progress=upload_progress.report,
            )

            update_job(
                job_id,
                status="SUCCESS",
                progress="上传完成",
                percent=100,
                upload_result=result,
            )
            logger.info("任务 %s 成功: %s (%s bytes)", job_id, image, size)

        except JobCancelled:
            update_job(job_id, status="CANCELLED", progress="任务已取消", error="")
            logger.info("任务 %s 已取消", job_id)
        except asyncio.CancelledError:
            # 服务停止：保持任务在运行态，由下次启动的 _recover 重新排队
            raise
        except Exception as exc:
            update_job(
                job_id,
                status="FAILED",
                progress="任务失败",
                error=str(exc)[:5000],
            )
            logger.exception("任务 %s 失败: %s", job_id, exc)
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            self._cancel_events.pop(job_id, None)
            self._tasks.pop(job_id, None)
            self.wake()

    async def cancel(self, job_id: str) -> tuple[dict | None, str | None]:
        job = get_job(job_id)
        if not job:
            return None, "not_found"
        if job["status"] in TERMINAL_STATUSES:
            return job, "terminal"
        if job_id in self._cancel_events:
            self._cancel_events[job_id].set()
            update_job(job_id, progress="正在取消任务")
            return get_job(job_id), None
        if job["status"] == "PENDING":
            update_job(job_id, status="CANCELLED", progress="任务已取消", error="")
            return get_job(job_id), None
        return job, "terminal"

    async def wait_idle(self, timeout: float = 10.0) -> bool:
        """测试辅助：等待当前任务清空。"""
        deadline = asyncio.get_event_loop().time() + timeout
        while self._tasks:
            if asyncio.get_event_loop().time() > deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    @property
    def active_jobs(self) -> list[str]:
        return list(self._tasks.keys())


worker_pool = WorkerPool()


async def enqueue_job(image: str) -> str:
    job_id = str(uuid.uuid4())
    create_job(job_id, image)
    worker_pool.wake()
    return job_id


async def execute_job(job_id: str, image: str):
    """兼容旧接口：直接执行单个任务（不经队列）。"""
    cancel_event = asyncio.Event()
    await worker_pool._run_job(job_id, image, cancel_event)


__all__ = [
    "ACTIVE_STATUSES",
    "StageProgress",
    "worker_pool",
    "enqueue_job",
    "execute_job",
    "sha256_file",
]
