# Docker Image Transfer

独立的 Docker 镜像搬运服务：从 Docker Hub / GHCR / 私有 Registry 下载镜像，转换为 Docker Archive，gzip 压缩，计算 SHA256，通过 HTTP multipart 上传到目标服务器，并记录任务结果。

服务运行在普通 Docker 容器中，**不需要 Docker Engine、Docker Socket 或 privileged 权限**。

## 功能特性

- 创建镜像搬运任务（API + Web 控制台），任务状态全程可查询
- **实时可视化进度**：下载总量估算与已接收字节、压缩进度、SHA256 进度、上传字节进度，统一换算为 0–100% 总进度并在列表、镜像列表、详情弹窗中展示
- 使用 Skopeo 直接访问 Registry，无需本地 Docker Daemon
- 支持多架构（`--all`）复制；目标归档格式不支持多平台索引时自动降级为单架构
- Docker Archive → `.tar.gz` 流式压缩（gzip level 1，优先速度）
- SHA256 校验、文件大小记录
- HTTP multipart 上传，支持 Bearer Token、`Idempotency-Key` 与指数退避重试
- **镜像列表**：按镜像名聚合任务数、TAR 包数量、占用空间、下载次数、最近状态与最近使用时间
- **导出列表（TAR 包）**：生成的 `.tar.gz` 持久化保留，可在控制台直接下载或删除
- **自动清理**：TAR 包保留 30 天后自动清理；不用的镜像（180 天未使用）每半年清理一次
- SQLite 持久化任务；容器重启后未完成任务自动重新排队
- 并发限制、磁盘剩余空间检查、镜像大小上限、任务取消、临时文件清理
- **登录鉴权**：图形验证码 + 登录失败 IP 锁定（见下文）

## 登录安全策略

| 场景 | 行为 |
| --- | --- |
| 第 1 次登录失败 | 返回剩余可尝试次数，下一次登录开始**必须输入图形验证码** |
| 第 2 次登录失败 | 仍需验证码，剩余 1 次 |
| 第 3 次登录失败 | **锁定该 IP 地址 24 小时**（`LOCK_HOURS` 可配置），期间登录/验证码接口均返回 `423` |
| 登录成功 | 清除该 IP 的失败记录与锁定状态 |
| 锁定到期 | 失败计数清零，可重新登录（第 1 次无需验证码） |

- 验证码为服务端生成的 SVG（4 位字符，5 分钟有效，一次性使用，绑定 IP）
- 会话使用 HMAC-SHA256 签名的 HttpOnly Cookie，默认 12 小时有效
- 客户端 IP 默认取 TCP 连接地址；部署在可信反向代理后方时设置 `TRUST_PROXY_HEADERS=true` 读取 `X-Forwarded-For`
- 自动化调用可使用 `API_TOKEN`（`Authorization: Bearer <token>`），跳过登录流程

## 目录结构

```text
.
├── app/
│   ├── main.py              # FastAPI 路由、登录认证、页面
│   ├── config.py            # 环境变量配置
│   ├── database.py          # SQLite：任务、登录失败记录、验证码
│   ├── security.py          # 密码校验、会话签名、IP 锁定逻辑
│   ├── captcha.py           # SVG 图形验证码
│   ├── image_downloader.py  # Skopeo 镜像下载
│   ├── packager.py          # gzip 压缩
│   ├── uploader.py          # HTTP multipart 上传（含重试、上传进度）
│   ├── worker.py            # 持久化任务队列 Worker（各阶段进度汇总）
│   ├── artifacts.py         # TAR 包存储/清理、未使用镜像清理、后台 janitor
│   ├── errors.py
│   └── static/
│       ├── login.html       # 登录页（验证码 / 锁定倒计时）
│       └── index.html       # 任务控制台
├── Dockerfile
├── docker-compose.yml        # 生产部署（拉取 GHCR 镜像）
├── .env.example
├── requirements.txt
└── .github/workflows/docker-build.yml
```

## 快速开始

配置直接写在 `docker-compose.yml` 的 `environment:` 中（登录账号密码、上传地址与密钥）：

```bash
docker compose up -d        # 拉取 GHCR 上 CI 构建的镜像并启动
docker compose logs -f
```

