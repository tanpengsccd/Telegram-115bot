// Unified, type-safe REST API v1 + Theme Plugin API v1 client shared across themes.

export type ThemeMode = 'light' | 'dark' | 'system'
export type ThemeSource = 'builtin' | 'official' | 'installed'
export type ClearCloudFlag = 0 | 1 | 2

export interface ThemeItem {
  id: string
  name: string
  title: string
  version: string
  author: string
  description: string
  tags: string[]
  api_version: string | number
  modes: ThemeMode[]
  default_mode: ThemeMode
  source: ThemeSource
  removable: boolean
  active: boolean
  has_preview: boolean
  preview_url?: string | null
  repo_url?: string | null
  installed_at?: string | null
  default_options?: Record<string, any>
  options?: Record<string, any>
}

export interface ThemeRuntimeResponse {
  api_version: string | number
  active_theme: string
  effective_theme: string
  theme_mode: ThemeMode
  theme_meta?: ThemeItem | null
  theme_options?: Record<string, any>
  bypass_url: string
  docs_enabled?: boolean
}

export interface ThemeListResponse {
  active_theme: string
  effective_theme: string
  theme_mode: ThemeMode
  store_url: string
  bypass_url: string
  themes: ThemeItem[]
}

export interface ThemeStoreItem {
  id?: string
  name?: string
  title?: string
  version?: string
  author?: string
  description?: string
  tags?: string[]
  preview_url?: string
  repo_url?: string
  url?: string
  download_url?: string
}

export interface ThemeStoreResponse {
  ok: boolean
  store_url: string
  themes: ThemeStoreItem[]
  cached: boolean
  error?: string | null
}

export interface SetupStatusResponse {
  initialized: boolean
  has_config?: boolean
  default_username?: string
}

export interface AuthMeResponse {
  authenticated: boolean
  username: string
  auth_type: string
}

export interface QrSession {
  session_id: string
  status: 'waiting' | 'scanned' | 'authorized' | 'expired' | 'error' | 'cancelled' | string
  message: string
  qr_data_url?: string
}

export interface AccountInfo {
  user_name: string
  user_id: string | number
  vip_level: string
  vip_expire: string
}

export interface QuotaResetPackage {
  name: string
  expire_text: string
  countdown: string
}

export interface QuotaInfo {
  surplus: number
  total: number
  used: number
  reset_packages?: QuotaResetPackage[]
}

export interface StorageInfo {
  remain: string
  used: string
  total: string
  used_bytes: number
  total_bytes: number
}

export interface CategoryPathMap {
  name: string
  path: string
}

export interface CategoryFolder {
  name: string
  display_name: string
  path_map: CategoryPathMap[]
}

export interface OperationRecord {
  id: number | string
  source: string
  action: string
  summary: string
  created_text: string
}

export type RetryBacklogStrategy = 'newest_first' | 'oldest_first' | 'recent_only_7d'

export interface RetryBudgetStatus {
  per_round: number
  daily_limit: number
  daily_used: number
  daily_remaining: number
  daily_rounds: number
  daily_date: string
  last_run_at?: number | null
  quota_reserve: number
  backlog_strategy: RetryBacklogStrategy | string
  backlog_strategy_label: string
  backlog_groups: number
  backlog_items: number
  due_items: number
}

export interface RetryBacklogStrategyOption {
  value: RetryBacklogStrategy | string
  label: string
  description: string
}

export interface RetryBudgetOptions {
  per_round: number[]
  daily: number[]
  quota_reserve: number[]
  backlog_strategies: RetryBacklogStrategyOption[]
}

export const SETTINGS_QUICK_FIELDS = [
  'auto_retry_enabled',
  'retry_max_wait_hours',
  'retry_budget_per_round',
  'retry_budget_daily',
  'retry_quota_reserve',
  'retry_backlog_strategy',
  'notify_tg_on_web_download',
  'default_save_path',
] as const

export interface StatusResponse {
  version?: string
  upstream_base_version?: string
  build_channel?: string
  git_commit?: string
  authorized: boolean
  can_qr_auth?: boolean
  account?: AccountInfo | null
  quota?: QuotaInfo | null
  storage?: StorageInfo | null
  default_save_path?: string
  remembered_save_path?: string
  categories?: CategoryFolder[]
  auto_retry_enabled?: boolean
  retry_max_wait_label?: string
  retry_budget?: RetryBudgetStatus
  notify_tg_on_web_download?: boolean
  recent_operations?: OperationRecord[]
  updated_text?: string
  server_time?: string
  cached?: boolean
  tg_status?: TgStatus
  docs_enabled?: boolean
  rate_limited?: boolean
  error_code?: number | string | null
  error?: string | null
}

export interface ParsedLink {
  index: number
  kind: string
  link: string
  display_name: string
}

export type FolderStrategy = 'auto' | 'always' | 'none'

export interface ArchiveParseReport {
  archive_format: string
  parsed_file_count: number
  skipped_non_text_count: number
  skipped_nested_archive_count: number
  password_used: boolean
  warnings: string[]
}

export interface FileParseResponse {
  links: ParsedLink[]
  link_count: number
  suggested_folder_name?: string
  preview_filename?: string
  doc_kind?: string
  file_name?: string
  quota?: { total: number; used: number; surplus: number } | null
  quota_warning?: string | null
  resolved_save_path?: string
  resolved_folder_name?: string
  target_display_path?: string
  folder_source?: string
  archive_report?: ArchiveParseReport | null
}

export type ParseResult = FileParseResponse

export interface ParseFileOptions {
  archivePassword?: string
  folderStrategy?: FolderStrategy
}

export interface SubmitDownloadPayload {
  links?: string[]
  raw_text?: string
  save_path?: string
  custom_folder_name?: string
  notify_tg?: boolean
  remember_path?: boolean
}

export interface SubmitDownloadResponse {
  ok: boolean
  accepted_count: number
  target_display_path: string
}

export interface TaskCounts {
  all: number
  run: number
  retry: number
  done: number
  fail: number
  [key: string]: number
}

export interface UnifiedTaskItem {
  kind: 'live' | 'group' | string
  id: string
  category: 'run' | 'retry' | 'done' | 'fail' | string
  title: string
  success: number
  total: number
  attempt: number
  stage?: string
  next_retry_text?: string
  created_text: string
}

export interface TaskItemCounts {
  failed_items: number
  due_retry_items: number
}

export interface ListTasksOptions {
  page?: number
  pageSize?: number
  q?: string
  limit?: number
}

export interface ClearPreviewResponse {
  ok: boolean
  category: 'done' | 'fail' | string
  label: string
  scope: string
  group_count: number
  item_count: number
  oldest_created_at?: number | null
  newest_created_at?: number | null
  oldest_created_text?: string | null
  newest_created_text?: string | null
}

