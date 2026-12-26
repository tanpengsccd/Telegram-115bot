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

export interface StatusResponse {
  version?: string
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

export interface TasksListResponse {
  tasks: UnifiedTaskItem[]
  counts: TaskCounts
  auto_retry_enabled?: boolean
  retry_max_wait_label?: string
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

export interface TaskDetailResponse {
  kind: 'live' | 'group' | string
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
  constructor(message: string, status: number, code?: string) {
    super(message)
    this.status = status
    this.code = code
  }
}

let unauthorizedHandler: (() => void) | null = null

export function setUnauthorizedHandler(fn: () => void) {
  unauthorizedHandler = fn
}

// In-memory client cache for instant 0ms tab transitions
const clientCache: {
  status: StatusResponse | null
  cloudByPage: Map<number, CloudTasksResponse>
  cloudLastPage: number
  tasks: TasksListResponse | null
  themes: ThemeListResponse | null
  settings: SettingsPayload | null
  fullConfig: FullConfigPayload | null
} = {
  status: null,
  cloudByPage: new Map(),
  cloudLastPage: 1,
  tasks: null,
  themes: null,
  settings: null,
  fullConfig: null,
}

export function getCachedStatus(): StatusResponse | null {
  return clientCache.status
}

export function setCachedStatus(data: StatusResponse) {
  clientCache.status = data
}

export function getCachedCloudPage(page: number): CloudTasksResponse | null {
  return clientCache.cloudByPage.get(page) || null
}

export function setCachedCloudPage(page: number, data: CloudTasksResponse) {
  clientCache.cloudLastPage = page
  clientCache.cloudByPage.set(page, data)
}

export function getLastCloudPage(): number {
  return clientCache.cloudLastPage || 1
}

export function clearCloudClientCache() {
  clientCache.cloudByPage.clear()
}

export function getCachedTasks(): TasksListResponse | null {
  return clientCache.tasks
}

export function setCachedTasks(data: TasksListResponse) {
  clientCache.tasks = data
}

export function getCachedThemes(): ThemeListResponse | null {
  return clientCache.themes
}

export function setCachedThemes(data: ThemeListResponse) {
  clientCache.themes = data
}

export function getCachedSettings(): SettingsPayload | null {
  return clientCache.settings
}

export function setCachedSettings(data: SettingsPayload) {
  clientCache.settings = data
}

export function getCachedFullConfig(): FullConfigPayload | null {
  return clientCache.fullConfig
}

export function setCachedFullConfig(data: FullConfigPayload) {
  clientCache.fullConfig = data
}

export function clearAllClientCache() {
  clientCache.status = null
  clientCache.cloudByPage.clear()
  clientCache.cloudLastPage = 1
  clientCache.tasks = null
  clientCache.themes = null
  clientCache.settings = null
  clientCache.fullConfig = null
}

export interface ApiRequestOptions extends RequestInit {
  timeoutMs?: number
}

export async function apiRequest<T = any>(path: string, options: ApiRequestOptions = {}): Promise<T> {
  const { timeoutMs = 30000, signal: externalSignal, ...restOptions } = options
  const isFormData = restOptions.body instanceof FormData
  const headers: Record<string, string> = {
    'X-Requested-With': 'XMLHttpRequest',
    ...(isFormData ? {} : { 'Content-Type': 'application/json' }),
    ...(restOptions.headers as Record<string, string> | undefined),
  }

  const controller = new AbortController()
  let timedOut = false
  const timer =
    timeoutMs > 0
      ? window.setTimeout(() => {
          timedOut = true
          controller.abort()
        }, timeoutMs)
      : null

  const onExternalAbort = () => controller.abort()
  if (externalSignal) {
    if (externalSignal.aborted) {
      controller.abort()
    } else {
      externalSignal.addEventListener('abort', onExternalAbort, { once: true })
    }
  }

  let resp: Response
  try {
    resp = await fetch(path, {
      credentials: 'include',
      ...restOptions,
      headers,
      signal: controller.signal,
    })
  } catch (err: any) {
    if (timedOut) {
      throw new ApiError('请求超时，请检查网络或服务运行状态后重试', 408, 'TIMEOUT')
    }
    if (err?.name === 'AbortError') {
      throw err
    }
    throw new ApiError('无法连接控制台服务，请检查网络或服务状态', 0, 'NETWORK_ERROR')
  } finally {
    if (timer !== null) window.clearTimeout(timer)
    if (externalSignal) externalSignal.removeEventListener('abort', onExternalAbort)
  }

  if (resp.status === 401) {
    let detail = '请先登录'
    let code: string | undefined
    try {
      const data = await resp.json()
      if (data?.code) code = String(data.code)
      else if (data?.error) code = String(data.error)
      if (data?.detail) detail = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)
    } catch {}
    // Upstream 115 Cookie expiration must NEVER log out the local Web admin session
    if (code !== 'cookie_expired') {
      clearAllClientCache()
      if (unauthorizedHandler && !path.includes('/auth/login')) {
        unauthorizedHandler()
      }
    }
    throw new ApiError(detail, 401, code)
  }

  if (!resp.ok) {
    let detail = `请求失败 (HTTP ${resp.status})`
    let code: string | undefined
    try {
      const data = await resp.json()
      if (data?.code) code = String(data.code)
      if (data?.detail) {
        detail = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)
      }
    } catch {}
    throw new ApiError(detail, resp.status, code)
  }

  return resp.json() as Promise<T>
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
  setupComplete: (payload: {
    username: string
    password: string
    app_id_115?: string
    tg_enabled?: boolean
    bot_token?: string
    allowed_users?: string | number[]
    default_save_path?: string
    category_folder?: CategoryFolder[]
  }) =>
    apiRequest<{ ok: boolean; username: string }>('/api/v1/setup/complete', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  me: () => apiRequest<AuthMeResponse>('/api/v1/auth/me'),
  login: (username: string, password: string) =>
    apiRequest<{ ok: boolean; username: string }>('/api/v1/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  logout: () => apiRequest<{ ok: boolean }>('/api/v1/auth/logout', { method: 'POST' }),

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
  listTasks: (filter = 'all', limit = 100) =>
    apiRequest<TasksListResponse>(`/api/v1/tasks?filter=${encodeURIComponent(filter)}&limit=${limit}`),
  getLiveTask: (taskId: string) =>
    apiRequest<TaskDetailResponse>(`/api/v1/tasks/live/${encodeURIComponent(taskId)}`),
  getGroupDetail: (groupId: string, page = 1, mode: 'all' | 'failed' = 'all') =>
    apiRequest<TaskDetailResponse>(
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
  clearGroups: (category: 'done' | 'fail') =>
    apiRequest<{ removed: number }>(`/api/v1/tasks/groups?category=${category}`, {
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
  patchThemeOptions: (payload: {
    theme_id?: string
    options?: Record<string, any>
    theme_mode?: ThemeMode
  }) =>
    apiRequest<{ ok: boolean; theme_id: string; theme_mode: ThemeMode; options: Record<string, any> }>(
      '/api/v1/themes/options',
      {
        method: 'PATCH',
        body: JSON.stringify(payload),
      },
    ),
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
  rotateMcpToken: (useWebApiKey = false) =>
    apiRequest<McpSettingsPayload>('/api/v1/mcp/token/rotate', {
      method: 'POST',
      body: JSON.stringify({ use_web_api_key: useWebApiKey }),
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