> 数据目录在 `docker-compose.yml` 中挂载为 `/volume1/镜像:/data`（群晖路径，其他环境请改成本机路径）。
> 当前 compose 已挂载 `/var/run/docker.sock` 并设置 `USE_HOST_DOCKER=true`、`user: "0:0"`：任务通过宿主机 Docker 拉取并导出镜像，因此无需给 `/data` 单独 chown，也会复用宿主机上 `docker login` 过的私有仓库凭据（如需宿主机 root 的登录配置，可启用 `/root/.docker:/root/.docker:ro` 挂载）。
> 如需使用完整配置项，可改用 `.env`：把 `docker-compose.yml` 里的 `environment:` 换成 `env_file: [.env]`，再 `cp .env.example .env` 编辑。
> 更新版本：`docker compose pull && docker compose up -d`。

访问：

- 控制台：`http://服务器IP:8000/`（未登录自动跳转 `/login`），包含「任务列表 / 镜像列表 / 导出列表（TAR 包）」三个标签页
- 健康检查：`http://服务器IP:8000/api/v1/health`
- API 文档：`http://服务器IP:8000/docs`

## 使用 GitHub Actions 构建镜像

仓库已包含 `.github/workflows/docker-build.yml`：推送到 `main` 或打 `v*` 标签时，自动构建 `linux/amd64`、`linux/arm64` 双架构镜像并推送到 GHCR：

```text
ghcr.io/zhangshengsheng/docker-image:latest
ghcr.io/zhangshengsheng/docker-image:<git短SHA>
ghcr.io/zhangshengsheng/docker-image:<版本号>
```

首次发布后，在 GitHub 仓库页面 → Packages 中将该镜像包设置为 Public（或在使用端执行 `docker login ghcr.io`）。服务器上直接拉取运行：

```bash
docker pull ghcr.io/zhangshengsheng/docker-image:latest
docker run -d --name docker-image-transfer \
  --restart unless-stopped \
  -p 8000:8000 \
  --env-file .env \
  -v /volume1/docker/docker-image-transfer/data:/data \
  --memory 2g --cpus 2 \
  --security-opt no-new-privileges:true \
  ghcr.io/zhangshengsheng/docker-image:latest
```

## 配置说明（.env）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `UPLOAD_URL` | 空 | 上传接收端地址，留空时任务会在上传阶段失败 |
| `UPLOAD_TOKEN` | 空 | 上传鉴权 Bearer Token |
| `UPLOAD_RETRIES` | `3` | 上传失败重试次数（指数退避） |
| `DATA_DIR` | `/data` | 数据目录（SQLite 与任务临时文件） |
| `MAX_CONCURRENT` | `2` | 最大并发任务数 |
| `DOWNLOAD_TIMEOUT` | `7200` | 单任务下载超时（秒） |
| `UPLOAD_TIMEOUT` | `7200` | 单任务上传超时（秒） |
| `USE_HOST_DOCKER` | `false` | `true` 时挂载宿主机 `/var/run/docker.sock`，改用宿主机 Docker 执行 `docker pull` + `docker save`（复用宿主机 `docker login` 凭据；此时多架构配置不生效，只拉取宿主机架构，容器需以 root 运行） |
| `ALLOWED_REGISTRIES` | `docker.io,ghcr.io,quay.io` | Registry 白名单（逗号分隔） |
| `REGISTRY_AUTHFILE` | 空 | 私有仓库 Skopeo authfile 路径（只读挂载） |
| `MULTI_ARCH` | `true` | 是否复制多平台镜像索引 |
| `FALLBACK_SINGLE_ARCH` | `true` | 多架构归档不被支持时降级单架构 |
| `MIN_FREE_DISK_MB` | `1024` | 下载/压缩前要求的最小剩余磁盘 |
| `MAX_IMAGE_SIZE_GB` | `20` | 解压后 tar 归档大小上限，`0` 为不限 |
| `ARTIFACT_RETENTION_DAYS` | `30` | TAR 包保存天数，过期自动清理（默认一个月） |
| `ARTIFACT_CLEANUP_INTERVAL_MINUTES` | `60` | 过期 TAR 包清理检查间隔（分钟） |
| `IMAGE_UNUSED_RETENTION_DAYS` | `180` | 镜像超过该天数未使用即视为“不用的镜像”（默认半年） |
| `IMAGE_CLEANUP_INTERVAL_DAYS` | `180` | 不用的镜像清理周期（天），默认半年清理一次 |
| `AUTH_USERNAME` | `admin` | 登录用户名 |
| `AUTH_PASSWORD` | `admin123` | 登录密码（**务必修改**） |
| `SESSION_SECRET` | 空 | 会话签名密钥；留空由登录密码派生 |
| `SESSION_TTL_HOURS` | `12` | 登录会话有效期 |
| `COOKIE_SECURE` | `false` | HTTPS 部署时设为 `true` |
| `LOGIN_MAX_ATTEMPTS` | `3` | 触发 IP 锁定的连续失败次数 |
| `LOGIN_LOCK_HOURS` | `24` | IP 锁定时长（小时） |
| `CAPTCHA_TTL_SECONDS` | `300` | 验证码有效期 |
| `API_TOKEN` | 空 | 自动化调用 Token，留空禁用 |
| `TRUST_PROXY_HEADERS` | `false` | 位于可信反代后方时读取 `X-Forwarded-For` |
| `LOG_LEVEL` | `INFO` | 日志级别 |

