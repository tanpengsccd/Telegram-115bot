#!/usr/bin/env bash
set -euo pipefail

# Telegram-115Bot 本地镜像构建脚本
# 默认使用自包含多阶段 Dockerfile 快速构建（无需预建基础镜像）：
#   bash build.sh                    -> 构建轻量镜像 telegram-115bot:local (INSTALL_PLAYWRIGHT=false)
#   bash build.sh --with-playwright  -> 构建含 Playwright Chromium 完整镜像
#   bash build.sh --base             -> 仅预构建含 Playwright 的基础镜像 telegram-115bot:base (Dockerfile.base)

IMAGE_TAG="${IMAGE_TAG:-telegram-115bot:local}"
BASE_IMAGE_TAG="${BASE_IMAGE_TAG:-telegram-115bot:base}"
INSTALL_PLAYWRIGHT="${INSTALL_PLAYWRIGHT:-false}"
BUILD_BASE_ONLY="false"

for arg in "$@"; do
    case "$arg" in
        --with-playwright)
            INSTALL_PLAYWRIGHT="true"
            ;;
        --base)
            BUILD_BASE_ONLY="true"
            ;;
        -h|--help)
            echo "用法: bash build.sh [--with-playwright] [--base]"
            echo "  默认                 使用自包含 Dockerfile 构建 ${IMAGE_TAG} (INSTALL_PLAYWRIGHT=false)"
            echo "  --with-playwright    开启 INSTALL_PLAYWRIGHT=true 安装 Playwright Chromium"
            echo "  --base               单独构建预置 Playwright 基础镜像 ${BASE_IMAGE_TAG} (Dockerfile.base)"
            exit 0
            ;;
        *)
            echo "未知参数: $arg" >&2
            exit 1
            ;;
    esac
done

if [ "${BUILD_BASE_ONLY}" = "true" ]; then
    echo "Building Playwright base image (${BASE_IMAGE_TAG})..."
    docker build -f Dockerfile.base -t "${BASE_IMAGE_TAG}" .
    echo "Base image build completed: ${BASE_IMAGE_TAG}"
    docker images "${BASE_IMAGE_TAG}" || true
    exit 0
fi

# 自动提取当前 Git 分支与短哈希，注入构建期版本元信息
DETECTED_BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo "")"
if [ -n "${APP_BUILD_CHANNEL:-}" ]; then
    BUILD_CHANNEL="${APP_BUILD_CHANNEL}"
elif [ "${DETECTED_BRANCH}" = "main" ] || [ "${DETECTED_BRANCH}" = "master" ] || [ -z "${DETECTED_BRANCH}" ] || [ "${DETECTED_BRANCH}" = "HEAD" ]; then
    BUILD_CHANNEL="stable"
else
    BUILD_CHANNEL="${DETECTED_BRANCH}"
fi

GIT_COMMIT="${APP_GIT_COMMIT:-$(git rev-parse --short=7 HEAD 2>/dev/null || echo "unknown")}"

echo "Building self-contained image (${IMAGE_TAG})..."
echo "  INSTALL_PLAYWRIGHT=${INSTALL_PLAYWRIGHT}"
echo "  APP_BUILD_CHANNEL=${BUILD_CHANNEL}"
echo "  APP_GIT_COMMIT=${GIT_COMMIT}"

docker build \
    -f Dockerfile \
    --build-arg "INSTALL_PLAYWRIGHT=${INSTALL_PLAYWRIGHT}" \
    --build-arg "APP_BUILD_CHANNEL=${BUILD_CHANNEL}" \
    --build-arg "APP_GIT_COMMIT=${GIT_COMMIT}" \
    -t "${IMAGE_TAG}" \
    .

echo "Build completed successfully: ${IMAGE_TAG}"
docker images "${IMAGE_TAG}" || true
