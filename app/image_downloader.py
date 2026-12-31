import asyncio
import json
import os
import re
from typing import Callable

from app.config import settings
from app.errors import JobCancelled

SKOPEO = "skopeo"
DOCKER = "docker"


def normalize_image(image: str) -> str:
    image = (image or "").strip()

    if not image or any(c.isspace() for c in image):
        raise ValueError("镜像名称不能为空或包含空白字符")
    if image.startswith("-") or "://" in image:
        raise ValueError("镜像名称格式不合法")
    if not re.fullmatch(r"[A-Za-z0-9._/:@+-]+", image):
        raise ValueError("镜像名称包含不支持的字符")
    if len(image) > 512:
        raise ValueError("镜像名称过长")

    # 先按原始名称判断 Registry：只有首段包含 "." 或 ":" 或为 localhost 才是 Registry
    registries = {
        x.strip().lower()
        for x in settings.allowed_registries.split(",")
        if x.strip()
    }
    parts = image.split("/")
    if len(parts) > 1 and (
        "." in parts[0] or ":" in parts[0] or parts[0] == "localhost"
    ):
        registry = parts[0].lower()
    else:
        registry = "docker.io"

    if registry not in registries:
        raise ValueError(f"Registry 不在允许列表中: {registry}")

    last = image.rsplit("/", 1)[-1]
    if ":" not in last and "@" not in last:
        image += ":latest"

    return image


def _authfile_args() -> list[str]:
    if settings.registry_authfile and os.path.isfile(settings.registry_authfile):
        return ["--authfile", settings.registry_authfile]
    return []


def _build_command(image_ref: str, output_file: str, all_platforms: bool) -> list[str]:
    command = [SKOPEO, "copy"]
    if all_platforms:
        command.append("--all")
    command += [
        "--retry-times", "3",
        "--src-tls-verify=true",
        "--dest-tls-verify=true",
    ]
    command += _authfile_args()
    command += [
        f"docker://{image_ref}",
        f"docker-archive:{output_file}:{image_ref}",
    ]
    return command


def _repo_of(image_ref: str) -> str:
    """去掉 tag / digest，得到仓库名。"""
    base = image_ref.split("@", 1)[0]
    last = base.rsplit("/", 1)[-1]
    if ":" in last:
        base = base[: len(base) - len(last)] + last.split(":", 1)[0]
    return base


# ---------------------------------------------------------------------------
# 进度估算：读取 manifest 中各层大小之和
# ---------------------------------------------------------------------------

async def _inspect_raw(ref: str, timeout: float = 25.0) -> dict | None:
    command = [SKOPEO, "inspect", "--raw"] + _authfile_args() + [f"docker://{ref}"]
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return None
    if process.returncode != 0:
        return None
    try:
        return json.loads(stdout.decode("utf-8", errors="replace"))
    except ValueError:
        return None


def _manifest_bytes(manifest: dict) -> int:
    total = 0
    for layer in manifest.get("layers", []) or []:
        try:
            total += int(layer.get("size") or 0)
        except (TypeError, ValueError):
            pass
    config = manifest.get("config")
    if isinstance(config, dict):
        try:
            total += int(config.get("size") or 0)
        except (TypeError, ValueError):
            pass
    return total


async def estimate_download_size(image_ref: str, multi_arch: bool) -> int | None:
    """估算下载总量（字节）：所有平台 list 的 layers + config 大小之和。

    失败返回 None（前端显示不确定进度），不影响下载本身。
    """
    raw = await _inspect_raw(image_ref)
    if not isinstance(raw, dict):
        return None

    if "manifests" not in raw:
        total = _manifest_bytes(raw)
        return total or None

    if not multi_arch:
        # 降级单架构时无法预知具体平台，跳过估算
        return None

    descriptors = []
    for desc in (raw.get("manifests") or [])[:16]:
        platform = desc.get("platform") or {}
        if platform.get("architecture") in ("unknown", "") or platform.get("os") in ("unknown", ""):
            continue
        if desc.get("digest"):
            descriptors.append(desc["digest"])
    if not descriptors:
        return None

    repo = _repo_of(image_ref)
    results = await asyncio.gather(
        *(_inspect_raw(f"{repo}@{digest}") for digest in descriptors),
        return_exceptions=True,
    )
    total = 0
    for manifest in results:
        if isinstance(manifest, dict) and "layers" in manifest:
            total += _manifest_bytes(manifest)
    return total or None


