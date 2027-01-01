import asyncio
import logging
import os
from typing import Callable

import httpx

from app.config import settings
from app.errors import JobCancelled, UploadNotConfigured

logger = logging.getLogger("app.uploader")

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


class _ProgressFile:
    """包装文件对象，在 httpx 分块读取时统计已上传字节数，用于展示上传进度。"""

    def __init__(self, fileobj, total: int, on_progress: Callable[[int, int], None] | None):
        self._file = fileobj
        self._total = total
        self._pos = 0
        self._on_progress = on_progress

    def read(self, size: int = -1) -> bytes:
        data = self._file.read(size)
        if data:
            self._pos += len(data)
            if self._on_progress is not None:
                try:
                    self._on_progress(self._pos, self._total)
                except Exception:
                    pass
        return data

    def seek(self, offset: int, whence: int = 0):
        result = self._file.seek(offset, whence)
        if offset == 0 and whence == 0:
            self._pos = 0
        return result

    def tell(self) -> int:
        return self._file.tell()

    def fileno(self) -> int:
        return self._file.fileno()

    def __getattr__(self, name):
        return getattr(self._file, name)


def _parse_response(response: httpx.Response) -> dict:
    try:
        return response.json()
    except ValueError:
        return {
            "http_status": response.status_code,
            "response_text": response.text[:2000],
        }


async def upload_file(
    file_path: str,
    image: str,
    job_id: str,
    cancel_event: asyncio.Event | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> dict:
    if not settings.upload_url.strip():
        raise UploadNotConfigured("未配置 UPLOAD_URL，无法上传镜像")

    headers = {"Idempotency-Key": job_id}
    if settings.upload_token:
        try:
            settings.upload_token.encode("ascii")
        except UnicodeEncodeError:
            raise RuntimeError(
                "UPLOAD_TOKEN 含有中文等非 ASCII 字符（可能还是 .env.example 里的占位符），"
                "HTTP 请求头无法发送，请改成上传接收端提供的真实令牌"
            )
        headers["Authorization"] = f"Bearer {settings.upload_token}"

    timeout = httpx.Timeout(
        connect=30,
        read=settings.upload_timeout,
        write=settings.upload_timeout,
        pool=30,
    )

    attempts = max(1, settings.upload_retries)
    delay = 2.0
    last_error: Exception | None = None
    total_size = os.path.getsize(file_path)

    for attempt in range(1, attempts + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelled("任务已取消")

        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                with open(file_path, "rb") as raw_file:
                    file_obj = (
                        _ProgressFile(raw_file, total_size, on_progress)
                        if on_progress is not None
                        else raw_file
                    )
                    response = await client.post(
                        settings.upload_url,
                        headers=headers,
                        data={"job_id": job_id, "image": image},
                        files={
                            "file": (
                                os.path.basename(file_path),
                                file_obj,
                                "application/gzip",
                            )
                        },
                    )

            if response.status_code in RETRYABLE_STATUS:
                raise httpx.HTTPStatusError(
                    f"服务端返回 {response.status_code}",
                    request=response.request,
                    response=response,
                )

            response.raise_for_status()
            return _parse_response(response)

        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            last_error = exc
            if attempt >= attempts:
                break
            logger.warning(
                "任务 %s 上传失败（第 %s/%s 次），%.0f 秒后重试: %s",
                job_id, attempt, attempts, delay, exc,
            )
            if cancel_event is not None:
                try:
                    await asyncio.wait_for(cancel_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                else:
                    raise JobCancelled("任务已取消")
            else:
                await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    raise RuntimeError(f"上传失败（已重试 {attempts} 次）: {last_error}")