export interface ClearGroupsResponse {
  ok?: boolean
  category?: 'done' | 'fail' | string
  removed: number
  removed_items?: number
}

export interface TasksListResponse {
  filter?: string
  query?: string
  page?: number
  page_size?: number
  total_matched?: number
  total_pages?: number
  tasks: UnifiedTaskItem[]
  counts: TaskCounts
  persisted_counts?: TaskCounts
  item_counts?: TaskItemCounts
  auto_retry_enabled?: boolean
  retry_max_wait_hours?: number
  retry_max_wait_label?: string
  retry_budget?: RetryBudgetStatus
}

export interface TaskDetailItem {
  index: number
  name: string
  status: string
  magnet?: string
  link?: string
  percent?: number
  attempt?: number
}

export interface LiveTaskDetailResponse {
  kind: 'live'
  task_id: string
  batch_group_id?: string | null
  display_name?: string
  title?: string
  status?: string
  stage?: string
  total?: number
  completed?: number
  failed?: number
  save_path?: string
  started_at?: number
  updated_at?: number
  finished_at?: number | null
  items: TaskDetailItem[]
}

export interface GroupTaskDetailResponse {
  kind: 'group'
  group_id: string
  display_name?: string
  title?: string
  save_path?: string
  attempt?: number
  next_retry_text?: string
  page: number
  total_pages: number
  summary: {
    success: number
    failed: number
    dead: number
    total: number
  }
  items: TaskDetailItem[]
}

export type TaskDetailResponse = LiveTaskDetailResponse | GroupTaskDetailResponse

export interface CloudTaskItem {
  info_hash?: string
  name: string
  status: number
  status_label: string
  percent?: number
  add_time_text?: string
}

export interface CloudTasksResponse {
  ok: boolean
  error?: string
  rate_limited?: boolean
  error_code?: number | string | null
  page: number
  page_count: number
  total_count: number
  updated_text?: string
  cached?: boolean
  tasks: CloudTaskItem[]
}

export interface TgStatus {
  state: 'running' | 'starting' | 'disabled' | 'unconfigured' | 'error' | 'stopped' | string
  bot_username?: string
  last_error?: string
}

export interface SettingsPayload {
  username?: string
  api_key?: string
  auto_retry_enabled: boolean
  retry_max_wait_hours: number
  retry_cap_options?: Array<{ hours: number; label: string }>
  retry_wait_chain?: string
  retry_attempt_count?: number
  auto_retry_guide_html?: string
  retry_budget_per_round?: number
  retry_budget_daily?: number
  retry_quota_reserve?: number
  retry_backlog_strategy?: RetryBacklogStrategy | string
  retry_budget?: RetryBudgetStatus
  retry_budget_options?: RetryBudgetOptions
  notify_tg_on_web_download: boolean
  default_save_path?: string
}

export interface McpToolSummary {
  name: string
  title: string
  description: string
  read_only: boolean
  destructive: boolean
  exposed: boolean
}

export interface McpToolCounts {
  total: number
  read_only: number
  write: number
  exposed: number
}

export interface McpSettingsPayload {
  enabled: boolean
  mode: 'read_only' | 'full'
  allow_destructive: boolean
  mask_sensitive: boolean
  has_custom_token: boolean
  token_masked: string
  effective_token: string
  using_web_api_key: boolean
  endpoint_path: string
  icon_path: string
  protocol_versions: string[]
  tool_counts: McpToolCounts
  tools: McpToolSummary[]
}

export interface UpdateMcpSettingsPayload {
  enabled?: boolean
  mode?: 'read_only' | 'full'
  allow_destructive?: boolean
  mask_sensitive?: boolean
}

export type CloudExtractQrApp = 'alipaymini' | 'wechatmini' | 'tv' | 'qandroid' | 'web'

export interface CloudExtractQrAppOption {
  app: CloudExtractQrApp
  ssoent: string
  label: string
  recommended: boolean
  risk_level: 'low' | 'medium' | 'high'
  risk_hint: string
}

export interface CloudExtractCookieSummary {
  configured: boolean
  masked_uid: string
  ssoent: string
  app_hint: string
  has_kid: boolean
  user_name: string
  vip_level: string
  updated_at?: number | null
  updated_text?: string | null
  last_verified_at?: number | null
  last_verified_text?: string | null
  last_verified_ok?: boolean | null
  cookie_file_mode?: string | null
}

export interface CloudExtractTaskState {
  extract_id: string
  pick_code: string
  archive_name: string
  to_pid: string
  target_path: string
  status: 'pending' | 'running' | 'completed' | 'failed' | string
  percent: number
  message: string
  source?: string
  started_at?: number
  started_text?: string | null
  updated_at?: number
  updated_text?: string | null
  finished_at?: number | null
}

export interface CloudExtractActiveResponse {
  has_active: boolean
  task?: CloudExtractTaskState | null
}

export interface CloudExtractConfigPayload {
  enabled: boolean
  qr_app: CloudExtractQrApp
  min_interval_seconds: number
  cookie: CloudExtractCookieSummary
  qr_app_options: CloudExtractQrAppOption[]
  active_extract: CloudExtractActiveResponse
}

export interface UpdateCloudExtractConfigPayload {
  enabled?: boolean
  qr_app?: CloudExtractQrApp
  min_interval_seconds?: number
}

export interface ManageCloudExtractCookiePayload {
  action?: 'save' | 'test' | 'clear'
  cookie?: string
  dry_run?: boolean
  verify?: boolean
  auto_enable?: boolean
}

export interface ManageCloudExtractCookieResponse {
  ok: boolean
  valid?: boolean | null
  dry_run?: boolean
  saved?: boolean
  cleared?: boolean
  latency_ms?: number
  masked_uid?: string
  ssoent?: string
  app_hint?: string
  user_name?: string
  vip_level?: string
  message: string
  cookie: CloudExtractCookieSummary
}

export interface CloudExtractQrSession {
  session_id: string
  app: CloudExtractQrApp | string
  app_label: string
  risk_level: 'low' | 'medium' | 'high' | string
  risk_hint: string
  status: 'waiting' | 'scanned' | 'authorized' | 'expired' | 'error' | 'cancelled' | string
  message: string
  qr_data_url: string
  masked_uid?: string
  user_name?: string
  vip_level?: string
  created_at?: number
}

export interface CloudFileItem {
  file_id: string
  parent_id: string
  name: string
  pick_code: string
  size: number
  size_text: string
  is_dir: boolean
  ext: string
  is_archive: boolean
  is_split_archive: boolean
  extractable: boolean
  extract_block_reason: string
  updated_at?: number | null
  updated_text?: string | null
}

export interface CloudFilesResponse {
  ok: boolean
  cid: string
  parent_id: string
  path: string
  only_archives: boolean
  limit: number
  offset: number
  total_returned: number
  dir_count: number
  archive_count: number
  extractable_count: number
  has_more: boolean
  items: CloudFileItem[]
}

