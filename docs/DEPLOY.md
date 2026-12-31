[← 返回首页 README](../README.md)

# 部署与运维指南

## 1. 运行环境要求

- **Python**：推荐 **Python 3.12+ / 3.13**（支持 `p115client` 115 云端在线解压及最新依赖）。
- **可选系统工具**：如需解析 `.rar` 加密/非加密压缩包提取下载链接，宿主机/镜像内建议具备 `unrar` 或 `bsdtar`（Dockerfile 已集成常用解压依赖）。
- **网络**：宿主机可访问 115 开放平台 API；启用 Telegram Bot 时需连通 Telegram API（支持配置 HTTP/SOCKS5 代理）。

---

## 2. Docker Compose 部署（推荐，开箱即用）

仓库根目录的 [docker-compose.yaml](../docker-compose.yaml) 与 [Dockerfile](../Dockerfile) 已改为**自包含多阶段构建**（自动在构建期编译双官方 Web 皮肤并安装 Python 3.13 运行依赖），克隆仓库后无需手动预建本地基础镜像，直接启动即可：

```yaml
services:
  telegram-115bot:
    build: .
    image: telegram-115bot:local
    container_name: telegram-115bot
    restart: unless-stopped
    environment:
      TZ: Asia/Shanghai
      DATA_DIR: /config
      TEMP_DIR: /tmp
      WEB_PORT: "8115"
    ports:
      - "8115:8115"
    volumes:
      - ./config:/config
      - ./tmp:/tmp
      # 如需生成 .strm 软链并联动 Emby / CloudDrive2，按需取消注释并替换宿主机路径：
      # - /path/to/media:/media
      # - /path/to/CloudNAS:/CloudNAS:rslave
```

启动服务：

```bash
docker compose up -d
```

**可选构建参数与本地构建脚本**：

- 默认构建跳过 Playwright Chromium（`INSTALL_PLAYWRIGHT=false`），大幅缩短首次构建时间与镜像体积；
- 如需开启内置浏览器能力，可执行 `bash build.sh --with-playwright` 或在 `docker-compose.yaml` 的 `build.args` 中设置 `INSTALL_PLAYWRIGHT: "true"`；
- `build.sh` 会自动提取当前 Git 分支（`APP_BUILD_CHANNEL`）与短哈希（`APP_GIT_COMMIT`）注入镜像，与 [app/version.py](../app/version.py) 统一对外提供版本元信息；详见 [版本治理与上游同步记录](UPSTREAM_SYNC.md)。

---

## 3. 宿主机虚拟环境部署

```bash
git clone https://github.com/tanpengsccd/Telegram-115bot.git
cd Telegram-115bot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app/115bot.py
```

---

## 4. 零配置 3 步 Web 向导

首次启动无需手写 `config.yaml`，浏览器打开 `http://198.51.100.10:8115`：

1. **创建管理员账号**：设置 Web 控制台登录用户名与密码（后端自动生成独立安全会话密钥与 Web API Key）。
2. **绑定 115 开放平台**：填写 115 AppID 后，直接在页面点击「扫码授权」用手机 115 App 扫一扫完成 OAuth 绑定。
3. **按需启用模块**：在「系统设置 → 核心凭证」配置 Telegram Bot Token / 白名单用户、开启原生 MCP 服务，或按需为 115 云端在线解压配置低风控扫码 Cookie。

> 支持**纯 Web / API / MCP 模式**运行：即使不填写 Telegram Bot Token，Web 控制台、REST API 与 25 个 MCP 工具仍可完整使用；填写并保存 Token 后支持页面一键热重启 Bot。

---

## 5. HTTPS 反向代理参考（Nginx / OpenResty）

```nginx
server {
    listen 443 ssl http2;
    server_name panel.example.com;

    client_max_body_size 20M;

    location / {
        proxy_pass http://127.0.0.1:8115;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;
    }
}
```

---

## 6. 有状态数据与升级规范

持久化文件全部位于 `config/` 目录（升级前务必先备份）：

| 文件 | 作用 |
| :--- | :--- |
| `config/config.yaml` | 主配置文件（含加密/受保护凭据与策略，修改采用原子写入） |
| `config/db.db` | SQLite 数据库（离线任务组、失败重试队列、操作审计流水） |
| `tmp/115bot.log` | 轮转运行日志（默认落盘于 `TEMP_DIR`，兼容旧版 `config/115bot.log`，读取接口自动打码敏感凭据） |
| `config/p115_cookie.txt` | 可选 115 云端在线解压独立 Cookie（`0600` 权限隔离） |

> [!CAUTION]
> 远端同步代码升级时，**严禁**对项目根目录或 `config/` 执行 `rsync --delete`；请先备份 `config/config.yaml` 与 `config/db.db`，仅同步 `app/` 源码与编译后的 `app/web/themes/`。