# ---------------------------------------------------------------------------
# 子进程执行
# ---------------------------------------------------------------------------

async def _run_process(
    command: list[str],
    timeout: int,
    cancel_event: asyncio.Event | None,
    env: dict | None = None,
) -> tuple[int, str, str]:
    """执行子进程，支持超时与取消，返回 (returncode, stdout, stderr)。"""
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except FileNotFoundError as exc:
        if command[0] == SKOPEO:
            raise RuntimeError("未找到 skopeo 命令，请确认运行环境已安装 skopeo") from exc
        raise RuntimeError(f"未找到命令 {command[0]}，请确认运行环境已安装") from exc

    comm_task = asyncio.create_task(process.communicate())
    wait_set = {comm_task}
    cancel_task = None
    if cancel_event is not None:
        cancel_task = asyncio.create_task(cancel_event.wait())
        wait_set.add(cancel_task)

    try:
        done, _ = await asyncio.wait(
            wait_set,
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )

        if cancel_task is not None and cancel_task in done and cancel_task.result():
            process.kill()
            await process.wait()
            comm_task.cancel()
            raise JobCancelled("任务已取消")

        if comm_task not in done:
            process.kill()
            await process.wait()
            comm_task.cancel()
            raise RuntimeError("镜像下载超时")

        stdout, stderr = comm_task.result()
        return (
            process.returncode or 0,
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
        )
    finally:
        if cancel_task is not None:
            cancel_task.cancel()
        if not comm_task.done():
            comm_task.cancel()


async def _run_skopeo(
    command: list[str],
    timeout: int,
    cancel_event: asyncio.Event | None,
    env: dict | None = None,
) -> tuple[int, str]:
    rc, _stdout, stderr = await _run_process(command, timeout, cancel_event, env)
    return rc, stderr


def _is_multi_arch_unsupported(stderr: str) -> bool:
    low = stderr.lower()
    if "manifest list" not in low and "manifestlist" not in low and "oci index" not in low:
        return False
    return "not supported" in low or "unsupported" in low or "does not support" in low


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


async def _watch_download_progress(
    work_dir: str,
    expected_ref: dict,
    stop_event: asyncio.Event,
    on_progress: Callable[[int, int | None], None],
):
    while not stop_event.is_set():
        try:
            on_progress(_dir_size(work_dir), expected_ref.get("value"))
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=0.5)
        except asyncio.TimeoutError:
            pass


async def _copy(
    image_ref: str,
    output_file: str,
    work_dir: str,
    all_platforms: bool,
    cancel_event: asyncio.Event | None,
    on_progress: Callable[[int, int | None], None] | None,
) -> tuple[int, str]:
    tmp_dir = os.path.join(work_dir, "_skopeo_tmp")
    try:
        os.makedirs(tmp_dir, exist_ok=True)
    except OSError:
        tmp_dir = work_dir

    env = os.environ.copy()
    env["TMPDIR"] = tmp_dir
    env["TMP"] = tmp_dir

    if on_progress is None:
        return await _run_skopeo(
            _build_command(image_ref, output_file, all_platforms),
            max(1, settings.download_timeout),
            cancel_event,
            env,
        )

    expected_ref: dict = {"value": None}
    stop_event = asyncio.Event()

    async def _estimate():
        try:
            size = await estimate_download_size(image_ref, all_platforms)
            if size:
                expected_ref["value"] = size
        except Exception:
            pass

    estimate_task = asyncio.create_task(_estimate())
    watch_task = asyncio.create_task(
        _watch_download_progress(work_dir, expected_ref, stop_event, on_progress)
    )
    try:
        return await _run_skopeo(
            _build_command(image_ref, output_file, all_platforms),
            max(1, settings.download_timeout),
            cancel_event,
            env,
        )
    finally:
        stop_event.set()
        estimate_task.cancel()
        watch_task.cancel()
        await asyncio.gather(estimate_task, watch_task, return_exceptions=True)


# ---------------------------------------------------------------------------
# 宿主机 Docker 模式：docker pull + docker save（挂载 /var/run/docker.sock）
# ---------------------------------------------------------------------------

