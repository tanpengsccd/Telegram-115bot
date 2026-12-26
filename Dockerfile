ARG BASE_IMAGE=115bot:base

FROM node:22-alpine AS themes-builder
WORKDIR /build/web-themes
COPY ./web-themes/package.json ./web-themes/package-lock.json* ./
RUN npm install --no-audit --no-fund
COPY ./web-themes ./
RUN npm run build:all

FROM ${BASE_IMAGE}
LABEL authors="qiqiandfei"

# 统一容器代码布局，彻底消除 `/` 进入 PYTHONPATH 与 `/.dockerenv` 强绑定
WORKDIR /srv/app

# 复制 app 下全部后端代码与配置模板
COPY ./app /srv/app/app

# 复制多阶段构建产出的官方预置皮肤（obsidian-prism / emerald-command）；用户外部皮肤持久化于 /config/themes/
COPY --from=themes-builder /build/app/web/themes /srv/app/app/web/themes

ENV PYTHONPATH="/srv/app:/srv/app/app" \
    DATA_DIR="/config" \
    TEMP_DIR="/tmp" \
    APP_DIR="/srv/app/app"

EXPOSE 8115

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8115/api/v1/health', timeout=4)" || exit 1

CMD ["python", "-m", "app.115bot"]
