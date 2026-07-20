FROM mcr.microsoft.com/playwright/python:v1.58.0-noble

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# 只安装生产依赖;requirements-dev.txt (pytest 等) 不进镜像
COPY requirements.txt ./
RUN pip install --no-cache-dir --break-system-packages -r requirements.txt

COPY src ./src
COPY config.example.yaml ./config.example.yaml
COPY docker-entrypoint.sh ./docker-entrypoint.sh
COPY templates ./templates
COPY static ./static

# 基础镜像自带 pwuser (uid=1000);把 /app 与 data 目录属主交给它,再切用户
RUN mkdir -p /app/data \
    && chmod +x /app/docker-entrypoint.sh \
    && chown -R pwuser:pwuser /app

USER pwuser

ENTRYPOINT ["/app/docker-entrypoint.sh"]
EXPOSE 8080

CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "4", "--timeout", "180", "--access-logfile", "-", "--error-logfile", "-", "wsgi:app"]
