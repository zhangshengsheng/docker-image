FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        skopeo \
        ca-certificates \
        gzip \
        curl && \
    rm -rf /var/lib/apt/lists/*

# 静态 Docker CLI：挂载宿主机 /var/run/docker.sock 时可调用宿主机 Docker
ARG DOCKER_CLI_VERSION=27.3.1
RUN set -eux; \
    case "$(dpkg --print-architecture)" in \
        amd64) DOCKER_ARCH=x86_64 ;; \
        arm64) DOCKER_ARCH=aarch64 ;; \
        *) echo "unsupported arch"; exit 1 ;; \
    esac; \
    curl -fsSL "https://download.docker.com/linux/static/stable/${DOCKER_ARCH}/docker-${DOCKER_CLI_VERSION}.tgz" -o /tmp/docker.tgz; \
    tar -xzf /tmp/docker.tgz -C /tmp --strip-components=1 docker/docker; \
    install -m 0755 /tmp/docker /usr/local/bin/docker; \
    rm -f /tmp/docker.tgz /tmp/docker; \
    docker --version

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN useradd --system --uid 10001 --create-home appuser && \
    mkdir -p /data/jobs && \
    chown -R appuser:appuser /app /data

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=3).status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
