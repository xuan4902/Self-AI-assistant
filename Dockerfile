# 纯 Python FastAPI 运行镜像：固定次版本和多平台 manifest digest、非 root、带健康检查。
# digest 通过已配置的 Docker 镜像站实测获取；升级基础镜像时必须同步更新。

FROM python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ARG PIP_INDEX_URL=https://pypi.org/simple

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    AGI_CONFIG=/app/config/config.docker.yaml \
    EMBEDDING_LOCAL_MODEL=/app/models/bge-small-zh-v1.5

WORKDIR /app

COPY python/pyproject.toml /app/python/pyproject.toml
COPY python/app /app/python/app
RUN PIP_INDEX_URL="${PIP_INDEX_URL}" PIP_DEFAULT_TIMEOUT=60 \
    python -m pip install --no-cache-dir "/app/python[infra,embedding]"

COPY config /app/config

# 本地向量模型随镜像提供，运行时不访问 HuggingFace；模型文件不进入 Git。
COPY python/.models/bge-small-zh-v1.5 /app/models/bge-small-zh-v1.5

RUN useradd --create-home --uid 10001 agi \
    && mkdir -p /app/.data \
    && chown -R agi:agi /app

USER agi

EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/healthz', timeout=3)"

CMD ["python", "-m", "uvicorn", "app.main:create_default_app", "--factory", "--app-dir", "/app/python", "--host", "0.0.0.0", "--port", "8090"]
