# syntax=docker/dockerfile:1

# ── Stage 1: 构建双官方 Web 皮肤（obsidian-prism / emerald-command） ──
FROM node:22-alpine AS themes-builder
WORKDIR /build/web-themes
COPY ./web-themes/package.json ./web-themes/package-lock.json* ./
RUN npm ci --no-audit --no-fund || npm install --no-audit --no-fund
COPY ./web-themes ./
RUN npm run build:all

# ── Stage 2: 自包含 Python 3.13 运行时镜像（开箱即用，无需预先构建本地 115bot:base） ──
FROM python:3.13-slim AS runtime
LABEL org.opencontainers.image.title="Telegram-115Bot" \
      org.opencontainers.image.description="Telegram-115Bot Enhanced Edition (TG Bot + Dual-Theme Web Console + 25-Tool MCP Server)"

ARG INSTALL_PLAYWRIGHT=false
ARG APP_BUILD_CHANNEL=stable
ARG APP_GIT_COMMIT=unknown

# 统一容器代码布局，彻底消除 `/` 进入 PYTHONPATH 与 `/.dockerenv` 强绑定
WORKDIR /srv/app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH="/srv/app:/srv/app/app" \
    DATA_DIR="/config" \
    TEMP_DIR="/tmp" \
    APP_DIR="/srv/app/app" \
    WEB_PORT="8115" \
    APP_BUILD_CHANNEL="${APP_BUILD_CHANNEL}" \
    APP_GIT_COMMIT="${APP_GIT_COMMIT}" \
    PLAYWRIGHT_BROWSERS_PATH="/ms-playwright" \
    PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD="1"

# 安装基础系统依赖与压缩包解析支持（RAR4/RAR5/7z/AES-ZIP）
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    fonts-liberation \
    7zip \
    unar \
    && rm -rf /var/lib/apt/lists/*

# 安装 Python 运行依赖
COPY requirements.txt /srv/app/requirements.txt
RUN pip install --upgrade pip --no-cache-dir && \
    pip install -r /srv/app/requirements.txt --no-cache-dir

# 可选安装 Playwright Chromium（默认 false 以加速常规构建；需浏览器能力时传 --build-arg INSTALL_PLAYWRIGHT=true）
RUN if [ "${INSTALL_PLAYWRIGHT}" = "true" ]; then \
        PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=0 playwright install chromium --with-deps && \
        find /ms-playwright -name "*.log" -delete && \
        find /ms-playwright -name "*.tmp" -delete; \
    fi

# 复制 app 下全部后端代码与配置模板
COPY ./app /srv/app/app

# 复制多阶段构建产出的官方预置皮肤（obsidian-prism / emerald-command）；用户外部皮肤持久化于 /config/themes/
COPY --from=themes-builder /build/app/web/themes /srv/app/app/web/themes

EXPOSE 8115

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8115/api/v1/health', timeout=4)" || exit 1

CMD ["python", "-m", "app.115bot"]
