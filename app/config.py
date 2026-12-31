from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # ---- 上传目标 ----
    upload_url: str = ""
    upload_token: str = ""
    upload_retries: int = 3

    # ---- 运行参数 ----
    data_dir: str = "/data"
    max_concurrent: int = 2
    download_timeout: int = 7200
    upload_timeout: int = 7200

    # ---- TAR 包与镜像保留策略 ----
    # TAR 包保留天数，到期后由后台任务自动清理
    artifact_retention_days: int = 30
    # 过期 TAR 包清理检查间隔（分钟）
    artifact_cleanup_interval_minutes: int = 60
    # 镜像未使用超过该天数后视为“不用的镜像”
    image_unused_retention_days: int = 180
    # 未使用镜像清理周期（天），默认半年清理一次
    image_cleanup_interval_days: int = 180

    # ---- 镜像来源与限制 ----
    # 为 true 时改用宿主机 Docker（挂载 /var/run/docker.sock）执行 docker pull/save，
    # 此时多架构相关配置不生效，拉取的是宿主机架构镜像
    use_host_docker: bool = False
    allowed_registries: str = "docker.io,ghcr.io,quay.io"
    registry_authfile: str = ""
    multi_arch: bool = True
    fallback_single_arch: bool = True
    min_free_disk_mb: int = 1024
    max_image_size_gb: float = 20.0

    # ---- 登录鉴权 ----
    auth_username: str = "admin"
    auth_password: str = "admin123"
    session_secret: str = ""
    session_ttl_hours: int = 12
    cookie_secure: bool = False
    login_max_attempts: int = 3
    login_lock_hours: int = 24
    captcha_ttl_seconds: int = 300
    # 可选：供自动化脚本使用的 Bearer Token，留空则禁用
    api_token: str = ""
    # 部署在可信反向代理后方时开启，从 X-Forwarded-For 取客户端 IP
    trust_proxy_headers: bool = False

    log_level: str = "INFO"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