export interface CloudExtractPushPayload {
  pick_code: string
  secret?: string
  archive_name?: string
  size?: number
}

export interface CloudExtractPushStatusResponse {
  ok: boolean
  pick_code: string
  status: 'pending' | 'running' | 'ready' | 'need_password' | 'failed' | string
  ready: boolean
  need_secret: boolean
  unzip_status: number
  percent: number
  message: string
}

export interface CloudArchiveEntry {
  name: string
  path: string
  is_dir: boolean
  size: number
  size_text: string
  updated_at?: number | string | null
}

export interface CloudArchiveEntriesResponse {
  ok: boolean
  pick_code: string
  path: string
  next_marker: string
  has_more: boolean
  total_returned: number
  dir_count: number
  file_count: number
  entries: CloudArchiveEntry[]
}

export interface CloudExtractStartPayload {
  pick_code: string
  to_pid?: string
  to_path?: string
  files?: string[]
  dirs?: string[]
  dirname?: string
  archive_name?: string
  extract_all?: boolean
}

export interface CloudExtractStartResponse extends CloudExtractTaskState {
  ok: boolean
}

export interface CloudExtractProgressResponse {
  ok: boolean
  extract_id: string
  status: 'pending' | 'running' | 'completed' | 'failed' | string
  percent: number
  extracted_count: number
  total_count: number
  message: string
  active?: CloudExtractTaskState | null
}

export interface FullConfigPayload {
  config_version?: number
  db_schema_version?: number
  data_dir?: string
  log_file?: string
  tg_enabled?: boolean
  tg_status?: TgStatus
  bot_token?: string
  allowed_user?: Array<string | number>
  app_id_115?: string
  default_save_path?: string
  bot_name?: string
  tg_api_id?: string | number
  tg_api_hash?: string
  category_folder?: CategoryFolder[]
  clean_policy?: {
    switch?: string
    less_than?: string
  }
  log_level?: string
  msgs_merge_interval?: number
  panel_refresh_debounce_sec?: number
  file_confirm_auto_timeout_sec?: number
  create_strm?: boolean
  mount_root?: string
  strm_root?: string
  emby_server?: string
  emby_api_key?: string
  auto_retry_enabled?: boolean
  retry_max_wait_hours?: number
  retry_budget_per_round?: number
  retry_budget_daily?: number
  retry_quota_reserve?: number
  retry_backlog_strategy?: RetryBacklogStrategy | string
  cloud_extract?: {
    enabled?: boolean
    qr_app?: CloudExtractQrApp
    min_interval_seconds?: number
  }
  [key: string]: any
}

export class ApiError extends Error {
  status: number
  code?: string
  retryAfter?: number
  constructor(message: string, status: number, code?: string, retryAfter?: number) {
    super(message)
    this.status = status
    this.code = code
    this.retryAfter = retryAfter
  }
}

let unauthorizedHandler: (() => void) | null = null
let authSessionGen = 0

export function setUnauthorizedHandler(fn: () => void) {
  unauthorizedHandler = fn
}

export function markAuthSessionActive(): number {
  authSessionGen += 1
  return authSessionGen
}

export function getAuthSessionGen(): number {
  return authSessionGen
}

export function triggerUnauthorized() {
  authSessionGen += 1
  clearAllClientCache()
  if (unauthorizedHandler) {
    unauthorizedHandler()
  }
}

export async function verifySessionAfterAuthExpired(): Promise<'valid' | 'expired' | 'error'> {
  // P2-05: Capture current auth session generation and verify without firing global 401 side effects mid-flight,
  // preventing a stale 401 verification response from kicking out a freshly completed re-login.
  const startAuthGen = authSessionGen
  try {
    const me = await apiRequest<AuthMeResponse>('/api/v1/auth/me', {
      skipUnauthorizedSideEffects: true,
    })
    if (authSessionGen !== startAuthGen) {
      return 'valid'
    }
    if (me?.authenticated) {
      return 'valid'
    }
    if (authSessionGen === startAuthGen) {
      triggerUnauthorized()
      return 'expired'
    }
    return 'valid'
  } catch (err: any) {
    if (authSessionGen !== startAuthGen) {
      return 'valid'
    }
    if (err instanceof ApiError && err.status === 401) {
      if (authSessionGen === startAuthGen) {
        triggerUnauthorized()
        return 'expired'
      }
      return 'valid'
    }
    return 'error'
  }
}

export function resolveAccountScope(status: StatusResponse | null | undefined): string {
  if (!status) return ''
  if (!status.authorized) return 'unauth'
  const uid = String(status.account?.user_id ?? '').trim()
  if (uid) return `uid:${uid}`
  // P1-03B: Authorized without stable user_id (e.g. rate-limited response without account profile):
  // NEVER fall back to mutable display name as a primary account cache key.
  return ''
}

export function isKnownAccountScope(scope: string | null | undefined): boolean {
  if (!scope) return false
  return scope.startsWith('uid:')
}

export function sanitizeFullConfigForCache(data: FullConfigPayload): FullConfigPayload {
  const clone: FullConfigPayload = { ...data }
  // Strip independently managed secret credentials from full-config cache
  delete clone.access_token
  delete clone.refresh_token
  delete clone.expires_at
  delete clone.p115
  delete clone.token_115
  delete clone.oauth_token
  if (clone.mcp && typeof clone.mcp === 'object') {
    const nextMcp = { ...clone.mcp }
    delete nextMcp.token
    delete nextMcp.effective_token
    delete nextMcp.custom_token
    clone.mcp = nextMcp
  }
  if (clone.web && typeof clone.web === 'object') {
    const nextWeb = { ...clone.web }
    delete nextWeb.api_key
    delete nextWeb.password_hash
    delete nextWeb.secret_key
    clone.web = nextWeb
  }
  return clone
}

// In-memory client cache for instant 0ms tab transitions (account-scoped, epoch-guarded & write-versioned)
const clientCache: {
  cacheEpoch: number
  configWriteVersion: number
  configFullWriteVersion: number
  configFieldWriteVersions: Map<string, number>
  themeOptionsWriteVersion: number
  accountScope: string
  lastKnownAccountScope: string
  status: StatusResponse | null
  cloudByPage: Map<string, CloudTasksResponse>
  cloudLastPage: number
  tasks: TasksListResponse | null
  themes: ThemeListResponse | null
  settings: SettingsPayload | null
  fullConfig: FullConfigPayload | null
  extractCooldowns: Map<string, number>
} = {
  cacheEpoch: 0,
  configWriteVersion: 0,
  configFullWriteVersion: 0,
  configFieldWriteVersions: new Map(),
  themeOptionsWriteVersion: 0,
  accountScope: '',
  lastKnownAccountScope: '',
  status: null,
  cloudByPage: new Map(),
  cloudLastPage: 1,
  tasks: null,
  themes: null,
  settings: null,
  fullConfig: null,
  extractCooldowns: new Map(),
}