## 进度可视化

任务接口返回 `percent`（0–100 的总进度）与 `progress`（当前阶段文字，含阶段内百分比与字节数）。各阶段区间：

| 阶段 | 总进度区间 | 进度来源 |
| --- | --- | --- |
| `DOWNLOADING` | 0 → 45% | 读取 manifest 各平台 layers + config 大小估算总量，实时统计任务目录中已接收字节（`已接收 / 估算总量`） |
| `PACKAGING` | 45 → 70% | gzip 流式压缩已读取字节 / tar 总大小 |
| `CHECKSUM` | 70 → 80% | 已计算 SHA256 字节 / 文件大小 |
| `UPLOADING` | 80 → 100% | httpx 分块读取文件时统计已发送字节 / 文件大小 |

- 下载阶段若无法估算总量（如降级单架构），进度条显示不确定动画并展示已接收字节数
- 控制台任务列表、镜像列表的最近任务、任务详情弹窗均展示进度条与百分比
- 进度写入做了节流（约 0.35 秒一次），避免高频写 SQLite

## 镜像列表、导出列表与自动清理

- **导出列表（TAR 包）**：任务完成压缩与 SHA256 后，`.tar.gz` 会从临时目录移动到 `/data/artifacts/<job_id>/` 持久保存，并登记到导出列表。
  - 控制台可直接「下载」（`GET /api/v1/artifacts/{artifact_id}/download`，记录下载次数与最近下载时间）或「删除」
  - 文件名格式：`<镜像名>_<任务短ID>.tar.gz`
  - 即使上传失败，只要打包完成，TAR 包仍会保留，可手动下载后在目标机器 `gunzip -c ... | docker load`
  - **保存 30 天后自动清理**：后台 janitor 默认每 60 分钟检查一次，删除到期文件及记录（`ARTIFACT_RETENTION_DAYS=30`）
- **镜像列表**：按镜像名聚合，展示最近状态/进度、任务数、TAR 包数量、占用空间、下载次数、最近使用时间。
  - 每次创建任务、下载 TAR 包都会刷新 `last_used_at`
  - **不用的镜像半年清理一次**：janitor 每 180 天执行一次（`IMAGE_CLEANUP_INTERVAL_DAYS=180`），删除超过 180 天未使用（`IMAGE_UNUSED_RETENTION_DAYS=180`）的镜像记录；历史任务记录会保留，仍有未过期 TAR 包的镜像不会被清理
  - 控制台提供「清理半年未用镜像」「清理过期 TAR」手动触发按钮

## API 调用

### 1. 登录（浏览器 / Cookie）

```bash
# 第 1 次登录（无需验证码）
curl -c cookie.txt -X POST "http://服务器IP:8000/api/v1/auth/login" \
  -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"你的密码"}'

# 失败后，先取验证码（返回 captcha_id 与 SVG 图片）
curl -s -b cookie.txt "http://服务器IP:8000/api/v1/auth/captcha"

# 第 2 次起必须带验证码
curl -c cookie.txt -X POST "http://服务器IP:8000/api/v1/auth/login" \
  -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"你的密码","captcha_id":"...","captcha_code":"AB3D"}'

# 使用会话 Cookie 创建任务
curl -b cookie.txt -X POST "http://服务器IP:8000/api/v1/jobs" \
  -H "Content-Type: application/json" \
  -d '{"image":"nginx:latest"}'
```

登录失败响应示例：

```json
{
  "detail": {
    "code": "INVALID_CREDENTIALS",
    "message": "用户名或密码错误，还可尝试 2 次，下次登录需要输入验证码",
    "remaining_attempts": 2,
    "captcha_required": true
  }
}
```

### 2. 自动化调用（API Token）

在 `.env` 中设置 `API_TOKEN=...` 后：

