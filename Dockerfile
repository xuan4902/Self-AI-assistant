# Python FastAPI 运行镜像；Go 源码仅保留为迁移对照。

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AGI_CONFIG=/app/config/config.docker.yaml

WORKDIR /app

COPY python/pyproject.toml /app/python/pyproject.toml
COPY python/app /app/python/app
RUN python -m pip install --no-cache-dir "/app/python[infra]"

COPY config /app/config

EXPOSE 8090

CMD ["python", "-m", "uvicorn", "app.main:create_default_app", "--factory", "--app-dir", "/app/python", "--host", "0.0.0.0", "--port", "8090"]
