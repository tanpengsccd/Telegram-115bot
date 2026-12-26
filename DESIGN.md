---
displayName: "Telegram-115Bot Calm Admin System"
colorMode: "DARK"
headlineFont: "INTER"
bodyFont: "INTER"
labelFont: "INTER"
roundness: "ROUND_TWELVE"
customColor: "#22D3EE"
colorVariant: "FIDELITY"
overridePrimaryColor: "#22D3EE"
overrideSecondaryColor: "#10B981"
overrideTertiaryColor: "#F59E0B"
overrideNeutralColor: "#09090B"
---

# Design System: Telegram-115Bot — 115 Cloud Online Extract
**Project ID:** `13756361438383191618`
**Stitch Project URL:** [https://stitch.withgoogle.com/projects/13756361438383191618](https://stitch.withgoogle.com/projects/13756361438383191618)
**Design System Asset:** `assets/15896399349102474264` (`Telegram-115Bot Calm Admin System`)
**Reference Screens:**
- Screen 1 (`DESKTOP`): `c8151037fade42338428cb7e681ec286` — 115 云端 · 网盘浏览与云解压控制台
- Screen 2 (`DESKTOP`): `6191595f8b2e4b248605ec694dd44fbc` — 系统设置 · 核心凭证 115 云端在线解压 Cookie 通道
- Screen 3 (`MOBILE`): `f0bc3d9f5e6040119936df75590fdc64` — 115 云端 · 移动端在线解压预览抽屉
**Target Themes:** `obsidian-prism` (Dark-First Default / Unremovable Fallback) & `emerald-command` (Light-First Default)

---

## 1. Visual Theme & Atmosphere

Telegram-115Bot is a **self-hosted, single-administrator operations console**. Its visual language prioritizes calm operational clarity, crisp structural boundaries, and immediate anomaly legibility:

- **Calm & Restrained by Default (60–30–10 Budget)**: 60% low-saturation neutral canvas and breathing room, 30% elevated cards and primary copy, and at most 10% singular accent reserved exclusively for the single primary call-to-action per view, active navigation states, and keyboard focus rings. Zero neon gradients or competing accent hues.
- **Quiet When Healthy, Unmistakable When Abnormal**: Completed items and normal browsing rows stay neutral; warnings (115 cloud extract limits, Cookie risk notices, split-archive blocks) and failures (wrong archive password, expired Cookie, upstream rate-limit/IP anomaly) surface immediately via paired high-contrast semantic containers, icons, and actionable recovery buttons.
- **Zero Pure Black (`#000000`)**: Both dark palettes rely on deep cool zinc or obsidian pine surfaces with structured 4-level elevation and subtle translucent borders rather than harsh drop shadows. Pure black/white contrast is restricted solely to QR code quiet zones (`QrSafeFrame`).
- **Dual-Skin Parity with Shared Kernel**: Both official SPA skins (`obsidian-prism` and `emerald-command`) share identical information architecture, accessibility guarantees, keyboard navigation, overlay stack, and privacy masking from `web-themes/shared/`, while expressing distinct surface elevation and accent identities through semantic CSS variables.

---

## 2. Color Palette & Roles

All production components consume semantic CSS custom properties only. Never hardcode raw hex values in theme components.

### 2.1 Theme A — Obsidian Prism (Default / Dark-First)

| Semantic Role | CSS Token | Dark Mode (Default) | Light Mode (Glacier Crystal) | Functional Purpose |
| :--- | :--- | :--- | :--- | :--- |
| **Canvas Backdrop** | `--bg-canvas` | Deep Obsidian Zinc (`#09090B`) | Glacier Mist Slate (`#EDF1F5`) | Root page canvas behind cards and sidebar |
| **Primary Surface** | `--bg-surface` | Carbon Graphite (`#111114`) | Crisp Pure White (`#FFFFFF`) | Primary cards, file list shell, drawer body |
| **Subtle Inset Surface** | `--bg-subtle` | Slate Charcoal (`#18181C`) | Cool Ice Tint (`#E5EBF2`) | Input fields, table headers, segmented track, locked-guard reason bars |
| **Elevated Overlay** | `--bg-elevated` | Raised Gunmetal (`#222229`) | Crisp Pure White (`#FFFFFF`) | Active segmented pill, modals, floating drawers, command palette |
| **Static Divider** | `--border-subtle` | Frosted Hairline (`rgba(255, 255, 255, 0.11)`) | Pale Slate Line (`#D5DDE7`) | Card outlines, list row separators |
| **Strong Divider** | `--border-strong` | Crisp Zinc Line (`rgba(255, 255, 255, 0.20)`) | Cool Steel Line (`#B6C3D4`) | Sticky table headers, section boundaries |
| **Interactive Control Border** | `--border-control` | High-Visibility Mist (`rgba(255, 255, 255, 0.24)`) | Slate Control Stroke (`#94A3B8`) | **>= 3:1 contrast** for inputs, secondary buttons, unchecked checkboxes, off-state switches, dashed lock bars |
| **Primary Text** | `--text-primary` | Crisp Snow (`#F4F4F5`) | Deep Midnight Slate (`#0F172A`) | Headings, filenames, primary labels (>= 12:1) |
| **Secondary Text** | `--text-secondary` | Cool Silver (`#A1A1AA`) | Muted Slate (`#475569`) | Descriptions, helper hints, metadata (>= 4.5:1) |
| **Muted Text** | `--text-muted` | Neutral Pewter (`#93939E`) | Cool Ash (`#52627A`) | Placeholders, timestamps, secondary counters (>= 4.5:1) |
| **Primary Accent / CTA Fill** | `--accent` / `--accent-solid` | Glacier Cyan (`#22D3EE`) | Deep Ocean Teal (`#0E7490`) | Single primary CTA, active stepper chip, `2px` focus ring |
| **Primary CTA Foreground** | `--accent-solid-fg` | Deep Abyssal Ink (`#061318`) | Pure White (`#FFFFFF`) | Dark-mode CTA uses deep ink (>= 10:1); Light-mode CTA uses deep fill + white text (>= 5.3:1) |
| **Accent Soft Fill / Border** | `--accent-soft` / `--accent-border` | Cyan Tint (`rgba(34, 211, 238, 0.13)`) / (`rgba(34, 211, 238, 0.36)`) | Teal Mist (`rgba(14, 116, 144, 0.11)`) / (`rgba(14, 116, 144, 0.34)`) | Active nav highlight, active step chip, progress track |
| **Success Semantic** | `--success` / `--success-soft` | Emerald Signal (`#10B981`) / (`rgba(16, 185, 129, 0.15)`) | Deep Forest (`#047857`) / (`rgba(4, 120, 87, 0.11)`) | Cookie verified pill, extract complete banner |
| **Warning Semantic** | `--warning` / `--warning-soft` | Warm Amber (`#F59E0B`) / (`rgba(245, 158, 11, 0.15)`) | Burnt Ochre (`#B45309`) / (`rgba(245, 158, 11, 0.16)`) | 115 risk notice, 1-task/25-level guardrail, split-archive warning |
| **Danger Semantic** | `--danger` / `--danger-soft` / `--danger-solid` | Coral Rose (`#FB7185`) / (`rgba(244, 63, 94, 0.16)`) / Crimson (`#E11D48`) | Deep Crimson (`#BE123C`) / (`rgba(225, 29, 72, 0.11)`) / Crimson (`#E11D48`) | Wrong password error, expired Cookie alert, Clear Cookie action (solid red reserved only for final destructive modal confirm) |
| **Info Semantic** | `--info` / `--info-soft` | Sky Signal (`#38BDF8`) / (`rgba(56, 189, 248, 0.15)`) | Cerulean Ink (`#0369A1`) / (`rgba(3, 105, 161, 0.11)`) | Extractable ZIP/RAR/7Z badges, cloud parse info banner, QR info notice |

### 2.2 Theme B — Emerald Command (Light-First Default)

| Semantic Role | CSS Token | Light Mode (Default · Botanical Alabaster) | Dark Mode (Obsidian Pine) | Functional Purpose |
| :--- | :--- | :--- | :--- | :--- |
| **Canvas Backdrop** | `--bg-canvas` | Botanical Alabaster (`#ECF2EE`) | Obsidian Pine (`#0A100E`) | Root workbench canvas |
| **Primary Surface** | `--bg-surface` | Pure White (`#FFFFFF`) | Deep Pine Slate (`#111B18`) | Panels, dense data table shell, drawer surface |
| **Subtle Inset Surface** | `--bg-subtle` | Pale Sage Wash (`#E6EFEA`) | Forest Charcoal (`#172420`) | Table headers, inputs, segmented track, lock bar |
| **Elevated Overlay** | `--bg-elevated` | Pure White (`#FFFFFF`) | Raised Spruce (`#1B2B26`) | Drawers, confirmation modals, active pills |
| **Interactive Control Border** | `--border-control` | Botanical Sage Stroke (`#769082`) | Frosted Mint Stroke (`rgba(184, 218, 200, 0.42)`) | **>= 3.1:1 contrast** across all interactive controls |
| **Primary Text** | `--text-primary` | Deep Midnight Slate (`#0F172A`) | Soft Mint White (`#ECFDF5`) | Primary labels, filenames, headings |
| **Secondary / Muted Text** | `--text-secondary` / `--text-muted` | Pine Slate (`#3D4F47`) / Sage Ash (`#4C6056`) | Mist Sage (`#BDD2C7`) / Muted Pine (`#98B0A4`) | Helper copy, sizes, breadcrumbs (>= 4.5:1) |
| **Primary Accent / CTA Fill** | `--accent` / `--accent-solid` | Precision Emerald (`#047857`) | Vivid Emerald (`#10B981`) | Primary CTA, focus rings, active step highlight |
| **Primary CTA Foreground** | `--accent-solid-fg` | Pure White (`#FFFFFF`) | Deep Forest Ink (`#051610`) | Light >= 5.4:1; Dark >= 7.8:1 |
| **Semantic Status** | `--success` / `--warning` / `--danger` / `--info` | `#047857` / `#9A4107` / `#BE123C` / `#0369A1` | `#34D399` / `#FBBF24` / `#FB7185` / `#38BDF8` | Paired with opaque semantic soft surfaces in both modes |

### 2.3 Contrast & Theme Protocol Hard Rules

1. **`--border-control` >= 3:1 Non-Text Contrast**: Every text input, textarea, checkbox border, secondary button border, off-state switch track, segmented control border, and `LockedControlGuard` dashed container border must reference `var(--border-control)` (never faint `--border-subtle`) so controls remain crisp on both `#FFFFFF` and deep obsidian surfaces.
2. **`@layer base` Cascade Protection**: Base form resets live strictly inside `@layer base`. Universal keyboard focus indicator is `2px solid var(--accent)` with `2px` offset (`:focus-visible`), never suppressed by `focus:outline-none`.
3. **Tri-State Theme & Dark Reader Official Lock**: Theme supports `light` / `dark` / `system` via `useColorMode`. Resolved dark mode injects exactly one `<meta name="darkreader-lock">` + `<meta name="color-scheme" content="dark">`; resolved light mode removes all `darkreader-lock` tags.

---

## 3. Typography Rules

- **Primary UI Sans Stack (Self-Hosted)**: `'Geist Variable', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', sans-serif` (served from local `@fontsource-variable/geist` `.woff2` bundles, zero external CDN requests; in Stitch mockups mapped to `Inter`).
- **Monospace & Data Stack (Self-Hosted)**: `'JetBrains Mono Variable', ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace` with `font-variant-numeric: tabular-nums` mandatory for file sizes (`4.68 GB`, `820 MB`), item counts, progress percentages (`68%`), timestamps, `pick_code` (`a1b2c3d4e5f6`), task IDs (`ext_20261226_01`), and Cookie masks (`UID=123456_demo_****`).
- **Type Scale & Legibility Floor**:
  - Page Section Title: `18px–20px`, Semibold (`600`), tight tracking.
  - Card / Drawer Header Title: `14px–15px`, Semibold (`600`), line-height `1.4`.
  - Body / Table Row / File Name: `13px–14px`, Regular (`400`) or Medium (`500`), filename wraps safely without breaking action column alignment.
  - Inline Helper Text, Risk Banners, Guardrail Notices, Badges & Metadata: **Strictly >= `12px`** (`text-xs`), line-height `1.5`, color `--text-secondary` or paired semantic foreground. No `?` hover-only tooltips for settings explanations — always use persistent inline helper text.
  - Mobile Form Inputs: `16px` (`text-base sm:text-sm`) on inputs inside mobile sheets/forms to prevent iOS Safari auto-zoom on focus.

---

## 4. Component Stylings & Shared Primitives

All new cloud-extract views **must reuse** shared primitives from `web-themes/shared/components/` — zero raw `<input type="checkbox">`, zero `<select>` for <= 6 short choices, zero raw `<details>`, and exclusively `lucide-react` SVG icons (zero raw Unicode arrows/emoji in production controls).

### 4.1 Buttons & Single Primary CTA Discipline
- **Single Solid Primary CTA per View/Drawer**: Generously rounded corners (`10px–12px`), filled with `--accent-solid` + `--accent-solid-fg`, subtle tactile press scale (`scale(0.97)`), desktop min-height `36px–40px`, mobile/coarse-pointer min-height `44px`. Examples:「解析压缩包目录」,「开始云端解压所选项」,「保存 Cookie」.
- **Secondary Outline Button**: Inset surface (`--bg-subtle` or `--bg-surface`), `1px solid var(--border-control)`, hover shifts border toward `--accent`. Examples:「预览并解压」,「测试有效性」,「返回重选」.
- **Soft-Danger Action Button**: `--danger-soft` background, `1px solid var(--danger-border)`, `--danger` text. Used for「清除 Cookie」(opens `DangerConfirmModal` — never zero-confirm destructive click). Solid danger fill is reserved exclusively for the final confirmation button inside `DangerConfirmModal`.
- **Single-Flight Lock**: Every network CTA (push extract, start extract, verify Cookie, start QR, clear Cookie) locks immediately upon click with an inline spinning `Loader2` (`data-loading-spinner="true"`, preserved under `prefers-reduced-motion`) to prevent duplicate upstream requests.

### 4.2 `LockedControlGuard` (Genuine Dependency Lock Primitive)
Used when the「115 云端在线解压」master switch is OFF (default state) so Cookie paste, QR client selector, QR frame, cooldown input, and verify/clear buttons cannot be accidentally mutated or Tab-focused:
- **Outer Explanation Bar (Focusable, Outside Inert Subtree)**: Softly rounded (`12px`), inset `--bg-subtle` surface, `1px dashed var(--border-control)`, `>= 12px` `--text-secondary` copy, leading `Lock` icon in `--warning`, and a trailing focusable quick-unlock button (e.g.,「立即启用」) styled with `--bg-surface` + `--border-control` + `--accent` label.
- **Locked Inner Subtree**: Applies native DOM `inert` + `aria-disabled="true"` + `opacity-50` + `pointer-events-none`, blocking both pointer interaction and keyboard `Tab`/`Enter`/`Space` penetration.
- **Backend Parity**: Server enforces identical rejection whenever `cloud_extract.enabled == false`.

### 4.3 `SegmentedControl` (Inline Radio Group — Replaces `<select>`)
- `role="radiogroup"` / `role="radio"`, roving `tabIndex`, Left/Right/Home/End keyboard navigation, `1px solid var(--border-control)` track (`--bg-subtle`), elevated active pill (`--bg-elevated` + subtle shadow + `--border-control`).
- **Mandatory usage in this feature**:
  1. `115 云端` sub-view switcher: `离线任务` | `网盘浏览与云解压`
  2. Cookie acquisition mode: `手动粘贴 Cookie（推荐）` | `115 扫码获取（可选）`
  3. 115 QR login client slot: `alipaymini（推荐）` | `wechatmini` | `tv` | `qandroid` | `web`

### 4.4 `ThemedCheckbox` & Master `Switch`
- **`ThemedCheckbox`**: `18×18px` rounded-5px box, `--border-control` when unchecked, `--accent-solid` + `--accent-solid-fg` checkmark when checked, transparent `-inset-2.5` pseudo-element guaranteeing `>= 44×44px` touch hit area. Used for「仅看压缩包」and archive directory tree multi-selection.
- **Master `Switch`**: `44×24px` pill track (`--bg-subtle` + `--border-control` when OFF, `--accent-solid` when ON), `16px` knob (`--text-secondary` when OFF for >= 3:1 visibility, `--accent-solid-fg` when ON), transparent `-inset-2.5` touch target (never distorted into a 44×44 square). Place a fixed-width saving-indicator slot to its left so toggling never shifts switch position.

### 4.5 `QrSafeFrame` (Anti-Inversion Fixed-Geometry QR Shell)
- Fixed `242×242px` outer shell (`208px` QR + `16px` padding + `1px` `#CBD5E1` border) across `loading` / `ready` / `error` states — **zero layout jump (CLS = 0)**.
- Ready state enforces `#FFFFFF` background, `color-scheme: light`, `isolation: isolate`, `data-darkreader-ignore=""`, `filter: none`, `image-rendering: pixelated` so Dark Mode and Dark Reader never invert QR modules.

### 4.6 Overlays, Drawers & Confirmation Stack
- **Single-Layer Right Sheet (Desktop) / Bottom Sheet (Mobile)**: The Online Extract Drawer renders via `createPortal(..., document.body)` registered in `useOverlayLayer` (`OVERLAY_PRIORITY.DRAWER`). Desktop width `560px–640px` anchored right with soft dimmed backdrop (`blur(4px)`). Mobile (`< 640px`) docks at bottom (`height: 86dvh` with `86vh` fallback, top corner radius `20px`, `safe-area-inset-bottom` footer padding). Never stack modal-on-modal.
- **`DangerConfirmModal`**: Used for「清除已保存 Cookie」(`OVERLAY_PRIORITY.CONFIRM`), showing clear impact summary (Cloud Extract stops working; OpenAPI offline downloads unaffected).

---

## 5. Layout Principles & Screen Blueprints

### 5.1 Navigation & Spatial Rhythm
- **Single-Axis Navigation Preservation**: Do **not** add a competing new top-level navigation item. Cloud browsing + extract attaches cleanly as an inline sub-view inside `115 云端` (`?tab=cloud&view=files&cid=0`), and Cookie settings lives inside `系统设置 → 核心凭证` (`?tab=settings&section=core`, anchor `data-setting-id="cloud-extract-cookie"`), both fully URL-persisted and indexed in `⌘K` Command Palette (`scroll-mt-24`).
- **4px / 8px Spacing Grid**: Card internal padding `16px–20px` (compact `14px`), vertical stack gaps `12px–16px`, inline control gaps `8px`, settings form max-width `740px` single-column for long credentials.
- **Privacy Masking (`app_privacy_mask`)**: When enabled in top bar, mask cloud directory paths, archive filenames, inner tree names, and masked UID; lock Cookie paste/reveal/copy actions with explicit lock hint.

### 5.2 Screen 1 (`DESKTOP`) — Cloud File Browser & Preview-First Extract Drawer
- **Page Header & Sub-View Switcher**:
  - Top bar shows breadcrumb `115 云端 / 网盘浏览与云解压`, `⌘K` search pill, Privacy Mode toggle, and Tri-State Theme toggle.
  - Sub-view `SegmentedControl`: `离线任务` | `网盘浏览与云解压` (active).
- **Cloud File Browser Card (Left / Background Workspace)**:
  - Card Header: Title「网盘文件与压缩包浏览（官方 OpenAPI）」+ inline helper noting zero-risk OpenAPI browsing and on-demand Cookie usage; right controls hold `ThemedCheckbox`「仅看压缩包」, Cookie channel status badge (`Cookie 通道：已就绪` in success green or `Cookie 通道：未启用 · 前往配置` clickable warning pill), and manual「刷新目录」button with cache timestamp (default manual refresh, no high-frequency polling).
  - Toolbar Row: Clickable breadcrumb path (`根目录 > 下载 > 影视合集_2026`), summary tag (`共 4 项 · 2 个可云解压`), and 200ms debounced filename filter input.
  - Sticky-Header File Table (Fixed Column Tracks, Zero Button Jitter):
    - Columns: `名称与类型` (flex) | `大小` (right-aligned `tabular-nums`, `112px`) | `状态 / 支持度` (`168px`) | `操作` (fixed right-aligned `136px`, `whitespace-nowrap`).
    - Sample sanitized rows:
      1. `合集资源_S01.zip` · `4.68 GB` · `ZIP · 支持云解压` (info badge) · Button「预览并解压」(active highlighted)
      2. `设计素材包_含密码.7z` · `820 MB` · `7Z · 支持云解压` (info badge) · Button「预览并解压」
      3. `大型游戏.part1.rar` · `2.00 GB` · `分卷 RAR · 115 不支持分卷` (warning badge) · Disabled Button「不支持分卷」
      4. `单集正片_4K.mkv` · `3.21 GB` · `MKV` (neutral badge) · Disabled Button「非压缩包」
- **Right-Side Single-Layer Online Extract Sheet (`600px` wide)**:
  - **Sticky Drawer Header**: Package icon +「在线解压预览：合集资源_S01.zip」, monospace metadata (`提取码: a1b2c3d4e5f6 · 4.68 GB`), close `X` button, and **3-Step Horizontal Stepper**:
    - `1. 密码与云解析` (done check) → `2. 预览目录与目标` (active highlight) → `3. 实时解压进度` (upcoming).
  - **Step 1 State (Password & Cloud Parse)**: Info banner (`push_extract` parses structure only, writes nothing yet) + optional password input + Primary button「解析压缩包目录」+ determinate parse progress bar + high-contrast error banner on `extract_secret_invalid`.
  - **Step 2 State (Active Primary Showcase — Tree Preview & Target Selection)**:
    - Inner directory tree card: toolbar showing current path (`包内目录：/`),「返回上级」button, and「全选当前层 / 取消全选」buttons; rows with `ThemedCheckbox`, folder/file icons, clickable folder drill-down (`S01_4K/ →`, `字幕合集/ →`), and right-aligned `tabular-nums` file sizes (`4.62 GB`, `1.2 MB`, `4 KB`).
    - Target Directory Panel: quick-fill chips (`同目录建同名文件夹` | `/下载/解压暂存`) + full-width path input (`/下载/影视合集_2026/合集资源_S01`).
    - Persistent Amber Guardrail Banner: `115 云解压限制：同时仅允许 1 个任务且提交后不可中止；自动忽略空目录，目录层级上限 25 级，不支持分卷压缩包，单次建议 ≤10,000 文件。`
    - Compact Embedded Step 3 Preview Strip / Transition State: shows how active job displays determinate progress bar (`68%`), global mutex badge (`全局单任务锁运行中`), task ID (`ext_20261226_01`), and post-completion banner confirming source archive untouched.
  - **Sticky Drawer Footer**: Left live selection count (`已勾选 2 / 3 项 · 约 4.62 GB`), right Secondary「返回重选」+ single solid Primary CTA「开始云端解压所选项」.

### 5.3 Screen 2 (`DESKTOP`) — Settings → Core Credentials Cookie & QR Channel Card
- **Navigation Context**: Existing single-axis left sidebar (`系统设置` expanded → `核心凭证` active), breadcrumb `系统设置 / 核心凭证`, top bar with `⌘K`, Privacy toggle, and Theme toggle.
- **Settings Column (`max-w-[740px]`)**: Shows subtle visual continuity with preceding `115 OpenAPI 凭证` card summary above, focusing centrally on the new **`data-setting-id="cloud-extract-cookie"`** card:
  - **Card Header**: Key/Package icon +「115 云端在线解压（可选 Cookie 通道）」+ status pill (`默认关闭` / `已启用 · Cookie 有效`) + fixed-width saving indicator + right-aligned master `Switch`. Subtitle clarifies complete decoupling from official OpenAPI.
  - **Persistent Amber Risk & Security Banner**: Explains Web Cookie (`UID/CID/SEID/KID`) on-demand invocation, global 1-task mutex + cooldown interval, `0600` isolated storage (`config/115_cookie.json`, never exported in `config.yaml`), and full redaction in logs/MCP/privacy mode.
  - **`LockedControlGuard` Lock Bar (Default-OFF Spec Demonstration)**: Shows the dashed `--border-control` lock bar (`🔒 当前已关闭「115 云端在线解压」开关，以下 Cookie 凭证与扫码配置已锁定` +「立即启用」button) explicitly documented in-design, alongside the active unlocked configuration workspace so implementers see both the locked guard pattern and full dual-mode controls clearly:
    - **Acquisition Mode `SegmentedControl`**: `手动粘贴 Cookie（推荐）` | `115 扫码获取 Cookie（可选）`.
    - **Paste Pane**: Full-width monospace textarea with masked placeholder (`UID=123456_demo_****; CID=demo_****; SEID=demo_****; KID=demo_****`), saved-credential masked status pill (`已保存脱敏凭证 · 仅覆盖重填，不回传明文`), cooldown interval control (`最小请求冷却间隔：3 秒`).
    - **QR Scan Pane (3A)**:
      - Inline `SegmentedControl` for 115 client slot: `alipaymini（推荐）` | `wechatmini` | `tv` | `qandroid` | `web`.
      - Dynamic Info/Warning Callout explaining session-kick boundary (`alipaymini` reduces Web session eviction & IP anomaly triggers; `web` may evict active browser login; never impacts mobile App or OpenAPI tokens).
      - Fixed `242×242px` `QrSafeFrame` (pure white quiet zone) paired with scan status checklist (`1. 选择客户端槽位 → 2. 点击生成二维码 → 3. 115 App 扫码确认 → 自动加密写入 0600 凭证`) and「生成扫码二维码」button.
    - **Card Action Footer**: Single solid Primary「保存 Cookie」+ Secondary「测试 Cookie 有效性」+ Soft-Danger「清除 Cookie」+ right-aligned verification badge (`✓ 上次验证有效 · VIP · 186ms`).

### 5.4 Screen 3 (`MOBILE`, 390px) — Mobile Archive Preview & Extract Bottom Sheet
- **Viewport**: `390×844` mobile portrait, zero horizontal scroll, `>= 44×44px` coarse touch targets across all buttons, checkboxes, and sheet controls, `16px` input font size.
- **Dimmed Background Header**: Compact mobile app bar (`115 Bot` + breadcrumb `网盘浏览`) and stacked cloud file card peek behind backdrop scrim.
- **Elevated Bottom Sheet (`86dvh`, rounded top edges)**:
  - Top centered drag handle + sticky header (`合集资源_S01.zip`, monospace `a1b2c3d4e5f6 · 4.68 GB`, `44×44px` close icon button).
  - Compact horizontal 3-step pill strip (`1. 解析` ✓ → `2. 预览` active → `3. 解压`).
  - Inner archive tree container: sticky sub-toolbar (`包内目录：/` + `返回上级` + `全选/取消`), touch-friendly rows (`min-height: 48px`) with `ThemedCheckbox`, folder drill-down chevrons, and right-aligned `tabular-nums` sizes.
  - Destination directory card: wrapped preset pills (`同目录建同名文件夹`, `/下载/解压暂存`) + full-width `16px` monospace path input.
  - Compact amber 115 guardrail notice (`12px` readable text: 单任务不可中止 / ≤25 级 / 不支持分卷).
  - Sticky safe-area bottom bar (`env(safe-area-inset-bottom)`): selection summary (`已选 2 项 · 4.62 GB`), Secondary「返回」, and single solid Primary CTA「开始云端解压」(`44px` height).

---

## 6. Telegram Bot (`/extract`) & MCP Alignment Boundary

- **Telegram `/extract`**: Uses existing `<blockquote expandable>` for collapsible archive file tree preview, monospace path & size summary, and semantic inline keyboard buttons (Blue `🔄 刷新目录树`, Green `✅ 确认云端解压`, Red `✖️ 取消本次预览`). Guides user to Settings when Cookie channel is disabled.
- **MCP Parity**: `tg115_list_cloud_files` (read-only · OpenAPI), `tg115_preview_cloud_archive` (read-only · Cookie), `tg115_extract_cloud_archive` (write · gated by `mcp.mode == 'full'` + global single-task mutex + `mask_sensitive`). Never exposes plaintext Cookie or unmasked paths under `mask_sensitive=true`.
