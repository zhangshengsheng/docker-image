import asyncio
import gzip
import os
import time
from typing import Callable

from app.errors import JobCancelled


def _compress(
    source: str,
    target: str,
    on_progress: Callable[[int, int], None] | None = None,
    cancel_event: asyncio.Event | None = None,
):
    total = os.path.getsize(source)
    done = 0
    last_report = 0.0

    with open(source, "rb") as src:
        with open(target, "wb") as raw:
            with gzip.GzipFile(
                fileobj=raw,
                mode="wb",
                compresslevel=1,
                mtime=0,
            ) as dst:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise JobCancelled("任务已取消")
                    chunk = src.read(8 * 1024 * 1024)
                    if not chunk:
                        break
                    dst.write(chunk)
                    done += len(chunk)
                    if on_progress is not None:
                        now = time.monotonic()
                        if now - last_report >= 0.4:
                            last_report = now
                            on_progress(done, total)

    if on_progress is not None:
        on_progress(total, total)


async def package_image(
    tar_file: str,
    gzip_file: str,
    cancel_event: asyncio.Event | None = None,
    on_progress: Callable[[int, int], None] | None = None,
):
    await asyncio.to_thread(_compress, tar_file, gzip_file, on_progress, cancel_event)
    return gzip_file