type CacheEpochListener = (info: { epoch: number; accountScope: string }) => void
const cacheEpochListeners = new Set<CacheEpochListener>()

function notifyClientCacheEpochChanged() {
  const snapshot = {
    epoch: clientCache.cacheEpoch,
    accountScope: clientCache.accountScope,
  }
  cacheEpochListeners.forEach((fn) => {
    try {
      fn(snapshot)
    } catch {}
  })
}

export function subscribeClientCacheEpoch(listener: CacheEpochListener): () => void {
  cacheEpochListeners.add(listener)
  return () => {
    cacheEpochListeners.delete(listener)
  }
}

export function getClientCacheEpoch(): number {
  return clientCache.cacheEpoch
}

export function getConfigWriteVersion(): number {
  return clientCache.configWriteVersion
}

export function getConfigFieldWriteVersion(field: string): number {
  const perField = clientCache.configFieldWriteVersions.get(field) ?? 0
  return Math.max(clientCache.configFullWriteVersion, perField)
}

export function bumpConfigWriteVersion(fields?: string[]): number {
  clientCache.configWriteVersion += 1
  if (fields && fields.length > 0) {
    for (const f of fields) {
      clientCache.configFieldWriteVersions.set(f, clientCache.configWriteVersion)
    }
  } else {
    clientCache.configFullWriteVersion = clientCache.configWriteVersion
  }
  return clientCache.configWriteVersion
}

export function getThemeOptionsWriteVersion(): number {
  return clientCache.themeOptionsWriteVersion
}

export function bumpThemeOptionsWriteVersion(): number {
  clientCache.themeOptionsWriteVersion += 1
  return clientCache.themeOptionsWriteVersion
}

export function getCurrentAccountScope(): string {
  return clientCache.accountScope
}

function resolveExtractCooldownScope(scopeOverride?: string): string | null {
  if (scopeOverride !== undefined) {
    // P2-01: Explicitly distinguish caller-supplied empty/unknown scope "" from omitted scopeOverride.
    // NEVER fall back "" to clientCache.accountScope so a late 429 from unknown identity cannot pollute a known account!
    if (isKnownAccountScope(scopeOverride)) {
      if (isKnownAccountScope(clientCache.accountScope) && scopeOverride !== clientCache.accountScope) {
        return null
      }
      return scopeOverride
    }
    // Request started under unknown/unauth scope: reject if any known account is now active
    if (isKnownAccountScope(clientCache.accountScope)) {
      return null
    }
    return 'anon'
  }
  return isKnownAccountScope(clientCache.accountScope) ? clientCache.accountScope : 'anon'
}

/**
 * P2-01: Persist 429 cooldown absolute deadline per 115 account & extract endpoint across drawer close/reopen.
 * Explicitly distinguishes scopeOverride === undefined vs scopeOverride === '' so late 429 responses
 * from unknown identity or a previous account NEVER pollute a newly confirmed or switched account.
 */
export function setExtractCooldown(
  endpoint: string,
  retryAfterSeconds: number,
  scopeOverride?: string,
  expectedEpoch?: number,
): number {
  if (expectedEpoch !== undefined && expectedEpoch !== clientCache.cacheEpoch) {
    return 0
  }
  const scope = resolveExtractCooldownScope(scopeOverride)
  if (!scope) {
    return 0
  }
  const secs = Math.max(1, Math.ceil(retryAfterSeconds))
  const key = `${scope}::${endpoint}`
  const nextUntil = Date.now() + secs * 1000
  const prevUntil = clientCache.extractCooldowns.get(key) ?? 0
  const effectiveUntil = Math.max(prevUntil, nextUntil)
  clientCache.extractCooldowns.set(key, effectiveUntil)
  return effectiveUntil
}

export function getExtractCooldownUntil(endpoint: string): number {
  const scope = isKnownAccountScope(clientCache.accountScope) ? clientCache.accountScope : 'anon'
  const key = `${scope}::${endpoint}`
  const until = clientCache.extractCooldowns.get(key) ?? 0
  if (until > 0 && until <= Date.now()) {
    clientCache.extractCooldowns.delete(key)
    return 0
  }
  return until
}

export function getExtractCooldownRemaining(endpoints?: string[]): number {
  const now = Date.now()
  const scope = isKnownAccountScope(clientCache.accountScope) ? clientCache.accountScope : 'anon'
  const scopePrefix = `${scope}::`
  let maxUntil = 0
  if (endpoints && endpoints.length > 0) {
    for (const ep of endpoints) {
      const until = getExtractCooldownUntil(ep)
      if (until > maxUntil) maxUntil = until
    }
  } else {
    for (const [k, until] of clientCache.extractCooldowns.entries()) {
      if (!k.startsWith(scopePrefix)) continue
      if (until <= now) {
        clientCache.extractCooldowns.delete(k)
      } else if (until > maxUntil) {
        maxUntil = until
      }
    }
  }
  return maxUntil > now ? Math.max(1, Math.ceil((maxUntil - now) / 1000)) : 0
}

export function getCachedStatus(): StatusResponse | null {
  return clientCache.status
}

function wipeAccountScopedCacheEntries() {
  clientCache.cloudByPage.clear()
  clientCache.cloudLastPage = 1
  clientCache.tasks = null
  clientCache.fullConfig = null
  clientCache.extractCooldowns.clear()
}

export function setCachedStatus(data: StatusResponse, expectedEpoch: number): number {
  if (typeof expectedEpoch !== 'number' || expectedEpoch !== clientCache.cacheEpoch) {
    return -1
  }
  const nextScope = resolveAccountScope(data)
  const prevScope = clientCache.accountScope
  const prevKnown = isKnownAccountScope(prevScope)
  const nextKnown = isKnownAccountScope(nextScope)

  if (!nextKnown) {
    // P1-03A/B/C: Transitioning from known -> unknown (or known -> unauth, or scope change):
    // immediately wipe ALL account-scoped caches (tasks, cloud pages, fullConfig, cooldowns),
    // clear active accountScope, bump cacheEpoch, and broadcast to mounted pages!
    if (prevKnown || prevScope !== nextScope) {
      wipeAccountScopedCacheEntries()
      clientCache.accountScope = nextScope
      if (nextScope === 'unauth') {
        clientCache.lastKnownAccountScope = ''
      }
      clientCache.cacheEpoch += 1
      clientCache.status = data
      notifyClientCacheEpochChanged()
      return clientCache.cacheEpoch
    }
    clientCache.status = data
    return clientCache.cacheEpoch
  }

  // Known UID resolved: bump epoch & wipe account-scoped caches on ANY identity transition:
  // unknown -> first known UID, A -> B, or A -> unknown -> B!
  const identityChanged =
    !prevKnown ||
    prevScope !== nextScope ||
    (Boolean(clientCache.lastKnownAccountScope) && clientCache.lastKnownAccountScope !== nextScope)
  if (identityChanged) {
    wipeAccountScopedCacheEntries()
    clientCache.accountScope = nextScope
    clientCache.lastKnownAccountScope = nextScope
    clientCache.cacheEpoch += 1
    clientCache.status = data
    notifyClientCacheEpochChanged()
    return clientCache.cacheEpoch
  }

  clientCache.accountScope = nextScope
  clientCache.lastKnownAccountScope = nextScope
  clientCache.status = data
  return clientCache.cacheEpoch
}

