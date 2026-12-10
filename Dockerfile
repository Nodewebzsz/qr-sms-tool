FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    HOST=0.0.0.0 \
    PORT=8765

WORKDIR /app

# 先安装依赖以充分利用 Docker 构建层缓存（补齐 Playwright Node 驱动所需的 libatomic1）
COPY requirements.txt ./
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 ca-certificates \
    && pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

# 使用非 root 用户运行服务，提升容器安全性
RUN useradd --create-home --shell /usr/sbin/nologin appuser \
    && chmod -R a+rX /ms-playwright

COPY app.py index.html ./
RUN chown -R appuser:appuser /app

USER appuser

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\", \"8765\")}/health', timeout=3)" || exit 1

CMD ["python", "app.py"]