async def _docker_inspect(
    image_ref: str, cancel_event: asyncio.Event | None
) -> tuple[str | None, int | None]:
    """返回 (镜像 ID, 解压后大小)。失败返回 (None, None)。"""
    command = [DOCKER, "image", "inspect", "--format", "{{.Id}} {{.Size}}", image_ref]
    try:
        rc, stdout, _stderr = await _run_process(command, 30, cancel_event)
    except RuntimeError:
        return None, None
    if rc != 0:
        return None, None
    parts = stdout.strip().split()
    if len(parts) != 2:
        return None, None
    try:
        return parts[0], int(parts[1])
    except ValueError:
        return None, None


async def _watch_file_progress(
    path: str,
    total: int | None,
    stop_event: asyncio.Event,
    on_progress: Callable[[int, int | None], None],
):
    while not stop_event.is_set():
        try:
            if os.path.isfile(path):
                on_progress(os.path.getsize(path), total)
        except OSError:
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=0.5)
        except asyncio.TimeoutError:
            pass


async def _download_with_host_docker(
    image_ref: str,
    output_file: str,
    cancel_event: asyncio.Event | None,
    on_progress: Callable[[int, int | None], None] | None,
) -> str:
    try:
        os.remove(output_file)
    except OSError:
        pass
    if cancel_event is not None and cancel_event.is_set():
        raise JobCancelled("任务已取消")

    timeout = max(1, settings.download_timeout)

    # 1) 拉取到宿主机 Docker（复用宿主机 docker login 凭据与镜像存储）
    rc, _stdout, stderr = await _run_process(
        [DOCKER, "pull", image_ref], timeout, cancel_event
    )
    if rc != 0:
        raise RuntimeError("Docker 拉取镜像失败: " + stderr.strip()[-5000:])
    if cancel_event is not None and cancel_event.is_set():
        raise JobCancelled("任务已取消")

    image_id, size = await _docker_inspect(image_ref, cancel_event)
    target = image_id or image_ref

    if on_progress is not None:
        on_progress(0, size)

    # 2) 导出为 docker-archive tar，按输出文件增长汇报进度
    stop_event = asyncio.Event()
    watcher = None
    if on_progress is not None:
        watcher = asyncio.create_task(
            _watch_file_progress(output_file, size, stop_event, on_progress)
        )
    try:
        rc, _stdout, stderr = await _run_process(
            [DOCKER, "save", "-o", output_file, target], timeout, cancel_event
        )
    finally:
        stop_event.set()
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    if rc != 0:
        raise RuntimeError("Docker 导出镜像失败: " + stderr.strip()[-5000:])
    if not os.path.isfile(output_file) or os.path.getsize(output_file) == 0:
        raise RuntimeError("镜像归档文件未生成")

    if on_progress is not None:
        size_now = os.path.getsize(output_file)
        on_progress(size_now, size or size_now)
    return output_file


async def download_image(
    image: str,
    output_file: str,
    cancel_event: asyncio.Event | None = None,
    on_progress: Callable[[int, int | None], None] | None = None,
) -> str:
    image_ref = normalize_image(image)
    work_dir = os.path.dirname(os.path.abspath(output_file))

    # 挂载宿主机 Docker socket 时，直接使用宿主机 Docker 拉取并导出镜像
    if settings.use_host_docker:
        return await _download_with_host_docker(
            image_ref, output_file, cancel_event, on_progress
        )

    use_all = settings.multi_arch
    if use_all:
        rc, stderr = await _copy(
            image_ref, output_file, work_dir, True, cancel_event, on_progress
        )
        if rc != 0 and settings.fallback_single_arch and _is_multi_arch_unsupported(stderr):
            # docker-archive 目标不支持多平台索引时，降级为当前架构单镜像
            try:
                os.remove(output_file)
            except OSError:
                pass
            use_all = False
            rc, stderr = await _copy(
                image_ref, output_file, work_dir, False, cancel_event, on_progress
            )
    else:
        rc, stderr = await _copy(
            image_ref, output_file, work_dir, False, cancel_event, on_progress
        )

    if rc != 0:
        raise RuntimeError(
            "Skopeo 下载失败: " + stderr.strip()[-5000:]
        )

    if not os.path.isfile(output_file) or os.path.getsize(output_file) == 0:
        raise RuntimeError("镜像归档文件未生成")

    return output_file
