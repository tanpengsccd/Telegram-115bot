[← 返回首页 README](../README.md)

# 系统架构与安全设计

## 1. 分层架构总览

```mermaid
flowchart TB
    subgraph Clients["多端接入层"]
        TG["Telegram Bot<br/>折叠面板 · 语义彩色按钮 · 压缩包投递"]
        WEB["双皮肤 Web SPA (PWA)<br/>Obsidian Prism / Emerald Command"]
        MCP["AI Clients (MCP)<br/>Claude / Cursor / Antigravity / Magpie"]
    end

    subgraph App["FastAPI + 异步调度核心 (app/)"]
        API["REST API & Streamable HTTP /mcp<br/>鉴权 · CSRF/Session · 脱敏 · 审计"]
        PARSE["统一链接解析引擎<br/>file_link_parser + archive_link_parser<br/>8 文档 + 10 压缩包白名单"]
        QUEUE["批量任务管理 & 指数退避重试<br/>batch_task_manager · scheduler"]
        AUTH["115 账号锁头 & 限流保护<br/>token_version + account_fingerprint"]
    end

    subgraph Storage["本地持久化 (config/)"]
        YAML["config.yaml (原子写盘)"]
        SQLITE["db.db (任务组 · 重试 · 审计)"]
        COOKIE["p115_cookie.txt (0600 隔离)"]
    end

    subgraph Upstream["115 官方上游"]
        OPEN["115 Open Platform OpenAPI<br/>离线 · 文件 · 移动 · 上传 · 回收站"]
        CLOUD["115 云端在线解压 (可选 p115client)"]
    end

    TG --> PARSE
    WEB --> API
    MCP --> API
    API --> PARSE
    API --> QUEUE
    PARSE --> QUEUE
    QUEUE --> AUTH
    API --> AUTH
    AUTH --> OPEN
    API --> CLOUD
    App --> YAML
    App --> SQLITE
    CLOUD --> COOKIE
```

---

## 2. 初级运维 4 问详答

1. **部署在哪里？**
   单容器（Docker）或单台 Python 3.12+/3.13 宿主机即可完整托管 Telegram Bot、Web 双皮肤控制台、REST API 与 25 工具 MCP 服务，所有状态本地落盘至 `config/`，无需 Redis/MySQL 或额外中控节点。
2. **用户访问时经过谁的服务器？**
   完全私有自托管，不经任何第三方中转或云平台收集。所有文件元数据、离线任务与账号凭据仅在你的服务器与 115/Telegram 官方接口间直连流转。
3. **客户端与上游怎么通信？**
   - Telegram Bot 采用出站长轮询，无需开放公网端口；
   - Web 前端采用双层缓存（内存按账号隔离 + 服务端快照）与默认手动刷新，避免高频轮询触发 115 `429` 限流；
   - MCP 客户端通过标准 HTTPS `POST /mcp`（或本地 Stdio 桥接）无状态调用，支持多版本协议协商。
4. **有哪些核心安全隔离？**
   - **全链路账号指纹 + Token 版本锁头**：所有写/删/移/上传/重试/清理操作在入口锁定不可变 `(account_fingerprint, token_version)` 并透传至持锁请求头构建层，杜绝后台切号或重登引发跨账号误操作；
   - **TG 危险按钮一次性服务端 nonce**：云端单删与清空按钮绑定随机短令牌 + 账号快照 + 目标任务标识，原子消费、防重放、切号即废；
   - **防误删与覆盖恢复保护**：底层强制拦截 `flag=4/5` 批量删源；上传覆盖替换前强制复核新文件 ID、父目录、文件名与普通文件类型，任一异常保留旧备份；
   - **配置脱敏与凭据隔离**：导出配置递归剥离敏感参数与编码认证 URL；`p115client` 云解压 Cookie 独立文件隔离且与 OpenAPI 令牌完全解耦；Web + MCP 双层一键脱敏。