function makeCloudCacheKey(page: number, accountScope?: string): string | null {
  const currentScope = clientCache.accountScope
  // P1-03A: Cloud page cache reads & writes are STRICTLY forbidden when current account identity is unknown,
  // and any caller-supplied scope MUST strictly match currentScope (never allow explicit stale UID reads/writes).
  if (!isKnownAccountScope(currentScope)) return null
  if (accountScope !== undefined && accountScope !== currentScope) return null
  return `${currentScope}::${page}`
}

export function getCachedCloudPage(page: number, accountScope?: string): CloudTasksResponse | null {
  const key = makeCloudCacheKey(page, accountScope)
  if (!key) return null
  return clientCache.cloudByPage.get(key) || null
}

export function setCachedCloudPage(
  page: number,
  data: CloudTasksResponse,
  expectedEpoch: number,
  accountScope?: string,
) {
  if (typeof expectedEpoch !== 'number' || expectedEpoch !== clientCache.cacheEpoch) {
    return
  }
  const key = makeCloudCacheKey(page, accountScope)
  if (!key) return
  clientCache.cloudLastPage = page
  clientCache.cloudByPage.set(key, data)
}

export function getLastCloudPage(): number {
  return clientCache.cloudLastPage || 1
}

export function clearCloudClientCache() {
  clientCache.cloudByPage.clear()
  clientCache.cloudLastPage = 1
}

/**
 * Invalidate all 115 account-scoped caches (status, cloud tasks/files, tasks, fullConfig, extract cooldowns)
 * and bump cacheEpoch so in-flight requests from the previous account cannot repopulate stale entries.
 */
export function clearAccountScopedCaches() {
  clientCache.cacheEpoch += 1
  clientCache.accountScope = ''
  clientCache.lastKnownAccountScope = ''
  clientCache.status = null
  wipeAccountScopedCacheEntries()
  notifyClientCacheEpochChanged()
}

export function getCachedTasks(): TasksListResponse | null {
  // P1-03A: Never serve cached tasks when status is known to be unverified/unauthorized
  if (clientCache.status !== null && !isKnownAccountScope(clientCache.accountScope)) {
    return null
  }
  return clientCache.tasks
}

export function setCachedTasks(data: TasksListResponse, expectedEpoch: number) {
  if (typeof expectedEpoch !== 'number' || expectedEpoch !== clientCache.cacheEpoch) {
    return
  }
  if (clientCache.status !== null && !isKnownAccountScope(clientCache.accountScope)) {
    return
  }
  clientCache.tasks = data
}

export function getCachedThemes(): ThemeListResponse | null {
  return clientCache.themes
}

export function setCachedThemes(data: ThemeListResponse, expectedEpoch: number) {
  if (typeof expectedEpoch !== 'number' || expectedEpoch !== clientCache.cacheEpoch) {
    return
  }
  clientCache.themes = data
}

export function getCachedSettings(): SettingsPayload | null {
  return clientCache.settings
}

export function setCachedSettings(data: SettingsPayload, expectedEpoch: number) {
  if (typeof expectedEpoch !== 'number' || expectedEpoch !== clientCache.cacheEpoch) {
    return
  }
  clientCache.settings = data
}

export function getCachedFullConfig(): FullConfigPayload | null {
  return clientCache.fullConfig
}

export function setCachedFullConfig(data: FullConfigPayload, expectedEpoch: number) {
  if (typeof expectedEpoch !== 'number' || expectedEpoch !== clientCache.cacheEpoch) {
    return
  }
  clientCache.fullConfig = sanitizeFullConfigForCache(data)
}

export function clearAllClientCache() {
  clientCache.cacheEpoch += 1
  clientCache.configWriteVersion += 1
  clientCache.themeOptionsWriteVersion += 1
  clientCache.accountScope = ''
  clientCache.lastKnownAccountScope = ''
  clientCache.status = null
  wipeAccountScopedCacheEntries()
  clientCache.themes = null
  clientCache.settings = null
  notifyClientCacheEpochChanged()
}

function parseRetryAfter(bodyRetryAfter: unknown, headerVal: string | null): number | undefined {
  if (typeof bodyRetryAfter === 'number' && Number.isFinite(bodyRetryAfter) && bodyRetryAfter > 0) {
    return Math.ceil(bodyRetryAfter)
  }
  if (typeof bodyRetryAfter === 'string' && bodyRetryAfter.trim()) {
    const num = Number(bodyRetryAfter.trim())
    if (Number.isFinite(num) && num > 0) return Math.ceil(num)
  }
  if (headerVal && headerVal.trim()) {
    const trimmed = headerVal.trim()
    const asNum = Number(trimmed)
    if (Number.isFinite(asNum) && asNum > 0) {
      return Math.ceil(asNum)
    }
    const parsedDate = Date.parse(trimmed)
    if (Number.isFinite(parsedDate)) {
      const diffSec = Math.ceil((parsedDate - Date.now()) / 1000)
      if (diffSec > 0) return diffSec
    }
  }
  return undefined
}

export interface ApiRequestOptions extends RequestInit {
  timeoutMs?: number
  /** Internal flag: skip global logout / cache-wipe side effects on 401 (used by session verification). */
  skipUnauthorizedSideEffects?: boolean
}

