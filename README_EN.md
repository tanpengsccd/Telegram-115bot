<div align="center">

# Telegram-115Bot

**Full-Stack 115 Open Platform Assistant · Telegram Bot + Dual-Theme Web Console (PWA) + 25-Tool Native MCP Server**

<sub>Evolved and security-hardened from <a href="https://github.com/qiqiandfei/Telegram-115bot">qiqiandfei/Telegram-115bot</a> — sincere thanks to the upstream author</sub>

[![Python](https://img.shields.io/badge/Python-3.12%2B%20%7C%203.13-3776AB?style=flat-square&logo=python&logoColor=white)](docs/DEPLOY.md)
[![115 OpenAPI](https://img.shields.io/badge/115-OpenAPI%20%2B%20Cloud%20Extract-10B981?style=flat-square)](docs/GUIDE.md)
[![MCP Tools](https://img.shields.io/badge/MCP-25%20Native%20Tools-06B6D4?style=flat-square)](docs/AI-MCP.md)
[![Web UI](https://img.shields.io/badge/Web%20UI-Dual%20Theme%20PWA-6366F1?style=flat-square)](THEME_DEVELOP.md)
[![License](https://img.shields.io/badge/License-MIT-64748B?style=flat-square)](LICENSE)

[简体中文](README.md) · [Deployment](docs/DEPLOY.md) · [AI / MCP (25 Tools)](docs/AI-MCP.md) · [User Guide](docs/GUIDE.md) · [Architecture](docs/ARCHITECTURE.md)

</div>

![Telegram-115Bot Dark and Light Dual-Theme Overview](docs/screenshots/hero-dual-theme.png)
<p align="center"><sub>Obsidian Prism (Dark Left / Light Right) · Two-tier cache, manual-default refresh, full-site privacy masking</sub></p>

> [!NOTE]
> This fork expands the original Telegram bot into a unified **Telegram Bot + Web PWA Console + Native MCP/REST API** suite. Two official themes (`Obsidian Prism` and `Emerald Command`) are bundled and verified; third-party themes can adapt to the latest file-parse and cloud-extract APIs via [THEME_DEVELOP.md](THEME_DEVELOP.md).

---

## Signature Highlights

- **3-Way Unified Document & Archive Download-Link Extraction (TG Bot + Web + MCP/REST API)**: Extracts & deduplicates `magnet:` / `ed2k://` / `thunder://` / `.torrent` links from **8 document formats** (`.txt`, `.csv`, `.html`, `.htm`, `.xlsx`, `.xlsm`, `.xls`, `.torrent`) and **10 archive formats** (`.zip`, `.rar`, `.7z`, `.tar`, `.tgz`, `.tbz2`, `.txz`, `.tar.gz`, `.tar.bz2`, `.tar.xz`; up to `100MB` in TG, `10MB` in Web/MCP). **Whitelist text-only in-memory parsing** skips videos, executables, and nested archives, auto-guesses common/filename passwords (or accepts a password), and mirrors Bot filename-based subfolder naming.
- **Polished Telegram Bot UX & Anti-Delete Guardrails**: Collapsible `<blockquote expandable>` panels for long batches, semantic colored action buttons, 30s auto-confirm countdowns, hard-locked `flag=0` record clearing (blocks `flag=4/5` source-file wipes), and safe post-download ad cleanup (default `100M` threshold) with magnet backup list upload.
- **25-Tool Native MCP Server (Streamable HTTP + Stdio)**: Zero external MCP runtime dependencies; exposes **14 read-only + 11 write `tg115_*` tools** for AI agents — including `tg115_parse_file`, `tg115_submit_file_download`, cloud `mv`/`upload`/`delete` with dry-run & safety locks, and 115 Cloud Online Extract.
- **115 Cloud Online Extract & Dual-Theme Plugin System**: Official OpenAPI file browsing with zero cookie risk plus optional `p115client` low-risk QR cookie channel for 3-step cloud archive tree preview & extraction; permanent `darkreader-lock`, `⌘K` command palette, and one-click Web/MCP privacy masking.

### Unified Document & Archive Whitelist Link Extraction

![Archive and Text Whitelist Link Extraction](docs/screenshots/feature-archive-link-extract.png)

### 25-Tool Native Streamable HTTP MCP Panel

![25-Tool Native MCP Service Panel](docs/screenshots/feature-mcp-25-tools.png)

### Emerald Command Workspace · 115 Cloud Online Extract · Mobile PWA

![Emerald Command Light Workspace](docs/screenshots/emerald-workspace-light.png)

![115 Cloud Online Extract Tree Preview](docs/screenshots/feature-cloud-extract.png)

<p align="center">
  <img src="docs/screenshots/mobile-obsidian-dark.png" alt="Mobile Obsidian Prism Dark PWA" width="320" />
  &nbsp;&nbsp;&nbsp;
  <img src="docs/screenshots/mobile-emerald-light.png" alt="Mobile Emerald Command Light PWA" width="320" />
</p>

---

## 15-Second Architecture

```mermaid
flowchart LR
    TG["Telegram Bot<br/>Collapsible UI · Archive Parser"] --> CORE["Single-Container Telegram-115Bot<br/>Whitelist Link Engine · Queue · Account Lock"]
    WEB["Web Console (PWA)<br/>Dual Themes · Privacy Mode"] --> CORE
    AI["AI Agents (MCP)<br/>25 Streamable HTTP Tools"] --> CORE
    CORE -->|Official OpenAPI| O115["115 Open Platform<br/>Offline · Files · Move · Upload"]
    CORE -->|Optional Low-Risk Cookie| P115["115 Cloud Extract<br/>Preview Tree · Mutex Lock"]
```

1. **Where does it run?** A single Docker container or Python 3.12+ host with embedded SQLite and bundled themes — no external DB needed.
2. **Where does data go?** Direct to Telegram and 115 official APIs only; configs, task history, and logs remain strictly on your local `config/` volume.
3. **How do clients connect?** TG Bot polls outbound (no inbound port required); Web & MCP share one FastAPI service with manual-default refresh to protect 115 rate limits.
4. **What safety guards exist?** Account fingerprint & token-version locking against cross-account TOCTOU, one-time server nonces on destructive TG buttons, MCP `read_only`/`full` + destructive double-locks, and Web/MCP privacy masking.

---

## 30-Second Quick Start

```bash
docker compose up -d
# Open http://198.51.100.10:8115 and complete the 3-step Web setup wizard & 115 QR login
```

<details>
<summary>Expand: Host Python 3.12+, MCP Client JSON & Test Suite</summary>

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python app/115bot.py
```

```json
{
  "mcpServers": {
    "telegram-115bot": {
      "type": "streamable-http",
      "url": "https://panel.example.com/mcp",
      "headers": { "Authorization": "Bearer demo_token_placeholder" }
    }
  }
}
```

```bash
.venv/bin/pytest -q --ignore=test_txt_handler.py && .venv/bin/python test_txt_handler.py
```
</details>

---

## Documentation & Credits

- Detailed Guides (Chinese): [docs/DEPLOY.md](docs/DEPLOY.md) · [docs/AI-MCP.md](docs/AI-MCP.md) · [docs/GUIDE.md](docs/GUIDE.md) · [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- Theme Plugin Contract: [THEME_DEVELOP.md](THEME_DEVELOP.md)
- Credits: Upstream [qiqiandfei/Telegram-115bot](https://github.com/qiqiandfei/Telegram-115bot) & [p115client](https://github.com/ChenyangGao/p115client) · [MIT License](LICENSE)