```bash
curl -X POST "http://服务器IP:8000/api/v1/jobs" \
  -H "Authorization: Bearer 你的API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"image":"nginx:latest"}'
```

### 3. 查询与控制

```bash
# 查询任务
curl -b cookie.txt "http://服务器IP:8000/api/v1/jobs/任务UUID"

# 查询任务列表
curl -b cookie.txt "http://服务器IP:8000/api/v1/jobs?limit=100"

# 取消任务
curl -b cookie.txt -X POST "http://服务器IP:8000/api/v1/jobs/任务UUID/cancel"

# 重试失败/已取消的任务（以相同镜像新建一个任务）
curl -b cookie.txt -X POST "http://服务器IP:8000/api/v1/jobs/任务UUID/retry"

# 删除单条任务记录（仅已结束任务，不影响 TAR 包）
curl -b cookie.txt -X DELETE "http://服务器IP:8000/api/v1/jobs/任务UUID"

# 批量清空失败/已取消的任务记录
curl -b cookie.txt -X POST "http://服务器IP:8000/api/v1/jobs/cleanup-failed"

# 镜像列表（聚合）
curl -b cookie.txt "http://服务器IP:8000/api/v1/images"

# 导出列表（TAR 包）
curl -b cookie.txt "http://服务器IP:8000/api/v1/artifacts"

# 下载 TAR 包
curl -b cookie.txt -OJ "http://服务器IP:8000/api/v1/artifacts/任务UUID/download"

# 删除某个 TAR 包
curl -b cookie.txt -X DELETE "http://服务器IP:8000/api/v1/artifacts/任务UUID"

# 手动触发清理（过期 TAR / 半年未用镜像）
curl -b cookie.txt -X POST "http://服务器IP:8000/api/v1/artifacts/cleanup"
curl -b cookie.txt -X POST "http://服务器IP:8000/api/v1/images/cleanup"
```

任务状态：`PENDING → DOWNLOADING → PACKAGING → CHECKSUM → UPLOADING → SUCCESS`，失败进入 `FAILED`，手动取消进入 `CANCELLED`。任务响应字段包含 `percent`（0–100）与 `progress`（含阶段百分比的中文进度描述）。

### 4. 目标机器导入

```bash
gunzip -c image.tar.gz | docker load
# 或
gzip -dc image.tar.gz | docker load
```

## 上传接收端约定

1. 接收 `POST multipart/form-data`
2. 文件字段名 `file`；普通字段 `job_id`、`image`；请求头 `Idempotency-Key: <job_id>`
3. 支持 `Authorization: Bearer <UPLOAD_TOKEN>`
4. 允许大文件上传，并配置合理的请求体大小与超时
5. 上传后返回文件 ID、文件大小、SHA256，例如：

```json
{
  "success": true,
  "file_id": "file-123456",
  "filename": "image.tar.gz",
  "size": 123456789,
  "sha256": "实际SHA256值"
}
```

6. 服务端先写临时文件，校验成功后再原子移动到正式目录

## 注意事项

### 多架构

`skopeo copy --all` 会复制源镜像索引中的全部平台。`docker-archive` 格式对多平台索引的支持取决于 Skopeo 版本与目标 Docker 存储后端；若目标不支持，服务会自动降级为单架构（`FALLBACK_SINGLE_ARCH=true`）。上线前请用 AMD64/ARM64 样例验证 `docker load` 后的平台清单（`docker image inspect <image> --format '{{.Architecture}}'`）。

### 磁盘空间

打包期间同时存在未压缩 TAR 与 `.tar.gz`。服务在压缩完成后立即删除 TAR，但仍需为并发任务预留足够空间。

### 反向代理

若通过 Nginx/Traefik 暴露服务：

- 设置 `TRUST_PROXY_HEADERS=true`，否则 IP 锁定会作用于代理 IP（所有用户一起被锁）
- 代理需允许大请求体（`client_max_body_size`），并延长上传超时
- 启用 HTTPS 并设置 `COOKIE_SECURE=true`

### 安全

- 不要把调用方指定的任意 Registry 或上传 URL 暴露给不受信用户，保持 Registry 白名单与固定 `UPLOAD_URL`
- 私有仓库使用只读凭据，通过 authfile 挂载，不要写进镜像地址或日志
- 修改默认密码与 `SESSION_SECRET`；控制板接口已做登录保护，`/docs` 如需隐藏可在反代层屏蔽
- 建议仅在受信网络或 VPN 内暴露服务