export async function apiRequest<T = any>(path: string, options: ApiRequestOptions = {}): Promise<T> {
  const {
    timeoutMs = 30000,
    signal: externalSignal,
    skipUnauthorizedSideEffects = false,
    ...restOptions
  } = options
  // P2-R02: Capture auth session generation at request start so a late 401 from an expired session
  // never clears caches or logs out a freshly completed re-login.
  const startAuthGen = authSessionGen
  const isFormData = restOptions.body instanceof FormData
  const headers: Record<string, string> = {
    'X-Requested-With': 'XMLHttpRequest',
    ...(isFormData ? {} : { 'Content-Type': 'application/json' }),
    ...(restOptions.headers as Record<string, string> | undefined),
  }

  const nowMs = () => (typeof performance !== 'undefined' ? performance.now() : Date.now())
  const deadline = timeoutMs > 0 ? nowMs() + timeoutMs : Number.POSITIVE_INFINITY

  const controller = new AbortController()
  let timedOut = false
  let externallyAborted = false
  let retryAfterFromHeader: number | undefined

  const assertWithinDeadline = () => {
    if (timeoutMs > 0 && nowMs() > deadline) {
      timedOut = true
      throw new ApiError(
        '请求超时，请检查网络或服务运行状态后重试',
        408,
        'TIMEOUT',
        retryAfterFromHeader,
      )
    }
  }

  // P1-11: Unified response body reader & JSON parser across 2xx, 401, and non-2xx branches.
  // Guarantees deadline verification even when synchronous JSON.parse throws SyntaxError on malformed bodies.
  const readJsonBodyWithinDeadline = async (
    resp: Response,
    requireValidJson: boolean,
  ): Promise<any> => {
    const rawText = await resp.text()
    assertWithinDeadline()
    if (!rawText) {
      return undefined
    }
    try {
      const parsed = JSON.parse(rawText)
      assertWithinDeadline()
      return parsed
    } catch (parseErr: any) {
      if (parseErr instanceof ApiError) {
        throw parseErr
      }
      assertWithinDeadline()
      if (requireValidJson) {
        throw new ApiError('控制台返回了无法解析的响应数据', resp.status, 'INVALID_JSON')
      }
      return undefined
    }
  }

  const timer =
    timeoutMs > 0
      ? window.setTimeout(() => {
          timedOut = true
          controller.abort()
        }, timeoutMs)
      : null

  const onExternalAbort = () => {
    externallyAborted = true
    controller.abort()
  }
  if (externalSignal) {
    if (externalSignal.aborted) {
      externallyAborted = true
      controller.abort()
    } else {
      externalSignal.addEventListener('abort', onExternalAbort, { once: true })
    }
  }

  try {
    const resp = await fetch(path, {
      credentials: 'include',
      ...restOptions,
      headers,
      signal: controller.signal,
    })

    const retryAfterHeader = resp.headers.get('Retry-After')
    retryAfterFromHeader = parseRetryAfter(undefined, retryAfterHeader)
    assertWithinDeadline()

    if (resp.status === 401) {
      let detail = '请先登录'
      let code: string | undefined
      let retryAfter: number | undefined = retryAfterFromHeader
      const data = await readJsonBodyWithinDeadline(resp, false)
      assertWithinDeadline()
      if (data && typeof data === 'object') {
        if (data.code) code = String(data.code)
        else if (data.error) code = String(data.error)
        if (data.detail) detail = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)
        retryAfter = parseRetryAfter(data.retry_after, retryAfterHeader)
      }
      // P1-11, P2-05 & P2-R02: Never trigger logout side effects if deadline already elapsed, if upstream 115 cookie expired,
      // if caller opted out (e.g. SSE session re-verification), or if a newer login/logout already advanced authSessionGen.
      assertWithinDeadline()
      if (
        code !== 'cookie_expired' &&
        !skipUnauthorizedSideEffects &&
        startAuthGen === authSessionGen
      ) {
        authSessionGen += 1
        clearAllClientCache()
        if (unauthorizedHandler && !path.includes('/auth/login')) {
          unauthorizedHandler()
        }
      }
      throw new ApiError(detail, 401, code, retryAfter)
    }

    if (!resp.ok) {
      let detail = `请求失败 (HTTP ${resp.status})`
      let code: string | undefined
      let retryAfter: number | undefined = retryAfterFromHeader
      const data = await readJsonBodyWithinDeadline(resp, false)
      assertWithinDeadline()
      if (data && typeof data === 'object') {
        if (data.code) code = String(data.code)
        else if (data.error && typeof data.error === 'string') code = data.error
        if (data.detail) {
          detail = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)
        }
        retryAfter = parseRetryAfter(data.retry_after, retryAfterHeader)
      }
      throw new ApiError(detail, resp.status, code, retryAfter)
    }

    const parsed = await readJsonBodyWithinDeadline(resp, true)
    assertWithinDeadline()
    return (parsed === undefined ? {} : parsed) as T
  } catch (err: any) {
    if (err instanceof ApiError) {
      throw err
    }
    if (timedOut) {
      throw new ApiError(
        '请求超时，请检查网络或服务运行状态后重试',
        408,
        'TIMEOUT',
        retryAfterFromHeader,
      )
    }
    if (externallyAborted || err?.name === 'AbortError') {
      throw err
    }
    throw new ApiError('无法连接控制台服务，请检查网络或服务状态', 0, 'NETWORK_ERROR')
  } finally {
    if (timer !== null) window.clearTimeout(timer)
    if (externalSignal) externalSignal.removeEventListener('abort', onExternalAbort)
  }
}

export const api = {
  // Setup & Auth
  setupStatus: () => apiRequest<SetupStatusResponse>('/api/v1/setup/status'),
  setupQrStart: (app_id_115: string) =>
    apiRequest<QrSession>('/api/v1/setup/qr/start', {
      method: 'POST',
      body: JSON.stringify({ app_id_115 }),
    }),
  setupQrStatus: (sessionId: string) =>
    apiRequest<QrSession>(`/api/v1/setup/qr/${encodeURIComponent(sessionId)}`),
  setupComplete: async (payload: {
    username: string
    password: string
    app_id_115?: string
    tg_enabled?: boolean
    bot_token?: string
    allowed_users?: string | number[]
    default_save_path?: string
    category_folder?: CategoryFolder[]
  }) => {
    const res = await apiRequest<{ ok: boolean; username: string }>('/api/v1/setup/complete', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
    markAuthSessionActive()
    return res
  },

  me: () => apiRequest<AuthMeResponse>('/api/v1/auth/me'),
  login: async (username: string, password: string) => {
    const res = await apiRequest<{ ok: boolean; username: string }>('/api/v1/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    })
    markAuthSessionActive()
    return res
  },
  logout: async () => {
    try {
      return await apiRequest<{ ok: boolean }>('/api/v1/auth/logout', { method: 'POST' })
    } finally {
      markAuthSessionActive()
    }
  },

  // Dashboard & 115 QR
  status: (force = false) =>
    apiRequest<StatusResponse>(`/api/v1/status?force=${force ? 'true' : 'false'}`),
  operations: (limit = 15, source = '') =>
    apiRequest<{ items: OperationRecord[] }>(
      `/api/v1/operations?limit=${limit}${source ? `&source=${encodeURIComponent(source)}` : ''}`,
    ),
  clearOperations: () => apiRequest<{ ok: boolean }>('/api/v1/operations', { method: 'DELETE' }),
  qrStart: () => apiRequest<QrSession>('/api/v1/115/qr/start', { method: 'POST' }),
  qrStatus: (sessionId: string) =>
    apiRequest<QrSession>(`/api/v1/115/qr/${encodeURIComponent(sessionId)}`),
  qrCancel: (sessionId: string) =>
    apiRequest<{ ok: boolean }>(`/api/v1/115/qr/${encodeURIComponent(sessionId)}/cancel`, {
      method: 'POST',
    }),

  // Download Submission
  parseFile: (file: File, options?: ParseFileOptions) => {
    const fd = new FormData()
    fd.append('file', file)
    if (options?.archivePassword !== undefined && options.archivePassword !== '') {
      fd.append('archive_password', options.archivePassword)
    }
    if (options?.folderStrategy) {
      fd.append('folder_strategy', options.folderStrategy)
    }
    return apiRequest<FileParseResponse>('/api/v1/files/parse', {
      method: 'POST',
      body: fd,
      timeoutMs: 60000,
    })
  },
  parseText: (raw_text: string) =>
    apiRequest<ParseResult>('/api/v1/downloads/parse-text', {
      method: 'POST',
      body: JSON.stringify({ raw_text }),
    }),
  submitDownload: (payload: SubmitDownloadPayload) =>
    apiRequest<SubmitDownloadResponse>('/api/v1/downloads/submit', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  // Unified Task Queue
  listTasks: (filter = 'all', limitOrOpts?: number | ListTasksOptions) => {
    const qs = new URLSearchParams()
    qs.set('filter', filter || 'all')
    if (typeof limitOrOpts === 'number') {
      qs.set('limit', String(limitOrOpts))
    } else if (limitOrOpts && typeof limitOrOpts === 'object') {
      if (limitOrOpts.page !== undefined) qs.set('page', String(limitOrOpts.page))
      if (limitOrOpts.pageSize !== undefined) qs.set('page_size', String(limitOrOpts.pageSize))
      if (limitOrOpts.limit !== undefined) qs.set('limit', String(limitOrOpts.limit))
      if (limitOrOpts.q !== undefined && limitOrOpts.q.trim() !== '') {
        qs.set('q', limitOrOpts.q.trim())
      }
    } else {
      qs.set('limit', '100')
    }
    return apiRequest<TasksListResponse>(`/api/v1/tasks?${qs.toString()}`)
  },
  getLiveTask: (taskId: string) =>
    apiRequest<LiveTaskDetailResponse>(`/api/v1/tasks/live/${encodeURIComponent(taskId)}`),
  getGroupDetail: (groupId: string, page = 1, mode: 'all' | 'failed' = 'all') =>
    apiRequest<GroupTaskDetailResponse>(
      `/api/v1/tasks/groups/${encodeURIComponent(groupId)}?page=${page}&mode=${mode}`,
    ),
  retryGroup: (groupId: string) =>
    apiRequest<{ ok: boolean; message?: string }>(
      `/api/v1/tasks/groups/${encodeURIComponent(groupId)}/retry`,
      { method: 'POST' },
    ),
  batchRetryGroups: (group_ids: string[]) =>
    apiRequest<{
      retried: number
      failed: number
      rate_limited?: boolean
      error?: string
      error_code?: number | string | null
    }>('/api/v1/tasks/groups/batch-retry', {
      method: 'POST',
      body: JSON.stringify({ group_ids }),
    }),
  deleteGroup: (groupId: string) =>
    apiRequest<{ ok: boolean }>(`/api/v1/tasks/groups/${encodeURIComponent(groupId)}`, {
      method: 'DELETE',
    }),
  batchDeleteGroups: (group_ids: string[]) =>
    apiRequest<{ deleted: number }>('/api/v1/tasks/groups/batch-delete', {
      method: 'POST',
      body: JSON.stringify({ group_ids }),
    }),
  previewClearGroups: (category: 'done' | 'fail') =>
    apiRequest<ClearPreviewResponse>(
      `/api/v1/tasks/groups/clear-preview?category=${encodeURIComponent(category)}`,
    ),
  clearGroups: (category: 'done' | 'fail') =>
    apiRequest<ClearGroupsResponse>(`/api/v1/tasks/groups?category=${encodeURIComponent(category)}`, {
      method: 'DELETE',
    }),

  // 115 Cloud Offline Tasks (strictly safe flag: 0 | 1 | 2)
  cloudTasks: (page = 1, force = false) =>
    apiRequest<CloudTasksResponse>(`/api/v1/cloud/tasks?page=${page}&force=${force ? 'true' : 'false'}`),
  deleteCloudTask: (infoHash: string, deleteSource = false) =>
    apiRequest<{ ok: boolean }>(
      `/api/v1/cloud/tasks/${encodeURIComponent(infoHash)}?delete_source=${deleteSource}`,
      { method: 'DELETE' },
    ),
  batchDeleteCloudTasks: (info_hashes: string[], delete_source = false) =>
    apiRequest<{ deleted: number; failed: number }>('/api/v1/cloud/tasks/batch-delete', {
      method: 'POST',
      body: JSON.stringify({ info_hashes, delete_source }),
    }),
  clearCloudTasks: (flag: ClearCloudFlag) =>
    apiRequest<{ ok: boolean }>('/api/v1/cloud/tasks/clear', {
      method: 'POST',
      body: JSON.stringify({ flag }),
    }),

  // Settings, Full Config, Logs & TG Bot
  getSettings: () => apiRequest<SettingsPayload>('/api/v1/settings'),
  updateSettings: (payload: {
    auto_retry_enabled?: boolean
    retry_max_wait_hours?: number
    retry_budget_per_round?: number
    retry_budget_daily?: number
    retry_quota_reserve?: number
    retry_backlog_strategy?: RetryBacklogStrategy | string
    notify_tg_on_web_download?: boolean
    default_save_path?: string
  }) =>
    apiRequest<SettingsPayload>('/api/v1/settings', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  resetDefaultPath: () => apiRequest<{ ok: boolean }>('/api/v1/settings/reset-default-path', { method: 'POST' }),
  reloadConfig: () => apiRequest<{ ok: boolean }>('/api/v1/settings/reload', { method: 'POST' }),
  changePassword: (current_password: string, new_password: string, new_username?: string) =>
    apiRequest<{ ok: boolean }>('/api/v1/settings/password', {
      method: 'POST',
      body: JSON.stringify({ current_password, new_password, new_username }),
    }),
  rotateApiKey: () => apiRequest<{ api_key: string }>('/api/v1/settings/api-key/rotate', { method: 'POST' }),
  getLogs: (lines = 200) => apiRequest<{ lines: string[] }>(`/api/v1/logs?lines=${lines}`),

  getFullConfig: () => apiRequest<FullConfigPayload>('/api/v1/config'),
  saveFullConfig: (payload: Record<string, any>) =>
    apiRequest<FullConfigPayload>('/api/v1/config', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  tgStatus: () => apiRequest<TgStatus>('/api/v1/tg/status'),
  tgRestart: () => apiRequest<TgStatus>('/api/v1/tg/restart', { method: 'POST' }),
  importConfigFile: (file: File) => {
    const fd = new FormData()
    fd.append('file', file)
    return apiRequest<{ ok: boolean; message?: string }>('/api/v1/config/import', {
      method: 'POST',
      body: fd,
    })
  },

  // Theme Plugin API v1
  themeRuntime: () => apiRequest<ThemeRuntimeResponse>('/api/v1/themes/runtime'),
  listThemes: () => apiRequest<ThemeListResponse>('/api/v1/themes'),
  activateTheme: (theme_id: string) =>
    apiRequest<{ ok: boolean; active_theme: string; effective_theme: string }>('/api/v1/themes/activate', {
      method: 'POST',
      body: JSON.stringify({ theme_id }),
    }),
  startThemePreview: (themeId: string) =>
    apiRequest<{ ok: boolean; theme_id: string; preview_url?: string }>('/api/v1/themes/preview', {
      method: 'POST',
      body: JSON.stringify({ theme_id: themeId }),
    }),
  patchThemeOptions: async (payload: {
    theme_id?: string
    options?: Record<string, any>
    theme_mode?: ThemeMode
  }) => {
    const res = await apiRequest<{
      ok: boolean
      theme_id: string
      theme_mode: ThemeMode
      options: Record<string, any>
    }>('/api/v1/themes/options', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    })
    // P1-01B: Theme UI preferences live in their own write-version domain so toggling light/dark
    // never invalidates an in-flight initial core settings/config GET.
    bumpThemeOptionsWriteVersion()
    return res
  },
  installThemeFromGithub: (url: string, theme_id?: string) =>
    apiRequest<{ ok: boolean; theme: ThemeItem; message: string }>('/api/v1/themes/install/github', {
      method: 'POST',
      body: JSON.stringify(theme_id ? { url, theme_id } : { url }),
      timeoutMs: 60000,
    }),
  installThemeFromZip: (file: File) => {
    const fd = new FormData()
    fd.append('file', file)
    return apiRequest<{ ok: boolean; theme: ThemeItem; message: string }>('/api/v1/themes/install/zip', {
      method: 'POST',
      body: fd,
      timeoutMs: 60000,
    })
  },
  deleteTheme: (theme_id: string) =>
    apiRequest<{ ok: boolean; deleted: string; active_theme: string }>(
      `/api/v1/themes/${encodeURIComponent(theme_id)}`,
      { method: 'DELETE' },
    ),
  getThemeStore: (force = false) =>
    apiRequest<ThemeStoreResponse>(`/api/v1/themes/store?force=${force ? 'true' : 'false'}`),
  updateThemeStoreUrl: (store_url: string) =>
    apiRequest<{ ok: boolean; store_url: string }>('/api/v1/themes/store-url', {
      method: 'PATCH',
      body: JSON.stringify({ store_url }),
    }),

  // MCP Service Management API
  getMcpSettings: () => apiRequest<McpSettingsPayload>('/api/v1/mcp/settings'),
  updateMcpSettings: (body: UpdateMcpSettingsPayload) =>
    apiRequest<McpSettingsPayload>('/api/v1/mcp/settings', {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  rotateMcpToken: () =>
    apiRequest<McpSettingsPayload>('/api/v1/mcp/token/rotate', {
      method: 'POST',
      body: JSON.stringify({}),
    }),

  // 115 Cloud Files (OpenAPI) & Cloud Online Extract (p115client)
  listCloudFiles: (params: {
    cid?: string
    path?: string
    only_archives?: boolean
    keep_dirs?: boolean
    limit?: number
    offset?: number
  } = {}) => {
    const qs = new URLSearchParams()
    if (params.cid !== undefined) qs.set('cid', params.cid)
    if (params.path) qs.set('path', params.path)
    if (params.only_archives !== undefined) qs.set('only_archives', params.only_archives ? 'true' : 'false')
    if (params.keep_dirs !== undefined) qs.set('keep_dirs', params.keep_dirs ? 'true' : 'false')
    if (params.limit !== undefined) qs.set('limit', String(params.limit))
    if (params.offset !== undefined) qs.set('offset', String(params.offset))
    const suffix = qs.toString()
    return apiRequest<CloudFilesResponse>(`/api/v1/cloud/files${suffix ? `?${suffix}` : ''}`)
  },
  getCloudExtractConfig: () =>
    apiRequest<CloudExtractConfigPayload>('/api/v1/cloud/extract/config'),
  updateCloudExtractConfig: (body: UpdateCloudExtractConfigPayload) =>
    apiRequest<CloudExtractConfigPayload>('/api/v1/cloud/extract/config', {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  manageCloudExtractCookie: (body: ManageCloudExtractCookiePayload) =>
    apiRequest<ManageCloudExtractCookieResponse>('/api/v1/cloud/extract/cookie', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  startCloudExtractQr: (app?: CloudExtractQrApp) =>
    apiRequest<CloudExtractQrSession>('/api/v1/cloud/extract/qr/start', {
      method: 'POST',
      body: JSON.stringify(app ? { app } : {}),
    }),
  getCloudExtractQrStatus: (sessionId: string) =>
    apiRequest<CloudExtractQrSession>(`/api/v1/cloud/extract/qr/status/${encodeURIComponent(sessionId)}`),
  cancelCloudExtractQr: (sessionId: string) =>
    apiRequest<{ ok: boolean; cancelled: boolean }>(
      `/api/v1/cloud/extract/qr/cancel/${encodeURIComponent(sessionId)}`,
      { method: 'POST' },
    ),
  pushCloudExtract: (body: CloudExtractPushPayload) =>
    apiRequest<CloudExtractPushStatusResponse>('/api/v1/cloud/extract/push', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  getCloudExtractPushStatus: (pickCode: string) =>
    apiRequest<CloudExtractPushStatusResponse>(
      `/api/v1/cloud/extract/push-status?pick_code=${encodeURIComponent(pickCode)}`,
    ),
  listCloudArchiveEntries: (params: {
    pick_code: string
    path?: string
    next_marker?: string
    page_count?: number
  }) => {
    const qs = new URLSearchParams({ pick_code: params.pick_code })
    if (params.path) qs.set('path', params.path)
    if (params.next_marker) qs.set('next_marker', params.next_marker)
    if (params.page_count !== undefined) qs.set('page_count', String(params.page_count))
    return apiRequest<CloudArchiveEntriesResponse>(`/api/v1/cloud/extract/entries?${qs.toString()}`)
  },
  startCloudExtract: (body: CloudExtractStartPayload) =>
    apiRequest<CloudExtractStartResponse>('/api/v1/cloud/extract/start', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  getCloudExtractProgress: (extractId: string) =>
    apiRequest<CloudExtractProgressResponse>(
      `/api/v1/cloud/extract/progress/${encodeURIComponent(extractId)}`,
    ),
  getActiveCloudExtract: (refresh = false) =>
    apiRequest<CloudExtractActiveResponse>(
      `/api/v1/cloud/extract/active?refresh=${refresh ? 'true' : 'false'}`,
    ),
}
