import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Key,
  Copy,
  Check,
  RefreshCw,
  Shield,
  Terminal,
  Download,
  Upload,
  RotateCcw,
  Eye,
  EyeOff,
  ExternalLink,
  Info,
  Save,
  Plus,
  Trash2,
  Send,
  Folder,
  HardDrive,
  Loader2,
  Lock,
  Code2,
  SlidersHorizontal,
  AlertTriangle,
  Radio,
  WifiOff,
  Tv,
  ArrowRight,
  Search,
  X,
  Pause,
  Play,
  Eraser,
} from 'lucide-react'
import { toast } from 'sonner'
import { motion } from 'motion/react'
import {
  api,
  bumpConfigWriteVersion,
  clearAccountScopedCaches,
  getAuthSessionGen,
  getCachedFullConfig,
  getCachedSettings,
  getClientCacheEpoch,
  getConfigFieldWriteVersion,
  getConfigWriteVersion,
  sanitizeFullConfigForCache,
  setCachedFullConfig,
  setCachedSettings,
  SETTINGS_QUICK_FIELDS,
  verifySessionAfterAuthExpired,
  type CloudExtractConfigPayload,
  type FullConfigPayload,
  type McpSettingsPayload,
  type RetryBacklogStrategy,
  type RetryBacklogStrategyOption,
  type SettingsPayload,
} from '@shared/api/client'
import {
  scrollToSettingAnchor,
  type SettingsSection,
} from '@shared/hooks/useUrlRouter'
import { SegmentedControl } from '@shared/components/SegmentedControl'
import { CollapsiblePanel } from '@shared/components/CollapsiblePanel'
import { DangerConfirmModal } from '@shared/components/DangerConfirmModal'
import { LockedControlGuard } from '@shared/components/LockedControlGuard'
import { TagChipInput } from '@shared/components/TagChipInput'
import { ThemedCheckbox } from '@shared/components/ThemedCheckbox'
import { McpSettingsCard } from '@shared/components/McpSettingsCard'
import { copyToClipboard } from '@shared/utils/clipboard'
import {
  formatSafeTgState,
  getPrivacySafeErrorMessage,
  maskAccount,
  maskPath,
  maskResourceName,
  maskText,
  maskUid,
  toastPrivacyError,
  toastPrivacyMessage,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { EmeraldSwitch } from '../components/EmeraldSwitch'
import { CloudExtractCookieCard } from '../components/CloudExtractCookieCard'

interface Props {
  section: SettingsSection
  onSectionChange: (next: SettingsSection) => void
  onDirtyChange?: (dirty: boolean) => void
  onSaveBarHeightChange?: (height: number) => void
  onUsernameChange?: (nextUsername: string) => void
  discardSignal?: number
  docsEnabled?: boolean
}

function buildEditableConfigPayload(
  cfg: FullConfigPayload,
  allowedUsers: string[],
): Record<string, any> {
  // Explicit allowlist: NEVER spread `...cfg`, preventing stale snapshots from overwriting
  // independently managed fields (mcp, cloud_extract, 115 tokens/p115, web.api_key, quick settings).
  return {
    tg_enabled: Boolean(cfg.tg_enabled),
    bot_token: cfg.bot_token || '',
    allowed_user: allowedUsers.join(', '),
    app_id_115: cfg.app_id_115 || '',
    default_save_path: cfg.default_save_path || '',
    bot_name: cfg.bot_name || '',
    tg_api_id: cfg.tg_api_id ?? '',
    tg_api_hash: cfg.tg_api_hash || '',
    category_folder: cfg.category_folder || [],
    clean_policy: {
      switch: cfg.clean_policy?.switch === 'off' ? 'off' : 'on',
      less_than: cfg.clean_policy?.less_than || '400M',
    },
    log_level: cfg.log_level || 'info',
    msgs_merge_interval: cfg.msgs_merge_interval ?? 3000,
    panel_refresh_debounce_sec: cfg.panel_refresh_debounce_sec ?? 3,
    file_confirm_auto_timeout_sec: cfg.file_confirm_auto_timeout_sec ?? 30,
    create_strm: Boolean(cfg.create_strm),
    mount_root: cfg.mount_root || '',
    strm_root: cfg.strm_root || '',
    emby_server: cfg.emby_server || '',
    emby_api_key: cfg.emby_api_key || '',
  }
}

const SECTION_META: Record<SettingsSection, { title: string; subtitle: string }> = {
  general: {
    title: '常规运行',
    subtitle: '自动重试退避策略、Web/API 下载通知与默认保存目录控制',
  },
  core: {
    title: '核心凭证与目录',
    subtitle: 'Telegram 机器人热启停、115 AppID、115 云端在线解压 Cookie 通道、MCP 服务与分类目录映射',
  },
  media: {
    title: '媒体与清理',
    subtitle: '垃圾小文件清理阈值、防抖参数、STRM 软链与 Emby 刷新通知',
  },
  backup: {
    title: '配置与实时日志',
    subtitle: 'config.yaml 导入导出迁移、REST API 密钥、管理员密码与实时 SSE 日志终端',
  },
}

const CLEAN_PRESETS = ['50M', '100M', '200M', '400M']

const DEFAULT_RETRY_BUDGET_OPTIONS = {
  per_round: [10, 20, 50, 100],
  daily: [50, 100, 200, 500],
  quota_reserve: [0, 50, 100, 200],
}

const DEFAULT_BACKLOG_STRATEGIES: ReadonlyArray<RetryBacklogStrategyOption> = [
  {
    value: 'newest_first',
    label: '新任务优先',
    description: '优先重试最近添加失败的任务组，避免被历史积压任务饿死',
  },
  {
    value: 'oldest_first',
    label: '旧任务优先',
    description: '按到期时间从早到晚依次消化历史积压任务',
  },
  {
    value: 'recent_only_7d',
    label: '仅重试近 7 天',
    description: '仅自动重试最近 7 天内创建的任务组，更早历史积压留待手动处理',
  },
]

type BudgetNumberField = 'retry_budget_per_round' | 'retry_budget_daily' | 'retry_quota_reserve'

type LogLevelFilter = 'ALL' | 'INFO' | 'WARN' | 'ERROR'
type DetectedLogLevel = 'INFO' | 'WARN' | 'ERROR' | 'OTHER'

const MAX_LOG_LINES = 1000

const LOG_LEVEL_OPTIONS: ReadonlyArray<{ value: LogLevelFilter; label: string }> = [
  { value: 'ALL', label: '全部' },
  { value: 'INFO', label: 'INFO' },
  { value: 'WARN', label: 'WARN' },
  { value: 'ERROR', label: 'ERROR' },
]

function getLogLineLevel(line: string): DetectedLogLevel {
  const match = line.match(/\b(CRITICAL|ERROR|WARNING|WARN|INFO)\b/)
  if (match) {
    const token = match[1]
    if (token === 'ERROR' || token === 'CRITICAL') return 'ERROR'
    if (token === 'WARN' || token === 'WARNING') return 'WARN'
    if (token === 'INFO') return 'INFO'
  }
  if (line.includes('ERROR')) return 'ERROR'
  if (line.includes('WARN')) return 'WARN'
  if (line.includes('INFO')) return 'INFO'
  return 'OTHER'
}

function SettingsSectionSkeleton() {
  return (
    <div className="space-y-4" aria-busy="true" aria-label="正在加载系统设置">
      {[1, 2].map((card) => (
        <div key={card} className="em-panel rounded-xl space-y-3.5">
          <div className="h-4 w-44 rounded animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
          <div className="h-3.5 w-80 max-w-full rounded animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-1">
            <div className="h-10 rounded-lg animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
            <div className="h-10 rounded-lg animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
          </div>
        </div>
      ))}
    </div>
  )
}

export default function SettingsPage({
  section,
  onSectionChange,
  onDirtyChange,
  onSaveBarHeightChange,
  onUsernameChange,
  discardSignal = 0,
  docsEnabled = false,
}: Props) {
  const { privacyMode, setPrivacyMode } = usePrivacyMode()
  const cachedSettings = getCachedSettings()
  const cachedCfg = getCachedFullConfig()

  const [settings, setSettings] = useState<SettingsPayload | null>(cachedSettings)
  const [cfg, setCfg] = useState<FullConfigPayload | null>(cachedCfg)
  const [savedCfg, setSavedCfg] = useState<FullConfigPayload | null>(cachedCfg)
  const mountedRef = useRef(true)
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])
  const settingsRef = useRef<SettingsPayload | null>(cachedSettings)
  settingsRef.current = settings
  const cfgRef = useRef<FullConfigPayload | null>(cachedCfg)
  cfgRef.current = cfg
  const savedCfgRef = useRef<FullConfigPayload | null>(cachedCfg)
  savedCfgRef.current = savedCfg

  const commitSettingsSnapshot = (
    next: SettingsPayload,
    expectedEpoch: number,
    expectedAuthGen: number,
  ): boolean => {
    if (
      !mountedRef.current ||
      expectedAuthGen !== getAuthSessionGen() ||
      expectedEpoch !== getClientCacheEpoch()
    ) {
      return false
    }
    settingsRef.current = next
    setCachedSettings(next, expectedEpoch)
    setSettings(next)
    return true
  }
  const saveBarRef = useRef<HTMLDivElement | null>(null)
  const [loading, setLoading] = useState(!cachedSettings || !cachedCfg)
  const [loadError, setLoadError] = useState<string | null>(null)

  const [allowedUserIds, setAllowedUserIds] = useState<string[]>(() =>
    (cachedCfg?.allowed_user || []).map((v) => String(v)),
  )
  const [savedAllowedUserIds, setSavedAllowedUserIds] = useState<string[]>(() =>
    (cachedCfg?.allowed_user || []).map((v) => String(v)),
  )
  const [dirty, setDirty] = useState(false)
  const dirtyRef = useRef(false)

  // Independent single-flight operation locks
  const [patchingField, setPatchingField] = useState<string | null>(null)
  const [budgetDrafts, setBudgetDrafts] = useState<Record<BudgetNumberField, string>>(() => ({
    retry_budget_per_round: String(
      cachedSettings?.retry_budget_per_round ?? cachedSettings?.retry_budget?.per_round ?? 20,
    ),
    retry_budget_daily: String(
      cachedSettings?.retry_budget_daily ?? cachedSettings?.retry_budget?.daily_limit ?? 100,
    ),
    retry_quota_reserve: String(
      cachedSettings?.retry_quota_reserve ?? cachedSettings?.retry_budget?.quota_reserve ?? 50,
    ),
  }))
  const budgetCommitGuardRef = useRef<Record<BudgetNumberField, boolean>>({
    retry_budget_per_round: false,
    retry_budget_daily: false,
    retry_quota_reserve: false,
  })
  const backlogStrategyBtnRefs = useRef<Array<HTMLButtonElement | null>>([])
  const [resettingPath, setResettingPath] = useState(false)
  const [reloadingCfg, setReloadingCfg] = useState(false)
  const [savingCfg, setSavingCfg] = useState(false)
  const [discardingCfg, setDiscardingCfg] = useState(false)
  const [restartingTg, setRestartingTg] = useState(false)
  const [changingPwd, setChangingPwd] = useState(false)

  const [showRetryGuide, setShowRetryGuide] = useState(false)
  const [showKey, setShowKey] = useState(false)
  const [copiedApiKey, setCopiedApiKey] = useState(false)
  const [importing, setImporting] = useState(false)
  const [pendingImportFile, setPendingImportFile] = useState<File | null>(null)
  const [confirmRotateKey, setConfirmRotateKey] = useState(false)
  const [rotatingKey, setRotatingKey] = useState(false)
  const importInputRef = useRef<HTMLInputElement | null>(null)

  // Password form
  const [curPwd, setCurPwd] = useState('')
  const [newPwd, setNewPwd] = useState('')
  const [newUser, setNewUser] = useState(cachedSettings?.username || 'admin')
  const [pwdError, setPwdError] = useState<string | null>(null)

  // Live SSE logs (only connected when section === 'backup')
  const [logLines, setLogLines] = useState<string[]>([])
  const [autoScroll, setAutoScroll] = useState(true)
  const [logSseStatus, setLogSseStatus] = useState<'connecting' | 'connected' | 'disconnected'>('connecting')
  const [logSseNonce, setLogSseNonce] = useState(0)
  const [logLevel, setLogLevel] = useState<LogLevelFilter>('ALL')
  const [logQueryInput, setLogQueryInput] = useState('')
  const [debouncedLogQuery, setDebouncedLogQuery] = useState('')
  const [logPaused, setLogPaused] = useState(false)
  const [pausedNewCount, setPausedNewCount] = useState(0)
  const logPausedRef = useRef(false)
  const pausedLogsRef = useRef<string[]>([])
  const logLevelBtnRefs = useRef<Array<HTMLButtonElement | null>>([])
  const logBoxRef = useRef<HTMLDivElement | null>(null)

  const loadSeqRef = useRef(0)

  const loadAll = useCallback(async (isDiscard = false, forceReplace = false, retryCount = 0) => {
    const seq = ++loadSeqRef.current
    const startEpoch = getClientCacheEpoch()
    const startWriteVer = getConfigWriteVersion()
    if (isDiscard) setDiscardingCfg(true)
    else setLoading(true)
    setLoadError(null)
    try {
      const [sRes, rawCRes] = await Promise.all([api.getSettings(), api.getFullConfig()])
      // P1-01 & P1-03: Discard late GET if unmounted, a newer reload, or account/session switch occurred
      if (!mountedRef.current || seq !== loadSeqRef.current || startEpoch !== getClientCacheEpoch()) {
        return
      }
      if (startWriteVer !== getConfigWriteVersion()) {
        // P1-01B: Coalesce a bounded fresh read when initial snapshot is missing so UI never strands blank
        const missingSnapshot =
          (!settingsRef.current && !getCachedSettings()) ||
          (!cfgRef.current && !getCachedFullConfig())
        if (missingSnapshot) {
          if (retryCount < 2) {
            void loadAll(isDiscard, forceReplace, retryCount + 1)
            return
          }
          setLoadError('配置在加载期间发生了并发更新，请点击重试获取最新配置')
        }
        return
      }
      const cRes = sanitizeFullConfigForCache(rawCRes)
      settingsRef.current = sRes
      setCachedSettings(sRes, startEpoch)
      setCachedFullConfig(cRes, startEpoch)
      setSettings(sRes)
      setNewUser(sRes.username || 'admin')
      const uids = (cRes.allowed_user || []).map((v) => String(v))
      if (isDiscard || forceReplace || !dirtyRef.current) {
        setSavedCfg(cRes)
        setSavedAllowedUserIds(uids)
        setCfg(cRes)
        setAllowedUserIds(uids)
        setDirty(false)
      }
      if (isDiscard) toast.info('已放弃未保存的修改')
    } catch (err: any) {
      if (!mountedRef.current || seq !== loadSeqRef.current || startEpoch !== getClientCacheEpoch()) return
      const msg = err?.message || '读取系统配置失败'
      setLoadError(msg)
      toastPrivacyError(err, '读取系统配置失败')
    } finally {
      if (mountedRef.current && seq === loadSeqRef.current) {
        setLoading(false)
        setDiscardingCfg(false)
      }
    }
  }, [])

  useEffect(() => {
    void loadAll(false)
  }, [loadAll])

  // Sync dirty state to parent (for in-app navigation guard) & browser beforeunload
  useEffect(() => {
    dirtyRef.current = dirty
    onDirtyChange?.(dirty)
  }, [dirty, onDirtyChange])

  // Restore saved snapshot immediately when parent confirms discarding unsaved edits
  const prevDiscardRef = useRef(discardSignal)
  useEffect(() => {
    if (discardSignal !== prevDiscardRef.current) {
      prevDiscardRef.current = discardSignal
      if (savedCfg) {
        setCfg(savedCfg)
        setAllowedUserIds(savedAllowedUserIds)
      }
      setDirty(false)
    }
  }, [discardSignal, savedCfg, savedAllowedUserIds])

  const handleSyncCloudExtractBaseline = useCallback((updated: CloudExtractConfigPayload) => {
    const patch = {
      enabled: updated.enabled,
      qr_app: updated.qr_app,
      min_interval_seconds: updated.min_interval_seconds,
    }
    setSavedCfg((prev) => (prev ? { ...prev, cloud_extract: patch } : prev))
    setCfg((prev) => (prev ? { ...prev, cloud_extract: patch } : prev))
  }, [])

  const handleSyncMcpBaseline = useCallback((updated: McpSettingsPayload) => {
    const mergeSanitizedMcp = (prev: FullConfigPayload | null) => {
      if (!prev) return prev
      const nextMcp: Record<string, any> = {
        ...(prev.mcp && typeof prev.mcp === 'object' ? prev.mcp : {}),
        enabled: updated.enabled,
        mode: updated.mode,
        allow_destructive: updated.allow_destructive,
        mask_sensitive: updated.mask_sensitive,
      }
      delete nextMcp.token
      delete nextMcp.effective_token
      delete nextMcp.custom_token
      return { ...prev, mcp: nextMcp }
    }
    setSavedCfg(mergeSanitizedMcp)
    setCfg(mergeSanitizedMcp)
  }, [])

  useEffect(() => {
    if (!dirty) return
    const onBeforeUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault()
      e.returnValue = ''
    }
    window.addEventListener('beforeunload', onBeforeUnload)
    return () => window.removeEventListener('beforeunload', onBeforeUnload)
  }, [dirty])

  // Debounce live log keyword search (150ms)
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedLogQuery(logQueryInput.trim().toLowerCase())
    }, 150)
    return () => window.clearTimeout(timer)
  }, [logQueryInput])

  // Establish Live Logs SSE ONLY when viewing the 'backup' section
  useEffect(() => {
    if (section !== 'backup') {
      logPausedRef.current = false
      pausedLogsRef.current = []
      setLogPaused(false)
      setPausedNewCount(0)
      return
    }
    let cancelled = false
    setLogSseStatus('connecting')
    const es = new EventSource('/api/v1/logs/stream?lines=150', { withCredentials: true })
    es.onopen = () => {
      if (!cancelled) setLogSseStatus('connected')
    }
    es.onerror = () => {
      if (!cancelled) setLogSseStatus('disconnected')
    }
    es.addEventListener('auth_expired', () => {
      es.close()
      if (cancelled) return
      setLogSseStatus('disconnected')
      // P2-05: Verify current cookie via /api/v1/auth/me before logging out (another tab may have re-authenticated)
      void verifySessionAfterAuthExpired().then((result) => {
        if (cancelled) return
        if (result === 'valid') {
          setLogSseNonce((n) => n + 1)
        } else if (result === 'expired') {
          toast.warning('登录会话已过期，请重新登录')
        }
      })
    })
    es.addEventListener('log_init', (ev: MessageEvent) => {
      try {
        const data = JSON.parse(ev.data)
        if (!logPausedRef.current) {
          setLogLines(Array.isArray(data.lines) ? data.lines.slice(-MAX_LOG_LINES) : [])
        }
        setLogSseStatus('connected')
      } catch {}
    })
    es.addEventListener('log_append', (ev: MessageEvent) => {
      try {
        const data = JSON.parse(ev.data)
        if (Array.isArray(data.lines) && data.lines.length > 0) {
          if (logPausedRef.current) {
            pausedLogsRef.current = [...pausedLogsRef.current, ...data.lines].slice(-MAX_LOG_LINES)
            setPausedNewCount((c) => c + data.lines.length)
          } else {
            setLogLines((prev) => [...prev, ...data.lines].slice(-MAX_LOG_LINES))
          }
        }
        setLogSseStatus('connected')
      } catch {}
    })
    return () => {
      cancelled = true
      es.close()
    }
  }, [section, logSseNonce])

  const logLevelCounts = useMemo(() => {
    let info = 0
    let warn = 0
    let error = 0
    for (const line of logLines) {
      const lvl = getLogLineLevel(line)
      if (lvl === 'INFO') info += 1
      else if (lvl === 'WARN') warn += 1
      else if (lvl === 'ERROR') error += 1
    }
    return {
      ALL: logLines.length,
      INFO: info,
      WARN: warn,
      ERROR: error,
    }
  }, [logLines])

  const filteredLogEntries = useMemo(() => {
    const q = debouncedLogQuery
    const out: Array<{ idx: number; level: DetectedLogLevel; display: string }> = []
    for (let i = 0; i < logLines.length; i += 1) {
      const raw = logLines[i]
      const level = getLogLineLevel(raw)
      if (logLevel !== 'ALL' && level !== logLevel) continue
      const display = privacyMode ? maskText(raw) : raw
      if (q && !display.toLowerCase().includes(q)) continue
      out.push({ idx: i, level, display })
    }
    return out
  }, [logLines, logLevel, debouncedLogQuery, privacyMode])

  const handleToggleLogPause = () => {
    if (!logPausedRef.current) {
      logPausedRef.current = true
      setLogPaused(true)
      pausedLogsRef.current = []
      setPausedNewCount(0)
    } else {
      logPausedRef.current = false
      setLogPaused(false)
      const buffered = pausedLogsRef.current
      pausedLogsRef.current = []
      setPausedNewCount(0)
      if (buffered.length > 0) {
        setLogLines((prev) => [...prev, ...buffered].slice(-MAX_LOG_LINES))
      }
      setAutoScroll(true)
      window.requestAnimationFrame(() => {
        if (logBoxRef.current) {
          logBoxRef.current.scrollTop = logBoxRef.current.scrollHeight
        }
      })
    }
  }

  const handleClearLogView = () => {
    setLogLines([])
    pausedLogsRef.current = []
    setPausedNewCount(0)
    toast.info('已清空当前日志视图（不删除服务端文件）')
  }

  const handleReconnectLogs = () => {
    logPausedRef.current = false
    pausedLogsRef.current = []
    setLogPaused(false)
    setPausedNewCount(0)
    setLogSseNonce((n) => n + 1)
  }

  const handleLogLevelKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>, idx: number) => {
    const total = LOG_LEVEL_OPTIONS.length
    let nextIdx: number | null = null
    if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
      nextIdx = (idx + 1) % total
    } else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
      nextIdx = (idx - 1 + total) % total
    } else if (e.key === 'Home') {
      nextIdx = 0
    } else if (e.key === 'End') {
      nextIdx = total - 1
    }
    if (nextIdx !== null) {
      e.preventDefault()
      setLogLevel(LOG_LEVEL_OPTIONS[nextIdx].value)
      logLevelBtnRefs.current[nextIdx]?.focus()
    }
  }

  useEffect(() => {
    if (autoScroll && !logPaused && logBoxRef.current) {
      logBoxRef.current.scrollTop = logBoxRef.current.scrollHeight
    }
  }, [filteredLogEntries, autoScroll, logPaused])

  useEffect(() => {
    if (privacyMode) {
      setShowKey(false)
      setLogQueryInput('')
      setDebouncedLogQuery('')
    }
  }, [privacyMode])

  const updateCfg = (updater: (prev: FullConfigPayload) => FullConfigPayload) => {
    setCfg((prev) => (prev ? updater(prev) : prev))
    setDirty(true)
  }

  // Sync local budget numeric drafts from authoritative settings snapshot
  const resolvedBudgetPerRound =
    settings?.retry_budget_per_round ?? settings?.retry_budget?.per_round ?? 20
  const resolvedBudgetDaily =
    settings?.retry_budget_daily ?? settings?.retry_budget?.daily_limit ?? 100
  const resolvedQuotaReserve =
    settings?.retry_quota_reserve ?? settings?.retry_budget?.quota_reserve ?? 50
  const resolvedBacklogStrategy: RetryBacklogStrategy | string =
    settings?.retry_backlog_strategy ?? settings?.retry_budget?.backlog_strategy ?? 'newest_first'

  useEffect(() => {
    setBudgetDrafts({
      retry_budget_per_round: String(resolvedBudgetPerRound),
      retry_budget_daily: String(resolvedBudgetDaily),
      retry_quota_reserve: String(resolvedQuotaReserve),
    })
  }, [resolvedBudgetPerRound, resolvedBudgetDaily, resolvedQuotaReserve])

  const patchQuick = async (fieldKey: string, body: Record<string, any>, msg?: string) => {
    if (patchingField !== null) return
    const startEpoch = getClientCacheEpoch()
    const startAuthGen = getAuthSessionGen()
    const startWriteVer = getConfigWriteVersion()
    const bodyKeys = Object.keys(body)
    const startFieldVers: Record<string, number> = {}
    for (const k of bodyKeys) {
      startFieldVers[k] = getConfigFieldWriteVersion(k)
    }
    setPatchingField(fieldKey)
    try {
      const res = await api.updateSettings(body)
      if (
        !mountedRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        startEpoch !== getClientCacheEpoch()
      ) {
        return
      }
      const hadInterleavedWrite = startWriteVer !== getConfigWriteVersion()
      // P1-01: Merge ONLY non-conflicting fields explicitly patched in `body` onto the latest committed snapshot
      // so unrelated concurrent updates (e.g. username change) are NEVER reverted, while this PATCH's
      // succeeded toggle/fields survive even if a follow-up reconciliation GET returns 503!
      const safeKeys = new Set(
        bodyKeys.filter((k) => getConfigFieldWriteVersion(k) === startFieldVers[k]),
      )

      if (safeKeys.size > 0) {
        bumpConfigWriteVersion(Array.from(safeKeys))
        const base = getCachedSettings() ?? settingsRef.current ?? res
        const mergedSettings: SettingsPayload = { ...base }
        if (safeKeys.has('auto_retry_enabled')) {
          mergedSettings.auto_retry_enabled = res.auto_retry_enabled
          if (res.auto_retry_guide_html !== undefined) {
            mergedSettings.auto_retry_guide_html = res.auto_retry_guide_html
          }
        }
        if (safeKeys.has('retry_max_wait_hours')) {
          mergedSettings.retry_max_wait_hours = res.retry_max_wait_hours
          if (res.retry_wait_chain !== undefined) mergedSettings.retry_wait_chain = res.retry_wait_chain
          if (res.retry_cap_options !== undefined) mergedSettings.retry_cap_options = res.retry_cap_options
        }
        if (safeKeys.has('retry_budget_per_round') && res.retry_budget_per_round !== undefined) {
          mergedSettings.retry_budget_per_round = res.retry_budget_per_round
        }
        if (safeKeys.has('retry_budget_daily') && res.retry_budget_daily !== undefined) {
          mergedSettings.retry_budget_daily = res.retry_budget_daily
        }
        if (safeKeys.has('retry_quota_reserve') && res.retry_quota_reserve !== undefined) {
          mergedSettings.retry_quota_reserve = res.retry_quota_reserve
        }
        if (safeKeys.has('retry_backlog_strategy') && res.retry_backlog_strategy !== undefined) {
          mergedSettings.retry_backlog_strategy = res.retry_backlog_strategy
        }
        if (res.retry_budget) {
          const prevBudget = base.retry_budget
          mergedSettings.retry_budget = {
            ...res.retry_budget,
            ...(prevBudget &&
            bodyKeys.includes('retry_budget_per_round') &&
            !safeKeys.has('retry_budget_per_round')
              ? { per_round: prevBudget.per_round }
              : {}),
            ...(prevBudget &&
            bodyKeys.includes('retry_budget_daily') &&
            !safeKeys.has('retry_budget_daily')
              ? { daily_limit: prevBudget.daily_limit, daily_remaining: prevBudget.daily_remaining }
              : {}),
            ...(prevBudget &&
            bodyKeys.includes('retry_quota_reserve') &&
            !safeKeys.has('retry_quota_reserve')
              ? { quota_reserve: prevBudget.quota_reserve }
              : {}),
            ...(prevBudget &&
            bodyKeys.includes('retry_backlog_strategy') &&
            !safeKeys.has('retry_backlog_strategy')
              ? {
                  backlog_strategy: prevBudget.backlog_strategy,
                  backlog_strategy_label: prevBudget.backlog_strategy_label,
                }
              : {}),
          }
        }
        if (res.retry_budget_options) {
          mergedSettings.retry_budget_options = res.retry_budget_options
        }
        if (safeKeys.has('notify_tg_on_web_download')) {
          mergedSettings.notify_tg_on_web_download = res.notify_tg_on_web_download
        }
        if (safeKeys.has('default_save_path')) {
          mergedSettings.default_save_path = res.default_save_path
        }

        if (!commitSettingsSnapshot(mergedSettings, startEpoch, startAuthGen)) {
          return
        }

        const syncQuick = (prev: FullConfigPayload | null) => {
          if (!prev) return prev
          const next: FullConfigPayload = { ...prev }
          if (safeKeys.has('auto_retry_enabled')) next.auto_retry_enabled = res.auto_retry_enabled
          if (safeKeys.has('retry_max_wait_hours')) next.retry_max_wait_hours = res.retry_max_wait_hours
          if (safeKeys.has('retry_budget_per_round') && res.retry_budget_per_round !== undefined) {
            next.retry_budget_per_round = res.retry_budget_per_round
          }
          if (safeKeys.has('retry_budget_daily') && res.retry_budget_daily !== undefined) {
            next.retry_budget_daily = res.retry_budget_daily
          }
          if (safeKeys.has('retry_quota_reserve') && res.retry_quota_reserve !== undefined) {
            next.retry_quota_reserve = res.retry_quota_reserve
          }
          if (safeKeys.has('retry_backlog_strategy') && res.retry_backlog_strategy !== undefined) {
            next.retry_backlog_strategy = res.retry_backlog_strategy
          }
          if (safeKeys.has('default_save_path') && res.default_save_path !== undefined) {
            next.default_save_path = res.default_save_path
          }
          if (safeKeys.has('notify_tg_on_web_download')) {
            next.web = {
              ...(prev.web && typeof prev.web === 'object' ? prev.web : {}),
              notify_tg_on_web_download: res.notify_tg_on_web_download,
            }
          }
          return sanitizeFullConfigForCache(next)
        }
        const cachedFull = getCachedFullConfig()
        if (cachedFull) {
          const nextCached = syncQuick(cachedFull)
          if (nextCached) setCachedFullConfig(nextCached, startEpoch)
        }
        setSavedCfg(syncQuick)
        setCfg(syncQuick)
        if (safeKeys.has('auto_retry_enabled')) {
          if (body.auto_retry_enabled === true || Boolean(res.auto_retry_guide_html)) {
            setShowRetryGuide(true)
          } else if (body.auto_retry_enabled === false) {
            setShowRetryGuide(false)
          }
        }
      }

      // P1-01: Emit success toast ONLY when all patched fields were non-conflicting and applied
      if (safeKeys.size === bodyKeys.length) {
        if (msg) toast.success(msg)
      } else {
        toast.info('检测到并发配置保存，正在同步最新状态…')
      }
      if (hadInterleavedWrite) {
        // Background reconcile with authoritative server state (non-destructive if GET returns 503)
        void loadAll(false, false)
      }
    } catch (err: any) {
      if (mountedRef.current && startAuthGen === getAuthSessionGen()) {
        const latest = settingsRef.current
        if (latest) {
          setBudgetDrafts({
            retry_budget_per_round: String(
              latest.retry_budget_per_round ?? latest.retry_budget?.per_round ?? 20,
            ),
            retry_budget_daily: String(
              latest.retry_budget_daily ?? latest.retry_budget?.daily_limit ?? 100,
            ),
            retry_quota_reserve: String(
              latest.retry_quota_reserve ?? latest.retry_budget?.quota_reserve ?? 50,
            ),
          })
        }
        toastPrivacyError(err, '更新设置失败')
      }
    } finally {
      if (mountedRef.current) {
        setPatchingField(null)
      }
    }
  }

  const commitBudgetNumber = (
    field: BudgetNumberField,
    label: string,
    min: number,
    max: number,
    currentVal: number,
    source: 'enter' | 'blur',
  ) => {
    if (source === 'blur' && budgetCommitGuardRef.current[field]) {
      budgetCommitGuardRef.current[field] = false
      return
    }
    if (patchingField !== null) return
    const raw = budgetDrafts[field].trim()
    const parsed = Number(raw)
    if (!raw || !Number.isFinite(parsed) || !Number.isInteger(parsed) || parsed < min || parsed > max) {
      setBudgetDrafts((prev) => ({ ...prev, [field]: String(currentVal) }))
      toast.warning(`${label}须为 ${min} 至 ${max} 之间的整数`)
      return
    }
    if (parsed === currentVal) {
      setBudgetDrafts((prev) => ({ ...prev, [field]: String(currentVal) }))
      return
    }
    if (source === 'enter') {
      budgetCommitGuardRef.current[field] = true
    }
    const successMsg =
      field === 'retry_budget_daily' && parsed === 0
        ? '每日提交上限已设为 0（已暂停自动提交）'
        : `${label}已更新为 ${parsed.toLocaleString()} 条`
    void patchQuick(field, { [field]: parsed }, successMsg)
  }

  const applyBudgetPreset = (field: BudgetNumberField, label: string, nextVal: number, currentVal: number) => {
    if (patchingField !== null || nextVal === currentVal) return
    budgetCommitGuardRef.current[field] = false
    setBudgetDrafts((prev) => ({ ...prev, [field]: String(nextVal) }))
    const successMsg =
      field === 'retry_budget_daily' && nextVal === 0
        ? '每日提交上限已设为 0（已暂停自动提交）'
        : `${label}已更新为 ${nextVal.toLocaleString()} 条`
    void patchQuick(field, { [field]: nextVal }, successMsg)
  }

  const handleResetDefaultPath = async () => {
    if (resettingPath) return
    const startEpoch = getClientCacheEpoch()
    const startAuthGen = getAuthSessionGen()
    setResettingPath(true)
    try {
      await api.resetDefaultPath()
      if (
        !mountedRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        startEpoch !== getClientCacheEpoch()
      ) {
        return
      }
      bumpConfigWriteVersion()
      await loadAll(false, true)
      toast.success('已重置记住的默认目录')
    } catch (err: any) {
      if (mountedRef.current && startAuthGen === getAuthSessionGen()) {
        toastPrivacyError(err, '重置默认目录失败')
      }
    } finally {
      if (mountedRef.current) {
        setResettingPath(false)
      }
    }
  }

  const handleReloadConfig = async () => {
    if (reloadingCfg) return
    const startEpoch = getClientCacheEpoch()
    const startAuthGen = getAuthSessionGen()
    setReloadingCfg(true)
    try {
      await api.reloadConfig()
      if (
        !mountedRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        startEpoch !== getClientCacheEpoch()
      ) {
        return
      }
      bumpConfigWriteVersion()
      await loadAll(false, true)
      toast.success('已从磁盘重载 config.yaml')
    } catch (err: any) {
      if (mountedRef.current && startAuthGen === getAuthSessionGen()) {
        toastPrivacyError(err, '重载磁盘配置失败')
      }
    } finally {
      if (mountedRef.current) {
        setReloadingCfg(false)
      }
    }
  }

  const saveConfigForm = async (): Promise<boolean> => {
    if (!cfg || savingCfg) return false
    const startEpoch = getClientCacheEpoch()
    const startAuthGen = getAuthSessionGen()
    const startFullVer = getConfigFieldWriteVersion('__full_config__')
    const startQuickVers: Record<string, number> = {}
    for (const k of SETTINGS_QUICK_FIELDS) {
      startQuickVers[k] = getConfigFieldWriteVersion(k)
    }
    setSavingCfg(true)
    try {
      const payload = buildEditableConfigPayload(cfg, allowedUserIds)
      const saved = sanitizeFullConfigForCache(await api.saveFullConfig(payload))
      // P1-01: Guard full config save against unmount, session switch, or newer full config write
      if (
        !mountedRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        startEpoch !== getClientCacheEpoch() ||
        getConfigFieldWriteVersion('__full_config__') !== startFullVer
      ) {
        return false
      }
      // P1-01: Preserve any quick-patched field updated while this full PUT was in flight
      const latestSettings = getCachedSettings() ?? settingsRef.current
      const latestFull = getCachedFullConfig()
      const mergedSaved: FullConfigPayload = { ...saved }
      const autoRetryMoved =
        getConfigFieldWriteVersion('auto_retry_enabled') > startQuickVers.auto_retry_enabled
      const retryMaxMoved =
        getConfigFieldWriteVersion('retry_max_wait_hours') > startQuickVers.retry_max_wait_hours
      const budgetPerRoundMoved =
        getConfigFieldWriteVersion('retry_budget_per_round') > startQuickVers.retry_budget_per_round
      const budgetDailyMoved =
        getConfigFieldWriteVersion('retry_budget_daily') > startQuickVers.retry_budget_daily
      const quotaReserveMoved =
        getConfigFieldWriteVersion('retry_quota_reserve') > startQuickVers.retry_quota_reserve
      const backlogStrategyMoved =
        getConfigFieldWriteVersion('retry_backlog_strategy') > startQuickVers.retry_backlog_strategy
      const notifyTgMoved =
        getConfigFieldWriteVersion('notify_tg_on_web_download') >
        startQuickVers.notify_tg_on_web_download
      const defaultPathMoved =
        getConfigFieldWriteVersion('default_save_path') > startQuickVers.default_save_path
      if (autoRetryMoved) {
        const nextVal = latestSettings?.auto_retry_enabled ?? latestFull?.auto_retry_enabled
        if (nextVal !== undefined) mergedSaved.auto_retry_enabled = nextVal
      }
      if (retryMaxMoved) {
        const nextVal = latestSettings?.retry_max_wait_hours ?? latestFull?.retry_max_wait_hours
        if (nextVal !== undefined) mergedSaved.retry_max_wait_hours = nextVal
      }
      if (budgetPerRoundMoved) {
        const nextVal = latestSettings?.retry_budget_per_round ?? latestFull?.retry_budget_per_round
        if (nextVal !== undefined) mergedSaved.retry_budget_per_round = nextVal
      }
      if (budgetDailyMoved) {
        const nextVal = latestSettings?.retry_budget_daily ?? latestFull?.retry_budget_daily
        if (nextVal !== undefined) mergedSaved.retry_budget_daily = nextVal
      }
      if (quotaReserveMoved) {
        const nextVal = latestSettings?.retry_quota_reserve ?? latestFull?.retry_quota_reserve
        if (nextVal !== undefined) mergedSaved.retry_quota_reserve = nextVal
      }
      if (backlogStrategyMoved) {
        const nextVal = latestSettings?.retry_backlog_strategy ?? latestFull?.retry_backlog_strategy
        if (nextVal !== undefined) mergedSaved.retry_backlog_strategy = nextVal
      }
      if (notifyTgMoved) {
        const nextVal =
          latestSettings?.notify_tg_on_web_download ?? latestFull?.web?.notify_tg_on_web_download
        if (nextVal !== undefined) {
          mergedSaved.web = {
            ...(mergedSaved.web && typeof mergedSaved.web === 'object' ? mergedSaved.web : {}),
            notify_tg_on_web_download: nextVal,
          }
        }
      }
      if (defaultPathMoved) {
        const nextVal = latestSettings?.default_save_path ?? latestFull?.default_save_path
        if (nextVal !== undefined) mergedSaved.default_save_path = nextVal
      }
      const sanitizedMerged = sanitizeFullConfigForCache(mergedSaved)
      // Bump ONLY fields actually submitted by this PUT (excluding independently managed quick toggles
      // and any concurrently quick-patched default_save_path) so concurrent PATCH never false-conflicts!
      const bumpedFields = [
        '__full_config__',
        ...Object.keys(payload).filter((k) => !(k === 'default_save_path' && defaultPathMoved)),
      ]
      const postSaveWriteVer = bumpConfigWriteVersion(bumpedFields)
      const uids = (sanitizedMerged.allowed_user || []).map((v) => String(v))
      setCachedFullConfig(sanitizedMerged, startEpoch)
      setCfg(sanitizedMerged)
      setSavedCfg(sanitizedMerged)
      setAllowedUserIds(uids)
      setSavedAllowedUserIds(uids)
      setDirty(false)
      // Sync default_save_path into settings cache immediately so even a 503 follow-up GET preserves it
      if (!defaultPathMoved && latestSettings && sanitizedMerged.default_save_path !== undefined) {
        commitSettingsSnapshot(
          { ...latestSettings, default_save_path: sanitizedMerged.default_save_path },
          startEpoch,
          startAuthGen,
        )
      }
      api
        .getSettings()
        .then((sRes) => {
          if (
            !mountedRef.current ||
            startAuthGen !== getAuthSessionGen() ||
            startEpoch !== getClientCacheEpoch() ||
            postSaveWriteVer !== getConfigWriteVersion()
          ) {
            return
          }
          commitSettingsSnapshot(sRes, startEpoch, startAuthGen)
        })
        .catch(() => {})
      toast.success('配置已原子保存至 config.yaml 并热生效')
      return true
    } catch (err: any) {
      if (mountedRef.current && startAuthGen === getAuthSessionGen()) {
        toastPrivacyError(err, '保存配置失败')
      }
      return false
    } finally {
      if (mountedRef.current) {
        setSavingCfg(false)
      }
    }
  }

  const handleRestartTg = async () => {
    if (restartingTg) return
    if (dirty) {
      const savedOk = await saveConfigForm()
      if (!savedOk) return
    }
    const startEpoch = getClientCacheEpoch()
    const startAuthGen = getAuthSessionGen()
    setRestartingTg(true)
    try {
      const st = await api.tgRestart()
      if (
        !mountedRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        startEpoch !== getClientCacheEpoch()
      ) {
        return
      }
      bumpConfigWriteVersion(['tg_status'])
      // P1-01C: Merge ONLY tg_status into the saved snapshot cache; NEVER write unsaved draft `cfg` into shared cache.
      const savedSnapshot = getCachedFullConfig() ?? savedCfgRef.current
      if (savedSnapshot) {
        setCachedFullConfig(
          sanitizeFullConfigForCache({ ...savedSnapshot, tg_status: st }),
          startEpoch,
        )
      }
      setSavedCfg((prev) => (prev ? sanitizeFullConfigForCache({ ...prev, tg_status: st }) : prev))
      setCfg((prev) => (prev ? sanitizeFullConfigForCache({ ...prev, tg_status: st }) : prev))
      toast.success(`TG Bot 状态已同步：${formatSafeTgState(st.state)}`)
    } catch (err: any) {
      if (mountedRef.current && startAuthGen === getAuthSessionGen()) {
        toastPrivacyError(err, '重启 TG Bot 失败')
      }
    } finally {
      if (mountedRef.current) {
        setRestartingTg(false)
      }
    }
  }

  const executeImportConfig = async () => {
    if (!pendingImportFile || importing) return
    const startEpoch = getClientCacheEpoch()
    const startAuthGen = getAuthSessionGen()
    setImporting(true)
    try {
      const res = await api.importConfigFile(pendingImportFile)
      // P1-R05: Late config import response from an unmounted page or expired session MUST NEVER
      // bump configWriteVersion, clear global/new-session caches, wipe DownloadPage drafts, or reload.
      if (
        !mountedRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        startEpoch !== getClientCacheEpoch()
      ) {
        return
      }
      bumpConfigWriteVersion()
      clearAccountScopedCaches()
      toastPrivacyMessage('success', '配置导入成功并已热生效', res.message)
      setPendingImportFile(null)
      await loadAll(false, true)
    } catch (err: any) {
      if (mountedRef.current && startAuthGen === getAuthSessionGen()) {
        toastPrivacyError(err, '导入配置失败')
      }
    } finally {
      if (mountedRef.current) {
        setImporting(false)
      }
    }
  }

  const copyApiKey = async () => {
    if (!settings?.api_key) return
    const ok = await copyToClipboard(settings.api_key)
    if (ok) {
      setCopiedApiKey(true)
      toast.success('API Key 已复制到剪贴板')
      window.setTimeout(() => setCopiedApiKey(false), 1800)
    } else {
      toast.error('剪贴板写入失败，请手动选中复制')
    }
  }

  const executeRotateKey = async () => {
    if (rotatingKey) return
    const startEpoch = getClientCacheEpoch()
    const startAuthGen = getAuthSessionGen()
    setRotatingKey(true)
    try {
      const res = await api.rotateApiKey()
      if (
        !mountedRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        startEpoch !== getClientCacheEpoch()
      ) {
        return
      }
      bumpConfigWriteVersion(['api_key'])
      const baseSettings = getCachedSettings() ?? settingsRef.current
      if (baseSettings) {
        commitSettingsSnapshot({ ...baseSettings, api_key: res.api_key }, startEpoch, startAuthGen)
      }
      const cachedFull = getCachedFullConfig()
      if (cachedFull) {
        setCachedFullConfig(cachedFull, startEpoch)
      }
      setSavedCfg((prev) => (prev ? sanitizeFullConfigForCache(prev) : prev))
      setCfg((prev) => (prev ? sanitizeFullConfigForCache(prev) : prev))
      if (!privacyMode) {
        setShowKey(true)
      }
      setConfirmRotateKey(false)
      toast.success('已生成新的 API Key 并写入 config.yaml')
    } catch (err: any) {
      if (mountedRef.current) {
        toastPrivacyError(err, '重置 API Key 失败')
      }
    } finally {
      if (mountedRef.current) {
        setRotatingKey(false)
      }
    }
  }

  const handleChangePwd = async (e: React.FormEvent) => {
    e.preventDefault()
    if (changingPwd) return
    setPwdError(null)
    const nextUsername = newUser.trim()
    if (!nextUsername) {
      setPwdError('管理员用户名不能为空')
      return
    }
    if (!curPwd) {
      setPwdError('请输入当前登录密码以验证身份')
      return
    }
    if (newPwd.length < 6) {
      setPwdError('新密码长度至少为 6 位')
      return
    }
    const startEpoch = getClientCacheEpoch()
    const startAuthGen = getAuthSessionGen()
    setChangingPwd(true)
    try {
      await api.changePassword(curPwd, newPwd, nextUsername)
      // P1-R03 & P1-01: Verify auth session generation, cache epoch & mount state BEFORE bumping write version,
      // mutating cache/state, or invoking parent onUsernameChange!
      if (
        !mountedRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        startEpoch !== getClientCacheEpoch()
      ) {
        return
      }
      bumpConfigWriteVersion(['username'])
      const baseSettings = getCachedSettings() ?? settingsRef.current
      if (baseSettings) {
        commitSettingsSnapshot({ ...baseSettings, username: nextUsername }, startEpoch, startAuthGen)
      }
      setNewUser(nextUsername)
      onUsernameChange?.(nextUsername)
      setCurPwd('')
      setNewPwd('')
      setPwdError(null)
      toast.success('登录账号与密码已更新并写入 config.yaml')
    } catch (err: any) {
      if (mountedRef.current) {
        const msg = err?.message || '修改密码失败，请检查当前密码是否正确'
        setPwdError(msg)
        toastPrivacyError(err, '修改密码失败，请检查当前密码是否正确')
      }
    } finally {
      if (mountedRef.current) {
        setChangingPwd(false)
      }
    }
  }

  // Category folder visual editor helpers
  const categories = cfg?.category_folder || []
  const setCategories = (next: any[]) => updateCfg((prev) => ({ ...prev, category_folder: next }))

  const addCategory = () => {
    if (privacyMode) {
      toast.info('隐私脱敏模式已开启，关闭顶栏隐私开关后可修改分类目录')
      return
    }
    const idx = categories.length + 1
    setCategories([
      ...categories,
      { name: `cat_${idx}`, display_name: `新分类 ${idx}`, path_map: [{ name: '默认目录', path: '/115BotDownload' }] },
    ])
  }

  const updateCatField = (cIdx: number, field: string, value: string) => {
    if (privacyMode) return
    setCategories(categories.map((c, i) => (i === cIdx ? { ...c, [field]: value } : c)))
  }

  const removeCategory = (cIdx: number) => {
    if (privacyMode) {
      toast.info('隐私脱敏模式已开启，关闭顶栏隐私开关后可修改分类目录')
      return
    }
    setCategories(categories.filter((_, i) => i !== cIdx))
  }

  const addSubPath = (cIdx: number) => {
    if (privacyMode) {
      toast.info('隐私脱敏模式已开启，关闭顶栏隐私开关后可修改分类目录')
      return
    }
    setCategories(
      categories.map((c, i) =>
        i === cIdx ? { ...c, path_map: [...(c.path_map || []), { name: '子目录', path: '/115BotDownload/Sub' }] } : c,
      ),
    )
  }

  const updateSubPath = (cIdx: number, pIdx: number, field: 'name' | 'path', value: string) => {
    if (privacyMode) return
    setCategories(
      categories.map((c, i) =>
        i === cIdx
          ? {
              ...c,
              path_map: (c.path_map || []).map((pm, j) => (j === pIdx ? { ...pm, [field]: value } : pm)),
            }
          : c,
      ),
    )
  }

  const removeSubPath = (cIdx: number, pIdx: number) => {
    if (privacyMode) {
      toast.info('隐私脱敏模式已开启，关闭顶栏隐私开关后可修改分类目录')
      return
    }
    setCategories(
      categories.map((c, i) =>
        i === cIdx ? { ...c, path_map: (c.path_map || []).filter((_, j) => j !== pIdx) } : c,
      ),
    )
  }

  const tgState = cfg?.tg_status?.state || 'unconfigured'
  const tgBadge = (() => {
    const botHandle = cfg?.tg_status?.bot_username
      ? privacyMode
        ? maskAccount(cfg.tg_status.bot_username)
        : cfg.tg_status.bot_username
      : ''
    switch (tgState) {
      case 'running':
        return { text: `在线 ${botHandle}`.trim(), bg: 'var(--success-soft)', fg: 'var(--success)', border: 'var(--success-border)' }
      case 'starting':
        return { text: '启动中', bg: 'var(--info-soft)', fg: 'var(--info)', border: 'var(--info-border)' }
      case 'unconfigured':
        return { text: '未配置 Token', bg: 'var(--warning-soft)', fg: 'var(--warning)', border: 'var(--warning-border)' }
      case 'error':
        return { text: '运行异常', bg: 'var(--danger-soft)', fg: 'var(--danger)', border: 'var(--danger-border)' }
      default:
        return { text: tgState === 'disabled' ? '已关闭' : '已停止', bg: 'var(--bg-subtle)', fg: 'var(--text-secondary)', border: 'var(--border-strong)' }
    }
  })()

  const origin = typeof window !== 'undefined' ? window.location.origin : 'https://panel.example.com'
  const meta = SECTION_META[section]
  const showStickySave = section === 'core' || section === 'media'
  const stickySaveVisible = Boolean(showStickySave && cfg && dirty)

  // P2-R01 & P1-1: Measure actual viewport-bottom clearance of sticky save bar (handles both stuck-bottom & short-page natural-flow)
  useEffect(() => {
    if (!onSaveBarHeightChange) return
    if (!stickySaveVisible) {
      onSaveBarHeightChange(0)
      return
    }
    const el = saveBarRef.current
    if (!el) {
      onSaveBarHeightChange(68)
      return
    }
    const report = () => {
      const rect = el.getBoundingClientRect()
      if (rect.height <= 0 || rect.bottom <= 0 || rect.top >= window.innerHeight) {
        onSaveBarHeightChange(0)
        return
      }
      const fromBottom = Math.max(
        Math.ceil(rect.height) + 12,
        Math.ceil(window.innerHeight - rect.top),
      )
      onSaveBarHeightChange(fromBottom)
    }
    report()
    window.addEventListener('resize', report)
    window.addEventListener('scroll', report, { passive: true })
    let ro: ResizeObserver | null = null
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(report)
      ro.observe(el)
      if (el.parentElement) ro.observe(el.parentElement)
    }
    return () => {
      window.removeEventListener('resize', report)
      window.removeEventListener('scroll', report)
      ro?.disconnect()
      onSaveBarHeightChange(0)
    }
  }, [stickySaveVisible, section, onSaveBarHeightChange])
  const activeRetryCapLabel =
    settings?.retry_cap_options?.find((opt) => opt.hours === settings.retry_max_wait_hours)?.label ||
    `${settings?.retry_max_wait_hours ?? 24} 小时`
  const retryWaitSegments = (settings?.retry_wait_chain || '')
    .split(/\s*(?:→|->)\s*/)
    .map((seg) => seg.trim())
    .filter(Boolean)

  const retryBudgetStatus = settings?.retry_budget
  const retryBudgetDailyUsed = retryBudgetStatus?.daily_used ?? 0
  const retryBudgetDailyRemaining =
    retryBudgetStatus?.daily_remaining ?? Math.max(0, resolvedBudgetDaily - retryBudgetDailyUsed)
  const retryBudgetDailyRounds = retryBudgetStatus?.daily_rounds ?? 0
  const retryBacklogGroups = retryBudgetStatus?.backlog_groups ?? 0
  const retryBacklogItems = retryBudgetStatus?.backlog_items ?? 0
  const retryDueItems = retryBudgetStatus?.due_items ?? 0
  const retryDailyUsedPct =
    resolvedBudgetDaily > 0
      ? Math.min(100, Math.round((retryBudgetDailyUsed / resolvedBudgetDaily) * 100))
      : 0
  const perRoundPresetList =
    settings?.retry_budget_options?.per_round?.length
      ? settings.retry_budget_options.per_round
      : DEFAULT_RETRY_BUDGET_OPTIONS.per_round
  const dailyPresetList = (() => {
    const base = settings?.retry_budget_options?.daily?.length
      ? settings.retry_budget_options.daily
      : DEFAULT_RETRY_BUDGET_OPTIONS.daily
    return base.includes(0) ? base : [0, ...base]
  })()
  const quotaReservePresetList =
    settings?.retry_budget_options?.quota_reserve?.length
      ? settings.retry_budget_options.quota_reserve
      : DEFAULT_RETRY_BUDGET_OPTIONS.quota_reserve
  const backlogStrategyOptions =
    settings?.retry_budget_options?.backlog_strategies?.length
      ? settings.retry_budget_options.backlog_strategies
      : DEFAULT_BACKLOG_STRATEGIES
  const activeBacklogStrategyLabel =
    backlogStrategyOptions.find((s) => s.value === resolvedBacklogStrategy)?.label ||
    retryBudgetStatus?.backlog_strategy_label ||
    '新任务优先'
  const isBudgetPatching =
    patchingField === 'retry_budget_per_round' ||
    patchingField === 'retry_budget_daily' ||
    patchingField === 'retry_quota_reserve' ||
    patchingField === 'retry_backlog_strategy'

  const handleBacklogStrategyKeyDown = (
    e: React.KeyboardEvent<HTMLButtonElement>,
    idx: number,
  ) => {
    if (patchingField !== null || backlogStrategyOptions.length === 0) return
    const len = backlogStrategyOptions.length
    let nextIdx = -1
    if (e.key === 'ArrowRight' || e.key === 'ArrowDown') nextIdx = (idx + 1) % len
    else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') nextIdx = (idx - 1 + len) % len
    else if (e.key === 'Home') nextIdx = 0
    else if (e.key === 'End') nextIdx = len - 1
    if (nextIdx >= 0) {
      e.preventDefault()
      const opt = backlogStrategyOptions[nextIdx]
      backlogStrategyBtnRefs.current[nextIdx]?.focus()
      if (opt && opt.value !== resolvedBacklogStrategy) {
        void patchQuick(
          'retry_backlog_strategy',
          { retry_backlog_strategy: opt.value },
          `积压处理策略已切换为「${opt.label}」`,
        )
      }
    }
  }

  const needsSettingsMissing = section === 'general' && !settings
  const needsCfgMissing = (section === 'core' || section === 'media') && !cfg
  const sectionMissingData = needsSettingsMissing || needsCfgMissing

  return (
    <motion.div
      key={section}
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.16, ease: [0.23, 1, 0.32, 1] }}
      className={`space-y-5 max-w-[760px] mx-auto ${
        showStickySave && dirty ? 'pb-16 lg:pb-2' : ''
      }`}
    >
      {/* Section Header */}
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h1 className="text-lg sm:text-xl font-semibold tracking-tight" style={{ color: 'var(--text-primary)' }}>
            {meta.title}
          </h1>
          <p className="text-xs mt-0.5 leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
            {meta.subtitle}（Schema v{cfg?.config_version ?? 2} · DB v{cfg?.db_schema_version ?? 2}）
          </p>
        </div>
      </div>

      {/* Section-Level Initial Skeleton or Fault Retry Card (eliminates white screens) */}
      {sectionMissingData && loading ? (
        <SettingsSectionSkeleton />
      ) : sectionMissingData ? (
        <div
          role="alert"
          className="em-panel rounded-2xl text-center space-y-3.5 py-8"
          style={{ borderColor: 'var(--danger-border)' }}
        >
          <div
            className="w-10 h-10 rounded-xl mx-auto flex items-center justify-center"
            style={{ backgroundColor: 'var(--danger-soft)', color: 'var(--danger)' }}
          >
            <AlertTriangle className="w-5 h-5" />
          </div>
          <div className="space-y-1">
            <h2 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
              系统配置加载失败
            </h2>
            <p className="text-xs leading-relaxed" style={{ color: 'var(--danger)' }}>
              {loadError
                ? getPrivacySafeErrorMessage(loadError, '系统配置加载失败', privacyMode)
                : '系统配置尚未完成加载或期间发生并发更新，请点击重试获取最新配置'}
            </p>
          </div>
          <button
            type="button"
            onClick={() => void loadAll(false)}
            className="em-btn-primary h-9 min-w-[116px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            立即重试
          </button>
        </div>
      ) : null}

      {/* SECTION 1: 常规运行 */}
      {section === 'general' && settings && (
        <div className="space-y-4">
          <CollapsiblePanel
            settingId="auto-retry"
            scrollMarginClassName="scroll-mt-28"
            title="自动重试机制"
            summary={
              settings.auto_retry_enabled
                ? `已开启 · 上限 ${activeRetryCapLabel} · 今日预算 ${retryBudgetDailyUsed.toLocaleString()} / ${resolvedBudgetDaily.toLocaleString()} 条`
                : `默认关闭；已预配每日上限 ${resolvedBudgetDaily.toLocaleString()} 条 · ${activeBacklogStrategyLabel}，开启后立即生效`
            }
            icon={<RefreshCw className="w-4 h-4" />}
            badge={
              patchingField === 'auto_retry_enabled' ? (
                <span className="inline-flex items-center gap-1 text-xs" style={{ color: 'var(--accent)' }}>
                  <Loader2 data-loading-spinner="true" className="w-3 h-3 animate-spin" />
                  保存中…
                </span>
              ) : (
                <span
                  className="text-xs font-medium px-2 py-0.5 rounded-full"
                  style={{
                    backgroundColor: settings.auto_retry_enabled
                      ? 'var(--success-soft)'
                      : 'var(--bg-subtle)',
                    color: settings.auto_retry_enabled
                      ? 'var(--success)'
                      : 'var(--text-secondary)',
                    border: `1px solid ${
                      settings.auto_retry_enabled
                        ? 'var(--success-border)'
                        : 'var(--border-subtle)'
                    }`,
                  }}
                >
                  {settings.auto_retry_enabled ? '已开启' : '已关闭'}
                </span>
              )
            }
            headerRight={
              <EmeraldSwitch
                checked={Boolean(settings.auto_retry_enabled)}
                disabled={patchingField !== null}
                onChange={(next) =>
                  void patchQuick(
                    'auto_retry_enabled',
                    { auto_retry_enabled: next },
                    next ? '已开启自动重试机制' : '已关闭自动重试机制',
                  )
                }
                ariaLabel="切换自动重试机制"
              />
            }
            defaultOpen={true}
          >
            <div className="space-y-4">
              {showRetryGuide && settings.auto_retry_enabled && (
                <div
                  className="rounded-lg p-3.5 text-xs space-y-1.5"
                  style={{
                    backgroundColor: 'var(--accent-soft)',
                    border: '1px solid var(--accent-border)',
                    color: 'var(--text-primary)',
                  }}
                >
                  <div className="flex items-center gap-1.5 font-semibold" style={{ color: 'var(--accent-ink)' }}>
                    <Info className="w-3.5 h-3.5 shrink-0" />
                    自动重试使用说明
                  </div>
                  <ol
                    className="list-decimal list-inside space-y-1 leading-relaxed"
                    style={{ color: 'var(--text-secondary)' }}
                  >
                    <li>
                      <strong style={{ color: 'var(--text-primary)' }}>触发条件</strong>
                      ：离线任务在对话内超时，或连续 10 分钟无进度变化时，会自动转入后台重试队列。
                    </li>
                    <li>
                      <strong style={{ color: 'var(--text-primary)' }}>2 倍指数退避</strong>
                      ：每轮自动重新向 115 提交未完成的磁力，本轮等待时间是上一轮的 2 倍，尽量减少接口调用频率。
                    </li>
                    <li>
                      <strong style={{ color: 'var(--text-primary)' }}>当前最长等待上限</strong>：
                      <strong className="tabular-nums" style={{ color: 'var(--text-primary)' }}>
                        {activeRetryCapLabel}
                      </strong>
                      {settings.retry_attempt_count ? `（共 ${settings.retry_attempt_count} 次尝试）` : ''}
                    </li>
                    <li>
                      <strong style={{ color: 'var(--text-primary)' }}>随时管理</strong>
                      ：可在「任务队列 → 待重试」查看尝试次数与下次重试时间，也可随时手动点击「立即重试」或关闭开关。
                    </li>
                  </ol>
                </div>
              )}

              <div
                data-setting-id="retry-max-wait"
                className="scroll-mt-28 pt-3.5 space-y-2.5"
                style={{ borderTop: '1px solid var(--border-subtle)' }}
              >
                <LockedControlGuard
                  locked={!settings.auto_retry_enabled}
                  reason="自动重试机制当前处于关闭状态，等待上限暂不生效；开启上方总开关后可选择退避档位。"
                  actionLabel="开启自动重试"
                  onAction={() =>
                    void patchQuick(
                      'auto_retry_enabled',
                      { auto_retry_enabled: true },
                      '已开启自动重试机制',
                    )
                  }
                >
                  <div className="space-y-2.5">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                        最长等待上限（每次间隔翻倍，达到上限后自动标记为已失败）
                      </span>
                      {patchingField === 'retry_max_wait_hours' && (
                        <span className="inline-flex items-center gap-1 text-xs" style={{ color: 'var(--accent)' }}>
                          <Loader2 data-loading-spinner="true" className="w-3 h-3 animate-spin" />
                          保存中…
                        </span>
                      )}
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      {(settings.retry_cap_options || []).map((opt) => {
                        const active = settings.retry_max_wait_hours === opt.hours
                        return (
                          <button
                            key={opt.hours}
                            type="button"
                            disabled={patchingField !== null}
                            onClick={() =>
                              void patchQuick(
                                'retry_max_wait_hours',
                                { retry_max_wait_hours: opt.hours },
                                `重试上限已改为 ${opt.label}`,
                              )
                            }
                            className="h-8 px-3 rounded-lg text-xs font-medium transition-[background-color,border-color,transform] active:scale-[0.97] disabled:opacity-50"
                            style={{
                              backgroundColor: active ? 'var(--accent-solid)' : 'var(--bg-subtle)',
                              color: active ? 'var(--accent-solid-fg)' : 'var(--text-primary)',
                              border: `1px solid ${active ? 'var(--accent-solid)' : 'var(--border-control)'}`,
                            }}
                          >
                            {opt.label}
                          </button>
                        )
                      })}
                    </div>
                    {retryWaitSegments.length > 0 && (
                      <div
                        className="rounded-lg px-3 py-2 text-xs font-mono tabular-nums flex flex-wrap items-center gap-x-1 gap-y-0.5"
                        style={{
                          backgroundColor: 'var(--bg-subtle)',
                          border: '1px solid var(--border-subtle)',
                          color: 'var(--text-secondary)',
                        }}
                      >
                        <span className="whitespace-nowrap">
                          退避序列（共 {settings.retry_attempt_count} 次）：
                        </span>
                        {retryWaitSegments.map((seg, idx) => (
                          <React.Fragment key={`chain-${seg}-${idx}`}>
                            {idx > 0 && (
                              <ArrowRight
                                className="w-3 h-3 shrink-0"
                                style={{ color: 'var(--text-muted)' }}
                                aria-hidden="true"
                              />
                            )}
                            <span className="whitespace-nowrap">{seg}</span>
                          </React.Fragment>
                        ))}
                      </div>
                    )}
                  </div>
                </LockedControlGuard>
              </div>

              {/* Auto-Retry Overall Budget Protection & Backlog Strategy (Demand-Driven: ALWAYS editable even when switch is OFF) */}
              <div
                data-setting-id="retry-budget"
                className="scroll-mt-28 pt-4 space-y-4"
                style={{ borderTop: '1px solid var(--border-subtle)' }}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <Shield className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
                    <span className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                      预算保护与积压策略
                    </span>
                  </div>
                  <span
                    className="text-xs font-medium min-w-[64px] text-right inline-flex items-center justify-end gap-1"
                    style={{ color: 'var(--accent-ink)' }}
                    aria-live="polite"
                  >
                    {isBudgetPatching && (
                      <>
                        <Loader2 data-loading-spinner="true" className="w-3 h-3 animate-spin shrink-0" />
                        <span>保存中…</span>
                      </>
                    )}
                  </span>
                </div>

                {/* Demand-Driven Notice when master switch is OFF */}
                {!settings.auto_retry_enabled && (
                  <div
                    className="rounded-lg px-3.5 py-2.5 text-xs flex items-start gap-2 leading-relaxed"
                    style={{
                      backgroundColor: 'var(--info-soft)',
                      border: '1px solid var(--info-border)',
                      color: 'var(--text-primary)',
                    }}
                  >
                    <Info className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--info)' }} />
                    <span>
                      开关关闭中：当前预算与积压策略已保存，开启自动重试后立即生效（可先安心调好限额再打开总开关）。
                    </span>
                  </div>
                )}

                {/* Runtime Budget Summary Strip */}
                <div
                  className="rounded-xl p-3.5 space-y-2.5 text-xs"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    border: '1px solid var(--border-subtle)',
                  }}
                >
                  <div className="flex flex-wrap items-baseline justify-between gap-2 tabular-nums">
                    <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                      <span style={{ color: 'var(--text-secondary)' }}>今日自动重试</span>
                      {resolvedBudgetDaily === 0 ? (
                        <strong style={{ color: 'var(--warning)' }}>
                          已暂停自动提交（每日上限 0 条 · 今日已用 {retryBudgetDailyUsed.toLocaleString()} 条）
                        </strong>
                      ) : (
                        <>
                          <strong style={{ color: 'var(--text-primary)' }}>
                            {retryBudgetDailyUsed.toLocaleString()} / {resolvedBudgetDaily.toLocaleString()} 条
                          </strong>
                          <span style={{ color: 'var(--text-secondary)' }}>
                            剩余 {retryBudgetDailyRemaining.toLocaleString()} 条
                            {retryBudgetDailyRounds > 0 ? ` · 已执行 ${retryBudgetDailyRounds} 轮` : ''}
                          </span>
                        </>
                      )}
                    </div>
                    <div className="font-medium" style={{ color: 'var(--text-primary)' }}>
                      积压 {retryBacklogGroups.toLocaleString()} 组 · {retryBacklogItems.toLocaleString()} 条链接
                      {retryDueItems > 0 ? (
                        <span style={{ color: 'var(--text-secondary)' }}>
                          （{retryDueItems.toLocaleString()} 条已到期）
                        </span>
                      ) : null}
                    </div>
                  </div>

                  <div
                    className="w-full h-2 rounded-full overflow-hidden"
                    style={{ backgroundColor: 'var(--bg-surface)', border: '1px solid var(--border-subtle)' }}
                  >
                    <div
                      className="h-full rounded-full transition-[width] duration-300"
                      style={{
                        width: `${resolvedBudgetDaily === 0 ? 100 : retryDailyUsedPct}%`,
                        backgroundColor:
                          resolvedBudgetDaily === 0
                            ? 'var(--warning)'
                            : retryDailyUsedPct >= 100
                            ? 'var(--danger)'
                            : retryDailyUsedPct >= 80
                            ? 'var(--warning)'
                            : 'var(--accent)',
                        opacity: resolvedBudgetDaily === 0 ? 0.55 : 1,
                      }}
                    />
                  </div>

                  {(resolvedBudgetDaily === 0 && (retryDueItems > 0 || retryBacklogItems > 0)) ? (
                    <div
                      className="rounded-lg px-3 py-2 flex items-start gap-2 leading-relaxed"
                      style={{
                        backgroundColor: 'var(--warning-soft)',
                        border: '1px solid var(--warning-border)',
                        color: 'var(--text-primary)',
                      }}
                    >
                      <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--warning)' }} />
                      <span>
                        每日提交上限当前为 <strong className="tabular-nums">0</strong>，自动重试将暂停向 115 提交任务（手动立即重试不受影响）；调高每日上限后将恢复分批消化。
                      </span>
                    </div>
                  ) : resolvedBudgetDaily > 0 && retryDueItems > resolvedBudgetDaily ? (
                    <div
                      className="rounded-lg px-3 py-2 flex items-start gap-2 leading-relaxed"
                      style={{
                        backgroundColor: 'var(--warning-soft)',
                        border: '1px solid var(--warning-border)',
                        color: 'var(--text-primary)',
                      }}
                    >
                      <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--warning)' }} />
                      <span className="tabular-nums">
                        当前到期积压（<strong>{retryDueItems.toLocaleString()}</strong> 条链接）大于每日上限（
                        <strong>{resolvedBudgetDaily.toLocaleString()}</strong> 条），预算保护将按「
                        <strong>{activeBacklogStrategyLabel}</strong>」策略分批限流消化，避免一次性耗尽 115 离线配额。
                      </span>
                    </div>
                  ) : null}
                </div>

                {/* 3 Numeric Budget Controls (Preset Capsules + Direct Numeric Input) */}
                <div className="space-y-4">
                  {/* 1. Per-Round Cap */}
                  <div className="space-y-1.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <label
                        htmlFor="em-retry-per-round"
                        className="text-xs font-medium"
                        style={{ color: 'var(--text-primary)' }}
                      >
                        每轮最多提交（条 / 轮）
                      </label>
                      <span className="text-xs tabular-nums" style={{ color: 'var(--text-muted)' }}>
                        允许范围 1–500
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      {perRoundPresetList.map((val) => {
                        const active = resolvedBudgetPerRound === val
                        return (
                          <button
                            key={`pr-${val}`}
                            type="button"
                            disabled={patchingField !== null}
                            onClick={() =>
                              applyBudgetPreset('retry_budget_per_round', '每轮最多提交', val, resolvedBudgetPerRound)
                            }
                            className="h-8 px-3 rounded-lg text-xs font-medium tabular-nums transition-[background-color,border-color,transform] active:scale-[0.97] disabled:opacity-50"
                            style={{
                              backgroundColor: active ? 'var(--accent-solid)' : 'var(--bg-subtle)',
                              color: active ? 'var(--accent-solid-fg)' : 'var(--text-primary)',
                              border: `1px solid ${active ? 'var(--accent-solid)' : 'var(--border-control)'}`,
                            }}
                          >
                            {val} 条
                          </button>
                        )
                      })}
                      <div className="inline-flex items-center gap-1.5 ml-auto sm:ml-1">
                        <input
                          id="em-retry-per-round"
                          type="number"
                          inputMode="numeric"
                          min={1}
                          max={500}
                          step={1}
                          disabled={patchingField !== null}
                          value={budgetDrafts.retry_budget_per_round}
                          onChange={(e) => {
                            budgetCommitGuardRef.current.retry_budget_per_round = false
                            setBudgetDrafts((prev) => ({
                              ...prev,
                              retry_budget_per_round: e.target.value,
                            }))
                          }}
                          onBlur={() =>
                            commitBudgetNumber(
                              'retry_budget_per_round',
                              '每轮最多提交',
                              1,
                              500,
                              resolvedBudgetPerRound,
                              'blur',
                            )
                          }
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') {
                              e.preventDefault()
                              commitBudgetNumber(
                                'retry_budget_per_round',
                                '每轮最多提交',
                                1,
                                500,
                                resolvedBudgetPerRound,
                                'enter',
                              )
                            }
                          }}
                          className="em-input !w-24 h-8 px-2.5 text-right text-base sm:text-xs font-mono tabular-nums disabled:opacity-50"
                        />
                        <span className="text-xs shrink-0" style={{ color: 'var(--text-secondary)' }}>
                          条
                        </span>
                      </div>
                    </div>
                    <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                      单次定时调度最多向 115 重新提交的链接数量，避免短时间集中调用触发风控；回车或失焦自动校验保存。
                    </p>
                  </div>

                  {/* 2. Daily Limit */}
                  <div className="space-y-1.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <label
                        htmlFor="em-retry-daily"
                        className="text-xs font-medium"
                        style={{ color: 'var(--text-primary)' }}
                      >
                        每日提交上限（条 / 天）
                      </label>
                      <span className="text-xs tabular-nums" style={{ color: 'var(--text-muted)' }}>
                        允许范围 0–5000 · 0 表示暂停自动提交
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      {dailyPresetList.map((val) => {
                        const active = resolvedBudgetDaily === val
                        return (
                          <button
                            key={`dl-${val}`}
                            type="button"
                            disabled={patchingField !== null}
                            onClick={() =>
                              applyBudgetPreset('retry_budget_daily', '每日提交上限', val, resolvedBudgetDaily)
                            }
                            className="h-8 px-3 rounded-lg text-xs font-medium tabular-nums transition-[background-color,border-color,transform] active:scale-[0.97] disabled:opacity-50"
                            style={{
                              backgroundColor: active ? 'var(--accent-solid)' : 'var(--bg-subtle)',
                              color: active ? 'var(--accent-solid-fg)' : 'var(--text-primary)',
                              border: `1px solid ${active ? 'var(--accent-solid)' : 'var(--border-control)'}`,
                            }}
                          >
                            {val === 0 ? '0（暂停）' : `${val} 条`}
                          </button>
                        )
                      })}
                      <div className="inline-flex items-center gap-1.5 ml-auto sm:ml-1">
                        <input
                          id="em-retry-daily"
                          type="number"
                          inputMode="numeric"
                          min={0}
                          max={5000}
                          step={1}
                          disabled={patchingField !== null}
                          value={budgetDrafts.retry_budget_daily}
                          onChange={(e) => {
                            budgetCommitGuardRef.current.retry_budget_daily = false
                            setBudgetDrafts((prev) => ({
                              ...prev,
                              retry_budget_daily: e.target.value,
                            }))
                          }}
                          onBlur={() =>
                            commitBudgetNumber(
                              'retry_budget_daily',
                              '每日提交上限',
                              0,
                              5000,
                              resolvedBudgetDaily,
                              'blur',
                            )
                          }
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') {
                              e.preventDefault()
                              commitBudgetNumber(
                                'retry_budget_daily',
                                '每日提交上限',
                                0,
                                5000,
                                resolvedBudgetDaily,
                                'enter',
                              )
                            }
                          }}
                          className="em-input !w-24 h-8 px-2.5 text-right text-base sm:text-xs font-mono tabular-nums disabled:opacity-50"
                        />
                        <span className="text-xs shrink-0" style={{ color: 'var(--text-secondary)' }}>
                          条
                        </span>
                      </div>
                    </div>
                    <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                      每天累计允许自动重试提交的链接总量（北京时间 00:00 自动归零）；设为 0 表示暂停自动提交，不影响手动点击重试。
                    </p>
                  </div>

                  {/* 3. Manual Quota Reserve */}
                  <div className="space-y-1.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <label
                        htmlFor="em-retry-reserve"
                        className="text-xs font-medium"
                        style={{ color: 'var(--text-primary)' }}
                      >
                        预留手动配额（条）
                      </label>
                      <span className="text-xs tabular-nums" style={{ color: 'var(--text-muted)' }}>
                        允许范围 0–2000
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      {quotaReservePresetList.map((val) => {
                        const active = resolvedQuotaReserve === val
                        return (
                          <button
                            key={`qr-${val}`}
                            type="button"
                            disabled={patchingField !== null}
                            onClick={() =>
                              applyBudgetPreset('retry_quota_reserve', '预留手动配额', val, resolvedQuotaReserve)
                            }
                            className="h-8 px-3 rounded-lg text-xs font-medium tabular-nums transition-[background-color,border-color,transform] active:scale-[0.97] disabled:opacity-50"
                            style={{
                              backgroundColor: active ? 'var(--accent-solid)' : 'var(--bg-subtle)',
                              color: active ? 'var(--accent-solid-fg)' : 'var(--text-primary)',
                              border: `1px solid ${active ? 'var(--accent-solid)' : 'var(--border-control)'}`,
                            }}
                          >
                            {val === 0 ? '0（不预留）' : `${val} 条`}
                          </button>
                        )
                      })}
                      <div className="inline-flex items-center gap-1.5 ml-auto sm:ml-1">
                        <input
                          id="em-retry-reserve"
                          type="number"
                          inputMode="numeric"
                          min={0}
                          max={2000}
                          step={1}
                          disabled={patchingField !== null}
                          value={budgetDrafts.retry_quota_reserve}
                          onChange={(e) => {
                            budgetCommitGuardRef.current.retry_quota_reserve = false
                            setBudgetDrafts((prev) => ({
                              ...prev,
                              retry_quota_reserve: e.target.value,
                            }))
                          }}
                          onBlur={() =>
                            commitBudgetNumber(
                              'retry_quota_reserve',
                              '预留手动配额',
                              0,
                              2000,
                              resolvedQuotaReserve,
                              'blur',
                            )
                          }
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') {
                              e.preventDefault()
                              commitBudgetNumber(
                                'retry_quota_reserve',
                                '预留手动配额',
                                0,
                                2000,
                                resolvedQuotaReserve,
                                'enter',
                              )
                            }
                          }}
                          className="em-input !w-24 h-8 px-2.5 text-right text-base sm:text-xs font-mono tabular-nums disabled:opacity-50"
                        />
                        <span className="text-xs shrink-0" style={{ color: 'var(--text-secondary)' }}>
                          条
                        </span>
                      </div>
                    </div>
                    <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                      当 115 账号剩余离线配额低于或等于该阈值时，自动跳过本轮重试，优先保留配额给你手动添加下载。
                    </p>
                  </div>
                </div>

                {/* Backlog Strategy Radio Cards (role="radiogroup" / role="radio") */}
                <div className="space-y-2 pt-1">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                      积压任务处理策略
                    </span>
                    <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                      当前：{activeBacklogStrategyLabel}
                    </span>
                  </div>
                  <div
                    role="radiogroup"
                    aria-label="积压任务处理策略"
                    className="grid grid-cols-1 sm:grid-cols-3 gap-2.5"
                  >
                    {backlogStrategyOptions.map((opt, idx) => {
                      const checked = resolvedBacklogStrategy === opt.value
                      return (
                        <button
                          key={opt.value}
                          ref={(el) => {
                            backlogStrategyBtnRefs.current[idx] = el
                          }}
                          type="button"
                          role="radio"
                          aria-checked={checked}
                          tabIndex={checked ? 0 : -1}
                          disabled={patchingField !== null}
                          onKeyDown={(e) => handleBacklogStrategyKeyDown(e, idx)}
                          onClick={() => {
                            if (patchingField !== null || checked) return
                            void patchQuick(
                              'retry_backlog_strategy',
                              { retry_backlog_strategy: opt.value },
                              `积压处理策略已切换为「${opt.label}」`,
                            )
                          }}
                          className="flex flex-col items-start text-left min-w-0 w-full rounded-xl p-3 cursor-pointer transition-[background-color,border-color,transform] duration-150 active:scale-[0.98] disabled:opacity-55"
                          style={{
                            backgroundColor: checked ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                            border: `1px solid ${checked ? 'var(--accent)' : 'var(--border-control)'}`,
                          }}
                        >
                          <div className="flex items-center justify-between gap-2 w-full">
                            <span
                              className="text-xs font-semibold"
                              style={{ color: checked ? 'var(--accent-ink)' : 'var(--text-primary)' }}
                            >
                              {opt.label}
                            </span>
                            <span
                              className="w-4 h-4 rounded-full inline-flex items-center justify-center shrink-0"
                              style={{
                                backgroundColor: checked ? 'var(--accent-solid)' : 'transparent',
                                color: checked ? 'var(--accent-solid-fg)' : 'transparent',
                                border: `1.5px solid ${checked ? 'var(--accent-solid)' : 'var(--border-control)'}`,
                              }}
                              aria-hidden="true"
                            >
                              {checked && <Check className="w-3 h-3" />}
                            </span>
                          </div>
                          <span
                            className="mt-1.5 text-xs leading-relaxed"
                            style={{ color: 'var(--text-secondary)' }}
                          >
                            {opt.description}
                          </span>
                        </button>
                      )
                    })}
                  </div>
                </div>
              </div>
            </div>
          </CollapsiblePanel>

          <CollapsiblePanel
            settingId="notify-tg"
            scrollMarginClassName="scroll-mt-28"
            title="Web / API 下载完成同步通知 Telegram"
            summary="开启后，从 Web 面板或 REST API 投递的下载任务完成时会向 Telegram 推送汇总消息"
            icon={<Send className="w-4 h-4" />}
            badge={
              patchingField === 'notify_tg_on_web_download' ? (
                <span className="inline-flex items-center gap-1 text-xs" style={{ color: 'var(--accent)' }}>
                  <Loader2 data-loading-spinner="true" className="w-3 h-3 animate-spin" />
                  保存中…
                </span>
              ) : (
                <span
                  className="text-xs font-medium px-2 py-0.5 rounded-full"
                  style={{
                    backgroundColor: tgBadge.bg,
                    color: tgBadge.fg,
                    border: `1px solid ${tgBadge.border}`,
                  }}
                >
                  TG Bot：{tgBadge.text}
                </span>
              )
            }
            headerRight={
              <EmeraldSwitch
                checked={Boolean(settings.notify_tg_on_web_download)}
                disabled={patchingField !== null}
                onChange={(next) =>
                  void patchQuick(
                    'notify_tg_on_web_download',
                    { notify_tg_on_web_download: next },
                    '已更新 Telegram 通知设置',
                  )
                }
                ariaLabel="切换 Telegram 同步通知"
              />
            }
            defaultOpen={true}
          >
            <div className="space-y-4">
              {tgState !== 'running' && (
                <button
                  type="button"
                  onClick={() => {
                    onSectionChange('core')
                    scrollToSettingAnchor('tg-bot')
                  }}
                  className="text-xs font-medium hover:underline inline-flex items-center gap-1"
                  style={{ color: 'var(--accent-ink)' }}
                >
                  <span>前往核心凭证检查或启用 Telegram Bot</span>
                  <ArrowRight className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                </button>
              )}

              <div
                data-setting-id="default-save-path"
                className="scroll-mt-28 pt-3.5 flex flex-wrap items-center justify-between gap-3 text-xs"
                style={{ borderTop: '1px solid var(--border-subtle)' }}
              >
                <div className="min-w-0 truncate" style={{ color: 'var(--text-secondary)' }}>
                  当前记忆默认目录：
                  <code className="font-mono font-medium ml-1" style={{ color: 'var(--accent-ink)' }}>
                    {settings.default_save_path
                      ? privacyMode
                        ? maskPath(settings.default_save_path)
                        : settings.default_save_path
                      : '未设置'}
                  </code>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    disabled={resettingPath}
                    onClick={() => void handleResetDefaultPath()}
                    className="em-btn-secondary h-8 min-w-[116px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
                  >
                    {resettingPath ? (
                      <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                    ) : (
                      <RotateCcw className="w-3.5 h-3.5 shrink-0" />
                    )}
                    <span>{resettingPath ? '重置中…' : '重置默认目录'}</span>
                  </button>
                  <button
                    type="button"
                    disabled={reloadingCfg}
                    onClick={() => void handleReloadConfig()}
                    className="em-btn-secondary h-8 min-w-[116px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
                  >
                    <RefreshCw
                      data-loading-spinner={reloadingCfg ? 'true' : undefined}
                      className={`w-3.5 h-3.5 shrink-0 ${reloadingCfg ? 'animate-spin' : ''}`}
                      style={{ color: 'var(--accent)' }}
                    />
                    <span>{reloadingCfg ? '重载中…' : '重载磁盘配置'}</span>
                  </button>
                </div>
              </div>
            </div>
          </CollapsiblePanel>
        </div>
      )}

      {/* SECTION 2: 核心凭证 */}
      {section === 'core' && (
        <div className="space-y-4">
          {privacyMode && (
            <div
              className="rounded-xl px-3.5 py-2.5 text-xs flex flex-wrap items-center justify-between gap-2"
              style={{
                backgroundColor: 'var(--warning-soft)',
                border: '1px solid var(--warning-border)',
                color: 'var(--warning)',
              }}
            >
              <span className="inline-flex items-center gap-2">
                <Shield className="w-4 h-4 shrink-0" />
                <span>敏感信息脱敏模式已开启：凭据、用户 ID、AppID 与路径已打码并暂时锁定编辑。</span>
              </span>
              <button
                type="button"
                onClick={() => setPrivacyMode(false)}
                className="font-semibold underline underline-offset-2 shrink-0"
              >
                关闭脱敏模式
              </button>
            </div>
          )}

          {cfg && (
            <>
              <CollapsiblePanel
                settingId="tg-bot"
                scrollMarginClassName="scroll-mt-28"
                title="Telegram 机器人"
                summary="Bot Token、白名单用户 ID 与热重启控制"
                icon={<Send className="w-4 h-4" />}
                badge={
                  <span
                    className="text-xs font-medium px-2 py-0.5 rounded-full"
                    style={{
                      backgroundColor: tgBadge.bg,
                      color: tgBadge.fg,
                      border: `1px solid ${tgBadge.border}`,
                    }}
                  >
                    {tgBadge.text}
                  </span>
                }
                defaultOpen={true}
              >
                <div className="space-y-4">
                  <div className="flex flex-wrap items-center justify-between gap-2.5">
                    <ThemedCheckbox
                      checked={Boolean(cfg.tg_enabled)}
                      onChange={(next) => updateCfg((p) => ({ ...p, tg_enabled: next }))}
                      label="启用 TG Bot（保存后生效）"
                    />
                  </div>

                  {cfg.tg_status?.last_error && (
                    <div
                      role="alert"
                      className="rounded-lg px-3.5 py-2.5 text-xs leading-relaxed"
                      style={{
                        backgroundColor: 'var(--danger-soft)',
                        border: '1px solid var(--danger-border)',
                        color: 'var(--danger)',
                      }}
                    >
                      最近异常：
                      {getPrivacySafeErrorMessage(
                        cfg.tg_status.last_error,
                        'Telegram 服务运行异常，请检查网络或配置',
                        privacyMode,
                      )}
                    </div>
                  )}

                  <LockedControlGuard
                    locked={!cfg.tg_enabled}
                    reason="Telegram 机器人当前已关闭（纯 Web 模式），Bot Token、白名单用户 ID 与热重启均已锁定。"
                    actionLabel="启用 TG Bot"
                    onAction={() => updateCfg((p) => ({ ...p, tg_enabled: true }))}
                  >
                    <div className="space-y-3.5">
                      <div className="space-y-1.5">
                        <label htmlFor="em-cfg-bot-token" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                          Bot Token（向 Telegram 的 @BotFather 发送 /newbot 获取）
                        </label>
                        <input
                          id="em-cfg-bot-token"
                          type="text"
                          value={privacyMode ? (cfg.bot_token ? '••••••••••••••••••••••••' : '') : (cfg.bot_token || '')}
                          readOnly={privacyMode}
                          onChange={(e) => {
                            if (!privacyMode) updateCfg((p) => ({ ...p, bot_token: e.target.value }))
                          }}
                          placeholder="123456:ABC-DEF..."
                          className="em-input h-9 px-3 text-base sm:text-xs font-mono"
                        />
                      </div>

                      <div className="space-y-1.5">
                        <label className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                          允许使用的 TG 用户 ID（按回车、逗号或粘贴自动拆分，向 @userinfobot 查看数字 ID）
                        </label>
                        <TagChipInput
                          values={allowedUserIds}
                          onChange={(next) => {
                            setAllowedUserIds(next)
                            setDirty(true)
                          }}
                          ariaLabel="允许的 TG 用户 ID"
                          placeholder="输入纯数字 User ID 后回车"
                          validate={(tok) => (/^-?\d+$/.test(tok) ? null : '须为数字 ID')}
                          formatDisplay={(tok) => (privacyMode ? maskUid(tok) : tok)}
                          readOnly={privacyMode}
                        />
                      </div>

                      <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                        <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                          {dirty
                            ? '检测到未保存修改，点击右侧将先保存 config.yaml 再热重启 Bot。'
                            : '修改 Token 或网络波动后可随时热重启 Bot，无需重启整个容器。'}
                        </span>
                        <button
                          type="button"
                          onClick={() => void handleRestartTg()}
                          disabled={restartingTg || savingCfg}
                          className="em-btn-secondary h-8 min-w-[116px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
                        >
                          <RefreshCw
                            data-loading-spinner={restartingTg || savingCfg ? 'true' : undefined}
                            className={`w-3.5 h-3.5 shrink-0 ${restartingTg || savingCfg ? 'animate-spin' : ''}`}
                            style={{ color: 'var(--accent)' }}
                          />
                          <span>
                            {restartingTg
                              ? '热重启中…'
                              : dirty
                              ? '保存并热重启'
                              : '热重启 Bot'}
                          </span>
                        </button>
                      </div>
                    </div>
                  </LockedControlGuard>
                </div>
              </CollapsiblePanel>

              <CollapsiblePanel
                settingId="app-id-115"
                scrollMarginClassName="scroll-mt-28"
                title="115 开放平台与默认路径"
                summary="配置 open.115.com AppID 与默认下载根目录"
                icon={<Key className="w-4 h-4" />}
                defaultOpen={true}
              >
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
                  <div className="space-y-1.5">
                    <label htmlFor="em-cfg-appid" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                      115 开放平台 AppID
                    </label>
                    <input
                      id="em-cfg-appid"
                      type="text"
                      value={privacyMode ? maskUid(cfg.app_id_115) : (cfg.app_id_115 || '')}
                      readOnly={privacyMode}
                      onChange={(e) => {
                        if (!privacyMode) updateCfg((p) => ({ ...p, app_id_115: e.target.value }))
                      }}
                      placeholder="100195123"
                      className="em-input h-9 px-3 text-base sm:text-xs font-mono"
                    />
                    <p className="text-xs leading-relaxed" style={{ color: 'var(--text-muted)' }}>
                      于 open.115.com 创建应用获取，保存后即可在总览页发起 115 扫码授权。
                    </p>
                  </div>
                  <div className="space-y-1.5">
                    <label htmlFor="em-cfg-defpath" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                      默认下载目录
                    </label>
                    <input
                      id="em-cfg-defpath"
                      type="text"
                      value={privacyMode ? maskPath(cfg.default_save_path) : (cfg.default_save_path || '')}
                      readOnly={privacyMode}
                      onChange={(e) => {
                        if (!privacyMode) updateCfg((p) => ({ ...p, default_save_path: e.target.value }))
                      }}
                      placeholder="/影视/电影/外语电影"
                      className="em-input h-9 px-3 text-base sm:text-xs font-mono"
                    />
                    <p className="text-xs leading-relaxed" style={{ color: 'var(--text-muted)' }}>
                      投递下载未显式指定路径时的 115 网盘默认根目录（须以 / 开头）。
                    </p>
                  </div>
                </div>
              </CollapsiblePanel>
            </>
          )}

          {/* 115 Cloud Online Extract Optional Cookie & QR Channel */}
          <CloudExtractCookieCard onConfigUpdated={handleSyncCloudExtractBaseline} />

          {/* MCP Service Integration & Policy Management Panel */}
          <McpSettingsCard
            scrollMarginClassName="scroll-mt-28"
            onMcpUpdated={handleSyncMcpBaseline}
          />

          {cfg && (
            <>
              <CollapsiblePanel
                title="高级 TG 转存参数（可选）"
                summary="大视频转存 Bot 名称、TG API ID 与 TG API Hash"
                icon={<SlidersHorizontal className="w-4 h-4" />}
                defaultOpen={false}
              >
                <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                  <div className="space-y-1.5">
                    <label htmlFor="em-cfg-botname" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                      大视频转存 Bot 名称
                    </label>
                    <input
                      id="em-cfg-botname"
                      type="text"
                      value={privacyMode ? maskAccount(cfg.bot_name) : (cfg.bot_name || '')}
                      readOnly={privacyMode}
                      onChange={(e) => {
                        if (!privacyMode) updateCfg((p) => ({ ...p, bot_name: e.target.value }))
                      }}
                      placeholder="@my_115_bot"
                      className="em-input h-9 px-3 text-base sm:text-xs"
                    />
                  </div>
                  <div className="space-y-1.5">
                    <label htmlFor="em-cfg-apiid" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                      TG API ID
                    </label>
                    <input
                      id="em-cfg-apiid"
                      type="text"
                      value={privacyMode ? maskUid(cfg.tg_api_id) : (cfg.tg_api_id || '')}
                      readOnly={privacyMode}
                      onChange={(e) => {
                        if (!privacyMode) updateCfg((p) => ({ ...p, tg_api_id: e.target.value }))
                      }}
                      className="em-input h-9 px-3 text-base sm:text-xs font-mono"
                    />
                  </div>
                  <div className="space-y-1.5">
                    <label htmlFor="em-cfg-apihash" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                      TG API Hash
                    </label>
                    <input
                      id="em-cfg-apihash"
                      type="text"
                      value={privacyMode ? (cfg.tg_api_hash ? '••••••••••••••••' : '') : (cfg.tg_api_hash || '')}
                      readOnly={privacyMode}
                      onChange={(e) => {
                        if (!privacyMode) updateCfg((p) => ({ ...p, tg_api_hash: e.target.value }))
                      }}
                      className="em-input h-9 px-3 text-base sm:text-xs font-mono"
                    />
                  </div>
                </div>
              </CollapsiblePanel>

              {/* Category Folder Editor (Explicit column headers & >=12px helper text) */}
              <CollapsiblePanel
                settingId="category-folder"
                scrollMarginClassName="scroll-mt-28"
                title="分类下载目录配置"
                summary={`已配置 ${categories.length} 个分类 · 同步用于快捷目录与 Telegram 按钮`}
                icon={<Folder className="w-4 h-4" />}
                defaultOpen={false}
              >
                <div className="space-y-3.5">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                      此处定义的分类与子目录将同步显示在「总览快捷目录」「添加下载单选卡」及 Telegram 机器人按钮中。
                    </p>
                    <button
                      type="button"
                      onClick={addCategory}
                      className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1 shrink-0"
                    >
                      <Plus className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                      新增分类
                    </button>
                  </div>

                  {categories.length === 0 ? (
                    <div className="py-6 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
                      暂无分类目录，点击右上角「新增分类」添加常用影视/剧集/资料路径映射
                    </div>
                  ) : (
                    <div className="space-y-3">
                      {/* Explicit Column Headers */}
                      <div
                        className="hidden sm:grid sm:grid-cols-[1fr_116px_112px] gap-2 px-1 text-xs font-medium"
                        style={{ color: 'var(--text-secondary)' }}
                      >
                        <span>分类显示名（前端与 TG 按钮文案）</span>
                        <span>唯一标识</span>
                        <span className="text-right">操作</span>
                      </div>

                      <div className="divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
                        {categories.map((cat, cIdx) => (
                          <div
                            key={cIdx}
                            className="py-3.5 first:pt-1 last:pb-1 space-y-2.5"
                            style={{ borderColor: 'var(--border-subtle)' }}
                          >
                            <div className="flex flex-wrap sm:grid sm:grid-cols-[1fr_116px_112px] items-center gap-2">
                              <input
                                type="text"
                                aria-label={`分类 ${cIdx + 1} 显示名`}
                                value={privacyMode ? maskAccount(cat.display_name) : (cat.display_name || '')}
                                readOnly={privacyMode}
                                onChange={(e) => {
                                  if (!privacyMode) updateCatField(cIdx, 'display_name', e.target.value)
                                }}
                                placeholder="例如：电影"
                                className="em-input flex-1 min-w-[140px] h-8 px-2.5 text-base sm:text-xs font-medium"
                              />
                              <input
                                type="text"
                                aria-label={`分类 ${cIdx + 1} 标识`}
                                value={privacyMode ? maskAccount(cat.name) : (cat.name || '')}
                                readOnly={privacyMode}
                                onChange={(e) => {
                                  if (!privacyMode) updateCatField(cIdx, 'name', e.target.value)
                                }}
                                placeholder="movies"
                                className="em-input !w-28 sm:!w-full h-8 px-2.5 text-base sm:text-xs font-mono"
                              />
                              <div className="flex items-center justify-end gap-1.5">
                                <button
                                  type="button"
                                  onClick={() => addSubPath(cIdx)}
                                  className="em-btn-secondary h-8 px-2.5 rounded-lg text-xs whitespace-nowrap"
                                >
                                  + 子目录
                                </button>
                                <button
                                  type="button"
                                  onClick={() => removeCategory(cIdx)}
                                  className="em-btn-danger h-8 w-8 rounded-lg inline-flex items-center justify-center shrink-0"
                                  title="删除分类"
                                  aria-label="删除分类"
                                >
                                  <Trash2 className="w-3.5 h-3.5" />
                                </button>
                              </div>
                            </div>

                            {(cat.path_map || []).length > 0 && (
                              <div className="space-y-2 pl-4">
                                <div
                                  className="hidden sm:grid sm:grid-cols-[144px_1fr_32px] gap-2 text-xs"
                                  style={{ color: 'var(--text-muted)' }}
                                >
                                  <span>子目录名称</span>
                                  <span>115 网盘绝对路径</span>
                                  <span />
                                </div>
                                {(cat.path_map || []).map((pm, pIdx) => (
                                  <div key={pIdx} className="flex sm:grid sm:grid-cols-[144px_1fr_32px] items-center gap-2">
                                    <input
                                      type="text"
                                      aria-label={`子目录 ${pIdx + 1} 名称`}
                                      value={privacyMode ? maskAccount(pm.name) : (pm.name || '')}
                                      readOnly={privacyMode}
                                      onChange={(e) => {
                                        if (!privacyMode) updateSubPath(cIdx, pIdx, 'name', e.target.value)
                                      }}
                                      placeholder="外语电影"
                                      className="em-input !w-28 sm:!w-full h-8 px-2.5 text-base sm:text-xs"
                                    />
                                    <input
                                      type="text"
                                      aria-label={`子目录 ${pIdx + 1} 115 路径`}
                                      value={privacyMode ? maskPath(pm.path) : (pm.path || '')}
                                      readOnly={privacyMode}
                                      onChange={(e) => {
                                        if (!privacyMode) updateSubPath(cIdx, pIdx, 'path', e.target.value)
                                      }}
                                      placeholder="/影视/电影/外语电影"
                                      className="em-input flex-1 h-8 px-2.5 text-base sm:text-xs font-mono"
                                    />
                                    <button
                                      type="button"
                                      onClick={() => removeSubPath(cIdx, pIdx)}
                                      className="em-btn-ghost h-8 w-8 rounded-lg inline-flex items-center justify-center shrink-0"
                                      title="删除子目录"
                                      aria-label="删除子目录"
                                    >
                                      <Trash2 className="w-3.5 h-3.5" />
                                    </button>
                                  </div>
                                ))}
                              </div>
                            )}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              </CollapsiblePanel>
            </>
          )}
        </div>
      )}

      {/* SECTION 3: 媒体与清理 */}
      {section === 'media' && cfg && (
        <div className="space-y-4">
          {privacyMode && (
            <div
              className="rounded-xl px-3.5 py-2.5 text-xs flex flex-wrap items-center justify-between gap-2"
              style={{
                backgroundColor: 'var(--warning-soft)',
                border: '1px solid var(--warning-border)',
                color: 'var(--warning)',
              }}
            >
              <span className="inline-flex items-center gap-2">
                <Shield className="w-4 h-4 shrink-0" />
                <span>敏感信息脱敏模式已开启：路径、服务器地址与密钥已打码并暂时锁定编辑。</span>
              </span>
              <button
                type="button"
                onClick={() => setPrivacyMode(false)}
                className="font-semibold underline underline-offset-2 shrink-0"
              >
                关闭脱敏模式
              </button>
            </div>
          )}

          <CollapsiblePanel
            settingId="clean-policy"
            scrollMarginClassName="scroll-mt-28"
            title="垃圾文件清理与日志级别"
            summary={`清理：${cfg.clean_policy?.switch === 'off' ? '已关闭' : `开启（< ${cfg.clean_policy?.less_than || '400M'}）`} · 日志级别：${cfg.log_level || 'info'}`}
            icon={<Trash2 className="w-4 h-4" />}
            defaultOpen={true}
          >
            <div className="space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="space-y-0.5">
                  <div className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>
                    自动清理垃圾小文件
                  </div>
                  <div className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                    离线下载完成后自动清理广告图片、推广视频样本与小于设定阈值的杂项小文件
                  </div>
                </div>
                <SegmentedControl<'on' | 'off'>
                  ariaLabel="自动清理垃圾文件开关"
                  size="sm"
                  value={cfg.clean_policy?.switch === 'off' ? 'off' : 'on'}
                  onChange={(val) =>
                    updateCfg((p) => ({ ...p, clean_policy: { ...(p.clean_policy || {}), switch: val } }))
                  }
                  options={[
                    { value: 'on', label: '开启' },
                    { value: 'off', label: '关闭' },
                  ]}
                />
              </div>

              <div
                data-setting-id="clean-less-than"
                className="scroll-mt-28 pt-3.5"
                style={{ borderTop: '1px solid var(--border-subtle)' }}
              >
                <LockedControlGuard
                  locked={cfg.clean_policy?.switch === 'off'}
                  reason="垃圾小文件自动清理已关闭，以下体积阈值与快捷预设暂不生效；切回「开启」后可修改。"
                  actionLabel="开启自动清理"
                  onAction={() =>
                    updateCfg((p) => ({ ...p, clean_policy: { ...(p.clean_policy || {}), switch: 'on' } }))
                  }
                >
                  <div className="space-y-2.5">
                    <label htmlFor="em-cfg-clean-threshold" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                      小于此体积自动删除（clean_policy.less_than）
                    </label>
                    <div className="flex flex-wrap items-center gap-2">
                      <input
                        id="em-cfg-clean-threshold"
                        type="text"
                        value={cfg.clean_policy?.less_than || '400M'}
                        onChange={(e) =>
                          updateCfg((p) => ({
                            ...p,
                            clean_policy: { ...(p.clean_policy || {}), less_than: e.target.value },
                          }))
                        }
                        placeholder="400M"
                        className="em-input !w-36 h-9 px-3 text-base sm:text-xs font-mono"
                      />
                      <div className="flex flex-wrap items-center gap-1.5">
                        {CLEAN_PRESETS.map((preset) => {
                          const active = (cfg.clean_policy?.less_than || '').toUpperCase() === preset
                          return (
                            <button
                              key={preset}
                              type="button"
                              onClick={() =>
                                updateCfg((p) => ({
                                  ...p,
                                  clean_policy: { ...(p.clean_policy || {}), less_than: preset },
                                }))
                              }
                              className="h-8 px-2.5 rounded-lg text-xs font-mono transition-[background-color,border-color,transform] active:scale-[0.97]"
                              style={{
                                backgroundColor: active ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                                color: active ? 'var(--accent-ink)' : 'var(--text-secondary)',
                                border: `1px solid ${active ? 'var(--accent)' : 'var(--border-control)'}`,
                              }}
                            >
                              {preset}
                            </button>
                          )
                        })}
                      </div>
                    </div>
                    <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                      支持 <code className="font-mono">K / M / G</code> 单位（如 <code className="font-mono">100M</code>、<code className="font-mono">400M</code>）。若常下载单集较小的动漫、短片或外挂字幕包，建议将阈值调低至 50M–100M，避免误删正片或字幕文件。
                    </p>
                  </div>
                </LockedControlGuard>
              </div>

              <div
                className="pt-3.5 flex flex-wrap items-center justify-between gap-3"
                style={{ borderTop: '1px solid var(--border-subtle)' }}
              >
                <div>
                  <div className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>
                    运行日志输出级别
                  </div>
                  <div className="text-xs mt-0.5" style={{ color: 'var(--text-secondary)' }}>
                    日常推荐 info；排查接口异常时可临时切换为 debug
                  </div>
                </div>
                <SegmentedControl<'debug' | 'info' | 'warning' | 'error'>
                  ariaLabel="日志输出级别"
                  size="sm"
                  value={(['debug', 'info', 'warning', 'error'].includes(cfg.log_level || '')
                    ? cfg.log_level
                    : 'info') as 'debug' | 'info' | 'warning' | 'error'}
                  onChange={(val) => updateCfg((p) => ({ ...p, log_level: val }))}
                  options={[
                    { value: 'debug', label: 'debug' },
                    { value: 'info', label: 'info' },
                    { value: 'warning', label: 'warn' },
                    { value: 'error', label: 'error' },
                  ]}
                />
              </div>
            </div>
          </CollapsiblePanel>

          <CollapsiblePanel
            settingId="debounce-params"
            scrollMarginClassName="scroll-mt-28"
            title="消息合并与交互防抖参数"
            summary={`合并间隔 ${cfg.msgs_merge_interval ?? 3000}ms · 面板防抖 ${cfg.panel_refresh_debounce_sec ?? 3}s · 自动确认 ${cfg.file_confirm_auto_timeout_sec ?? 30}s`}
            icon={<SlidersHorizontal className="w-4 h-4" />}
            defaultOpen={false}
          >
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
              <div className="space-y-1.5">
                <label htmlFor="em-cfg-merge-ms" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                  消息合并间隔（毫秒）
                </label>
                <input
                  id="em-cfg-merge-ms"
                  type="number"
                  min={0}
                  value={cfg.msgs_merge_interval ?? 3000}
                  onChange={(e) => updateCfg((p) => ({ ...p, msgs_merge_interval: Number(e.target.value) }))}
                  className="em-input h-9 px-3 text-base sm:text-xs font-mono tabular-nums"
                />
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  连续转发多条磁力给 TG Bot 时的合并等待窗口，推荐 2000–5000ms。
                </p>
              </div>
              <div className="space-y-1.5">
                <label htmlFor="em-cfg-debounce-sec" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                  TG 面板防抖间隔（秒）
                </label>
                <input
                  id="em-cfg-debounce-sec"
                  type="number"
                  min={0}
                  step="0.5"
                  value={cfg.panel_refresh_debounce_sec ?? 3}
                  onChange={(e) => updateCfg((p) => ({ ...p, panel_refresh_debounce_sec: Number(e.target.value) }))}
                  className="em-input h-9 px-3 text-base sm:text-xs font-mono tabular-nums"
                />
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  限制 TG 进度消息编辑刷新频率，防止高频编辑触发 Telegram 限流，推荐 3 秒。
                </p>
              </div>
              <div className="space-y-1.5">
                <label htmlFor="em-cfg-confirm-sec" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                  文件确认超时（秒，0 禁用）
                </label>
                <input
                  id="em-cfg-confirm-sec"
                  type="number"
                  min={0}
                  value={cfg.file_confirm_auto_timeout_sec ?? 30}
                  onChange={(e) => updateCfg((p) => ({ ...p, file_confirm_auto_timeout_sec: Number(e.target.value) }))}
                  className="em-input h-9 px-3 text-base sm:text-xs font-mono tabular-nums"
                />
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  TG 发送链接文件后超时未点确认时自动按默认目录投递；填 0 表示始终手动确认。
                </p>
              </div>
            </div>
          </CollapsiblePanel>

          {/* STRM Softlink Section (Genuinely Locked when create_strm is OFF) */}
          <CollapsiblePanel
            settingId="strm-emby"
            scrollMarginClassName="scroll-mt-28"
            title="STRM 软链生成"
            summary={`状态：${cfg.create_strm ? '已开启' : '未开启'} · 配合 CloudDrive2 挂载输出 .strm 媒体索引`}
            icon={<SlidersHorizontal className="w-4 h-4" />}
            defaultOpen={false}
          >
            <div className="space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-2.5">
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  配合 CloudDrive2 等网盘挂载工具，在离线下载完成后自动于本地输出 .strm 媒体索引文件。
                </p>
                <ThemedCheckbox
                  checked={Boolean(cfg.create_strm)}
                  onChange={(next) => updateCfg((p) => ({ ...p, create_strm: next }))}
                  label="下载完成后生成 .strm"
                />
              </div>

              <LockedControlGuard
                locked={!cfg.create_strm}
                reason="未开启生成 .strm 软链，CD2 挂载根目录与 STRM 输出目录暂不生效；勾选上方开关后可配置。"
                actionLabel="开启 .strm 生成"
                onAction={() => updateCfg((p) => ({ ...p, create_strm: true }))}
              >
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
                  <div className="space-y-1.5">
                    <label htmlFor="em-cfg-mount-root" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                      CD2 挂载根目录 (mount_root)
                    </label>
                    <input
                      id="em-cfg-mount-root"
                      type="text"
                      value={privacyMode ? maskPath(cfg.mount_root) : (cfg.mount_root || '')}
                      readOnly={privacyMode}
                      onChange={(e) => {
                        if (!privacyMode) updateCfg((p) => ({ ...p, mount_root: e.target.value }))
                      }}
                      placeholder="/mnt/cd2/115"
                      className="em-input h-9 px-3 text-base sm:text-xs font-mono"
                    />
                  </div>
                  <div className="space-y-1.5">
                    <label htmlFor="em-cfg-strm-root" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                      STRM 输出根目录 (strm_root)
                    </label>
                    <input
                      id="em-cfg-strm-root"
                      type="text"
                      value={privacyMode ? maskPath(cfg.strm_root) : (cfg.strm_root || '')}
                      readOnly={privacyMode}
                      onChange={(e) => {
                        if (!privacyMode) updateCfg((p) => ({ ...p, strm_root: e.target.value }))
                      }}
                      placeholder="/media/strm"
                      className="em-input h-9 px-3 text-base sm:text-xs font-mono"
                    />
                  </div>
                </div>
              </LockedControlGuard>
            </div>
          </CollapsiblePanel>

          {/* Independent Emby Refresh Notification Section (Decoupled from create_strm) */}
          <CollapsiblePanel
            settingId="emby-notify"
            scrollMarginClassName="scroll-mt-28"
            title="Emby 媒体库刷新通知"
            summary={cfg.emby_server ? '已配置 Emby 局部扫库推送（独立于 STRM）' : '未配置 · 独立于 STRM 开关，填写地址与 API Key 即可生效'}
            icon={<Tv className="w-4 h-4" />}
            defaultOpen={false}
          >
            <div className="space-y-3.5">
              <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                独立于 STRM 开关：只要填写下方服务器地址与 API Key，离线任务入库后即自动通知 Emby 扫描新媒体（留空则不推送）。
              </p>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
                <div className="space-y-1.5">
                  <label htmlFor="em-cfg-emby-server" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                    Emby 服务器地址
                  </label>
                  <input
                    id="em-cfg-emby-server"
                    type="text"
                    value={privacyMode ? maskPath(cfg.emby_server) : (cfg.emby_server || '')}
                    readOnly={privacyMode}
                    onChange={(e) => {
                      if (!privacyMode) updateCfg((p) => ({ ...p, emby_server: e.target.value }))
                    }}
                    placeholder="http://emby:8096"
                    className="em-input h-9 px-3 text-base sm:text-xs font-mono"
                  />
                </div>
                <div className="space-y-1.5">
                  <label htmlFor="em-cfg-emby-key" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                    Emby API Key
                  </label>
                  <input
                    id="em-cfg-emby-key"
                    type="text"
                    value={privacyMode ? (cfg.emby_api_key ? '••••••••••••••••' : '') : (cfg.emby_api_key || '')}
                    readOnly={privacyMode}
                    onChange={(e) => {
                      if (!privacyMode) updateCfg((p) => ({ ...p, emby_api_key: e.target.value }))
                    }}
                    placeholder="在 Emby 后台 API 密钥中生成"
                    className="em-input h-9 px-3 text-base sm:text-xs font-mono"
                  />
                </div>
              </div>
            </div>
          </CollapsiblePanel>
        </div>
      )}

      {/* SECTION 4: 配置与实时日志 */}
      {section === 'backup' && (
        <div className="space-y-4">
          {!settings && !cfg && loadError && (
            <div
              role="alert"
              className="rounded-xl px-4 py-3 flex flex-wrap items-center justify-between gap-2 text-xs"
              style={{
                backgroundColor: 'var(--danger-soft)',
                border: '1px solid var(--danger-border)',
                color: 'var(--danger)',
              }}
            >
              <span>
                配置元信息读取失败：
                {getPrivacySafeErrorMessage(loadError, '读取系统配置失败，请重试', privacyMode)}
                （实时日志终端仍可独立连接）
              </span>
              <button
                type="button"
                onClick={() => void loadAll(false)}
                className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 shrink-0"
              >
                <RefreshCw className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                立即重试
              </button>
            </div>
          )}
          <CollapsiblePanel
            settingId="config-backup"
            scrollMarginClassName="scroll-mt-28"
            title="config.yaml 备份导出与导入迁移"
            summary="导出完整配置凭据与 Schema 版本，或导入备份文件热生效"
            icon={<HardDrive className="w-4 h-4" />}
            badge={
              <span
                className="text-xs font-mono px-2 py-0.5 rounded"
                style={{
                  backgroundColor: 'var(--accent-soft)',
                  color: 'var(--accent-ink)',
                  border: '1px solid var(--accent-border)',
                }}
              >
                config v{cfg?.config_version ?? 2} · db v{cfg?.db_schema_version ?? 2}
              </span>
            }
            defaultOpen={true}
          >
            <div className="space-y-3">
              <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                所有持久配置存于 <code style={{ color: 'var(--text-primary)' }}>{privacyMode ? maskPath(cfg?.data_dir || 'config/') : (cfg?.data_dir || 'config/')}</code>，运行日志位于{' '}
                <code style={{ color: 'var(--text-primary)' }}>{privacyMode ? maskPath(cfg?.log_file || 'tmp/115bot.log') : (cfg?.log_file || 'tmp/115bot.log')}</code>。
                导出文件含完整凭据与 Schema 版本号，适合跨版本备份与换机迁移。
              </p>
              <div className="flex flex-wrap items-center gap-2 pt-1">
                {privacyMode ? (
                  <button
                    type="button"
                    onClick={() => setPrivacyMode(false)}
                    className="em-btn-secondary h-8 px-3.5 rounded-lg text-xs inline-flex items-center gap-1.5"
                  >
                    <Lock className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--warning)' }} />
                    <span>隐私模式已锁定导出（点击关闭脱敏）</span>
                  </button>
                ) : (
                  <a
                    href="/api/v1/config/export"
                    className="em-btn-primary h-8 px-3.5 rounded-lg text-xs inline-flex items-center gap-1.5"
                  >
                    <Download className="w-3.5 h-3.5" />
                    导出 config.yaml
                  </a>
                )}
                <input
                  ref={importInputRef}
                  type="file"
                  accept=".yaml,.yml"
                  className="hidden"
                  onChange={(e) => {
                    const f = e.target.files?.[0]
                    if (f) setPendingImportFile(f)
                    e.target.value = ''
                  }}
                />
                <button
                  type="button"
                  disabled={importing}
                  onClick={() => importInputRef.current?.click()}
                  className="em-btn-secondary h-8 px-3.5 rounded-lg text-xs inline-flex items-center gap-1.5 disabled:opacity-55"
                >
                  {importing ? (
                    <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                  ) : (
                    <Upload className="w-3.5 h-3.5 shrink-0" />
                  )}
                  <span>{importing ? '导入中…' : '导入 config.yaml 并热生效'}</span>
                </button>
              </div>
            </div>
          </CollapsiblePanel>

          <CollapsiblePanel
            settingId="api-key"
            scrollMarginClassName="scroll-mt-28"
            title="REST API 密钥"
            summary="用于外部脚本与自动化工具调用 POST /api/v1/downloads/submit 等接口"
            icon={<Key className="w-4 h-4" />}
            headerRight={
              docsEnabled ? (
                <a
                  href="/docs"
                  target="_blank"
                  rel="noreferrer"
                  className="text-xs font-medium inline-flex items-center gap-1 hover:underline"
                  style={{ color: 'var(--accent-ink)' }}
                >
                  Swagger /docs
                  <ExternalLink className="w-3.5 h-3.5" />
                </a>
              ) : undefined
            }
            defaultOpen={false}
          >
            <div className="space-y-3">
              {privacyMode && (
                <div
                  className="rounded-lg px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-xs"
                  style={{
                    backgroundColor: 'var(--warning-soft)',
                    border: '1px solid var(--warning-border)',
                    color: 'var(--warning)',
                  }}
                >
                  <span className="inline-flex items-center gap-1.5">
                    <Lock className="w-3.5 h-3.5 shrink-0" />
                    <span>隐私脱敏模式已开启：API Key 已强制掩码并锁定明文查看与复制。</span>
                  </span>
                  <button
                    type="button"
                    onClick={() => setPrivacyMode(false)}
                    className="font-semibold underline underline-offset-2 shrink-0"
                  >
                    关闭隐私模式
                  </button>
                </div>
              )}

              <div className="flex flex-wrap items-center gap-2">
                <div
                  className="flex-1 min-w-[200px] h-9 px-3 rounded-lg font-mono text-xs flex items-center truncate"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    border: '1px solid var(--border-control)',
                    color: 'var(--text-primary)',
                  }}
                >
                  {!privacyMode && showKey ? settings?.api_key : '••••••••••••••••••••••••••••••••'}
                </div>
                <button
                  type="button"
                  disabled={privacyMode}
                  onClick={() => setShowKey((v) => !v)}
                  className="em-btn-secondary h-9 w-9 rounded-lg inline-flex items-center justify-center disabled:opacity-45"
                  title={privacyMode ? '隐私模式已锁定查看' : showKey ? '隐藏密钥' : '显示密钥'}
                  aria-label={privacyMode ? '隐私模式下禁止查看 API 密钥' : showKey ? '隐藏 API 密钥' : '显示 API 密钥'}
                >
                  {!privacyMode && showKey ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
                </button>
                <button
                  type="button"
                  disabled={privacyMode || !settings?.api_key}
                  onClick={() => void copyApiKey()}
                  className="em-btn-secondary h-9 min-w-[88px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                >
                  {copiedApiKey ? (
                    <>
                      <Check className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--success)' }} />
                      <span>已复制</span>
                    </>
                  ) : (
                    <>
                      <Copy className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                      <span>复制</span>
                    </>
                  )}
                </button>
                <button
                  type="button"
                  onClick={() => setConfirmRotateKey(true)}
                  className="em-btn-danger h-9 px-3 rounded-lg text-xs"
                >
                  重新生成
                </button>
              </div>
            </div>
          </CollapsiblePanel>

          <CollapsiblePanel
            title="REST API 调用示例（curl）"
            summary="查看 POST /api/v1/downloads/submit 外部脚本调用模板"
            icon={<Code2 className="w-4 h-4" />}
            defaultOpen={false}
          >
            <pre
              className="text-xs font-mono rounded-lg p-3.5 overflow-x-auto leading-relaxed"
              style={{
                backgroundColor: '#0D1512',
                color: '#ECFDF5',
                border: '1px solid rgba(209, 250, 229, 0.14)',
              }}
            >
{`curl -X POST "${privacyMode ? maskPath(origin) : origin}/api/v1/downloads/submit" \\
  -H "X-API-Key: ${!privacyMode && showKey ? settings?.api_key || 'demo_token_placeholder' : '<YOUR_API_KEY>'}" \\
  -H "Content-Type: application/json" \\
  -d '{"links":["magnet:?xt=urn:btih:..."],"notify_tg":true}'`}
            </pre>
          </CollapsiblePanel>

          <CollapsiblePanel
            settingId="change-password"
            scrollMarginClassName="scroll-mt-28"
            title="修改 Web 登录账号与密码"
            summary="保存后立即加密写入 config.yaml，下次登录生效"
            icon={<Shield className="w-4 h-4" />}
            defaultOpen={false}
          >
            <form onSubmit={handleChangePwd} className="space-y-3.5">
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                <div className="space-y-1.5">
                  <label htmlFor="em-pwd-username" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                    管理员用户名
                  </label>
                  <input
                    id="em-pwd-username"
                    type="text"
                    autoComplete="username"
                    value={privacyMode ? maskAccount(newUser) : newUser}
                    readOnly={privacyMode}
                    onChange={(e) => {
                      if (!privacyMode) {
                        setNewUser(e.target.value)
                        if (pwdError) setPwdError(null)
                      }
                    }}
                    placeholder="admin"
                    className="em-input h-9 px-3 text-base sm:text-xs"
                  />
                </div>
                <div className="space-y-1.5">
                  <label htmlFor="em-pwd-current" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                    当前登录密码
                  </label>
                  <input
                    id="em-pwd-current"
                    type="password"
                    autoComplete="current-password"
                    value={curPwd}
                    onChange={(e) => {
                      setCurPwd(e.target.value)
                      if (pwdError) setPwdError(null)
                    }}
                    placeholder="输入当前密码"
                    className="em-input h-9 px-3 text-base sm:text-xs"
                  />
                </div>
                <div className="space-y-1.5">
                  <label htmlFor="em-pwd-next" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                    新密码（至少 6 位）
                  </label>
                  <input
                    id="em-pwd-next"
                    type="password"
                    autoComplete="new-password"
                    value={newPwd}
                    onChange={(e) => {
                      setNewPwd(e.target.value)
                      if (pwdError) setPwdError(null)
                    }}
                    placeholder="至少 6 位新密码"
                    className="em-input h-9 px-3 text-base sm:text-xs"
                  />
                </div>
              </div>
              {pwdError && (
                <div
                  role="alert"
                  className="rounded-lg px-3 py-2 text-xs font-medium"
                  style={{
                    backgroundColor: 'var(--danger-soft)',
                    border: '1px solid var(--danger-border)',
                    color: 'var(--danger)',
                  }}
                >
                  {getPrivacySafeErrorMessage(pwdError, '修改密码失败，请检查当前密码是否正确', privacyMode)}
                </div>
              )}
              <button
                type="submit"
                disabled={changingPwd || privacyMode}
                className="em-btn-secondary h-9 min-w-[116px] px-4 rounded-lg text-xs font-semibold inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
              >
                {changingPwd && (
                  <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                )}
                <span>{changingPwd ? '更新中…' : '更新登录凭据'}</span>
              </button>
            </form>
          </CollapsiblePanel>

          {/* Live Colorized Monospace SSE Log Terminal (Connected only on backup section) */}
          <CollapsiblePanel
            settingId="live-logs"
            scrollMarginClassName="scroll-mt-28"
            title="实时运行日志终端（tmp/115bot.log）"
            summary={`SSE 实时日志流 · 当前已缓冲 ${logLines.length} 条`}
            icon={<Terminal className="w-4 h-4" />}
            badge={
              logSseStatus === 'connected' ? (
                <span
                  className="inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full"
                  style={{
                    backgroundColor: 'var(--success-soft)',
                    color: 'var(--success)',
                    border: '1px solid var(--success-border)',
                  }}
                >
                  <Radio className="w-3 h-3" />
                  已连接
                </span>
              ) : logSseStatus === 'disconnected' ? (
                <span
                  className="inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full"
                  style={{
                    backgroundColor: 'var(--danger-soft)',
                    color: 'var(--danger)',
                    border: '1px solid var(--danger-border)',
                  }}
                >
                  <WifiOff className="w-3 h-3" />
                  已断开
                </span>
              ) : (
                <span
                  className="inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full"
                  style={{
                    backgroundColor: 'var(--info-soft)',
                    color: 'var(--info)',
                    border: '1px solid var(--info-border)',
                  }}
                >
                  <Loader2 data-loading-spinner="true" className="w-3 h-3 animate-spin" />
                  连接中…
                </span>
              )
            }
            defaultOpen={false}
          >
            <div
              className="rounded-xl p-4 space-y-3"
              style={{
                backgroundColor: '#0B1310',
                border: '1px solid rgba(209, 250, 229, 0.18)',
              }}
            >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-xs font-semibold flex flex-wrap items-center gap-2" style={{ color: '#ECFDF5' }}>
                <Terminal className="w-4 h-4 shrink-0" style={{ color: '#34D399' }} />
                <span>实时运行日志终端（tmp/115bot.log）</span>
                {logSseStatus === 'connected' ? (
                  <span
                    className="inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full"
                    style={{
                      backgroundColor: 'rgba(16, 185, 129, 0.18)',
                      color: '#34D399',
                      border: '1px solid rgba(52, 211, 153, 0.36)',
                    }}
                  >
                    <Radio className="w-3 h-3" />
                    已连接
                  </span>
                ) : logSseStatus === 'disconnected' ? (
                  <span
                    className="inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full"
                    style={{
                      backgroundColor: 'rgba(244, 63, 94, 0.22)',
                      color: '#FB7185',
                      border: '1px solid rgba(251, 113, 133, 0.4)',
                    }}
                  >
                    <WifiOff className="w-3 h-3" />
                    已断开
                  </span>
                ) : (
                  <span
                    className="inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full"
                    style={{
                      backgroundColor: 'rgba(56, 189, 248, 0.18)',
                      color: '#38BDF8',
                      border: '1px solid rgba(56, 189, 248, 0.36)',
                    }}
                  >
                    <Loader2 data-loading-spinner="true" className="w-3 h-3 animate-spin" />
                    连接中…
                  </span>
                )}
                {privacyMode && (
                  <span
                    className="text-xs font-medium px-2 py-0.5 rounded-full"
                    style={{
                      backgroundColor: 'rgba(245, 158, 11, 0.18)',
                      color: '#FBBF24',
                      border: '1px solid rgba(251, 191, 36, 0.35)',
                    }}
                  >
                    隐私脱敏隐藏中
                  </span>
                )}
              </div>

              <div className="flex flex-wrap items-center gap-2.5">
                <button
                  type="button"
                  onClick={handleReconnectLogs}
                  className="px-2.5 py-1 rounded-lg text-xs inline-flex items-center gap-1 transition-transform active:scale-[0.97]"
                  style={{
                    backgroundColor: '#14231D',
                    color: '#ECFDF5',
                    border: '1px solid rgba(209, 250, 229, 0.22)',
                  }}
                >
                  <RefreshCw className="w-3 h-3" style={{ color: '#34D399' }} />
                  重新连接
                </button>
                <div className="inline-flex items-center" style={{ color: '#D1FAE5' }}>
                  <ThemedCheckbox
                    checked={autoScroll}
                    onChange={setAutoScroll}
                    label={<span style={{ color: '#D1E5DB' }}>自动滚底</span>}
                  />
                </div>
                {privacyMode ? (
                  <button
                    type="button"
                    onClick={() => setPrivacyMode(false)}
                    className="px-2.5 py-1 rounded-lg text-xs inline-flex items-center gap-1 transition-transform active:scale-[0.97]"
                    style={{
                      backgroundColor: '#1F2A24',
                      color: '#FBBF24',
                      border: '1px solid rgba(251, 191, 36, 0.35)',
                    }}
                  >
                    <Lock className="w-3 h-3" />
                    关闭脱敏以下载
                  </button>
                ) : (
                  <a
                    href="/api/v1/logs/download"
                    className="px-2.5 py-1 rounded-lg text-xs inline-flex items-center gap-1"
                    style={{
                      backgroundColor: '#14231D',
                      color: '#ECFDF5',
                      border: '1px solid rgba(209, 250, 229, 0.22)',
                    }}
                  >
                    <Download className="w-3 h-3" />
                    下载日志
                  </a>
                )}
              </div>
            </div>

            {/* Live Log Terminal Filter & Stream Control Toolbar */}
            <div
              className="pt-2.5 flex flex-wrap items-center justify-between gap-2"
              style={{ borderTop: '1px solid rgba(209, 250, 229, 0.12)' }}
            >
              {/* Log Level Filter Pills (>=12px, tabular-nums live counts) */}
              <div
                role="radiogroup"
                aria-label="按日志级别筛选"
                className="em-coarse-touch inline-flex flex-wrap items-center gap-1 p-0.5 rounded-lg"
                style={{
                  backgroundColor: '#070D0B',
                  border: '1px solid rgba(209, 250, 229, 0.16)',
                }}
              >
                {LOG_LEVEL_OPTIONS.map((opt, idx) => {
                  const active = logLevel === opt.value
                  const count = logLevelCounts[opt.value]
                  const activeColors =
                    opt.value === 'ERROR'
                      ? {
                          bg: 'rgba(244, 63, 94, 0.24)',
                          fg: '#FDA4AF',
                          border: 'rgba(251, 113, 133, 0.55)',
                          badgeBg: 'rgba(244, 63, 94, 0.28)',
                        }
                      : opt.value === 'WARN'
                      ? {
                          bg: 'rgba(245, 158, 11, 0.22)',
                          fg: '#FCD34D',
                          border: 'rgba(251, 191, 36, 0.55)',
                          badgeBg: 'rgba(245, 158, 11, 0.26)',
                        }
                      : opt.value === 'INFO'
                      ? {
                          bg: 'rgba(16, 185, 129, 0.22)',
                          fg: '#6EE7B7',
                          border: 'rgba(52, 211, 153, 0.55)',
                          badgeBg: 'rgba(16, 185, 129, 0.26)',
                        }
                      : {
                          bg: '#17372D',
                          fg: '#ECFDF5',
                          border: 'rgba(52, 211, 153, 0.55)',
                          badgeBg: 'rgba(52, 211, 153, 0.22)',
                        }

                  return (
                    <button
                      key={opt.value}
                      ref={(el) => {
                        logLevelBtnRefs.current[idx] = el
                      }}
                      type="button"
                      role="radio"
                      aria-checked={active}
                      tabIndex={active ? 0 : -1}
                      onKeyDown={(e) => handleLogLevelKeyDown(e, idx)}
                      onClick={() => setLogLevel(opt.value)}
                      className="h-7 px-2.5 rounded-md text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-[background-color,color,border-color,transform] duration-150 active:scale-[0.97]"
                      style={{
                        backgroundColor: active ? activeColors.bg : 'transparent',
                        color: active ? activeColors.fg : '#C6DDD2',
                        border: `1px solid ${active ? activeColors.border : 'transparent'}`,
                      }}
                    >
                      <span>{opt.label}</span>
                      <span
                        className="px-1.5 rounded-full text-xs font-mono tabular-nums"
                        style={{
                          backgroundColor: active ? activeColors.badgeBg : 'rgba(209, 250, 229, 0.08)',
                          color: active ? activeColors.fg : '#A9C2B6',
                        }}
                      >
                        {count}
                      </span>
                    </button>
                  )
                })}
              </div>

              {/* Debounced Keyword Filter + Pause/Resume + Clear View */}
              <div className="flex flex-wrap items-center gap-2 flex-1 sm:flex-none justify-end">
                <div className="relative flex-1 min-w-[168px] sm:flex-none sm:w-52">
                  <Search
                    className="w-3.5 h-3.5 absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none"
                    style={{ color: '#8FA99D' }}
                  />
                  <input
                    type="text"
                    aria-label="按关键词过滤实时日志"
                    value={logQueryInput}
                    onChange={(e) => setLogQueryInput(e.target.value)}
                    placeholder={privacyMode ? '过滤脱敏后日志关键词…' : '关键词过滤日志…'}
                    className="w-full h-8 pl-8 pr-7 rounded-lg text-base sm:text-xs placeholder:text-[#98B0A4] outline-none focus-visible:ring-2 focus-visible:ring-[#10B981]"
                    style={{
                      backgroundColor: '#070D0B',
                      color: '#ECFDF5',
                      border: '1px solid rgba(209, 250, 229, 0.24)',
                    }}
                  />
                  {logQueryInput && (
                    <button
                      type="button"
                      onClick={() => {
                        setLogQueryInput('')
                        setDebouncedLogQuery('')
                      }}
                      aria-label="清空日志关键词"
                      className="absolute right-1 top-1/2 -translate-y-1/2 w-6 h-6 rounded inline-flex items-center justify-center cursor-pointer transition-colors hover:bg-white/10"
                      style={{ color: '#C6DDD2' }}
                    >
                      <X className="w-3.5 h-3.5" />
                    </button>
                  )}
                </div>

                <button
                  type="button"
                  aria-pressed={logPaused}
                  onClick={handleToggleLogPause}
                  className="h-8 px-2.5 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-[background-color,border-color,color,transform] duration-150 active:scale-[0.97]"
                  style={
                    logPaused
                      ? {
                          backgroundColor: 'rgba(245, 158, 11, 0.22)',
                          color: '#FCD34D',
                          border: '1px solid rgba(251, 191, 36, 0.52)',
                        }
                      : {
                          backgroundColor: '#14231D',
                          color: '#ECFDF5',
                          border: '1px solid rgba(209, 250, 229, 0.24)',
                        }
                  }
                >
                  {logPaused ? (
                    <>
                      <Play className="w-3.5 h-3.5 shrink-0" />
                      <span>恢复滚动</span>
                    </>
                  ) : (
                    <>
                      <Pause className="w-3.5 h-3.5 shrink-0" style={{ color: '#34D399' }} />
                      <span>暂停显示</span>
                    </>
                  )}
                </button>

                <button
                  type="button"
                  disabled={logLines.length === 0 && pausedNewCount === 0}
                  onClick={handleClearLogView}
                  title="仅清空当前日志视图数组，不删除服务端日志文件"
                  className="h-8 px-2.5 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-[background-color,border-color,transform] duration-150 active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed"
                  style={{
                    backgroundColor: '#14231D',
                    color: '#D1E5DB',
                    border: '1px solid rgba(209, 250, 229, 0.24)',
                  }}
                >
                  <Eraser className="w-3.5 h-3.5 shrink-0" />
                  <span>清空视图</span>
                </button>
              </div>
            </div>

            {/* Paused SSE Buffer Notice & Active Filter Match Summary */}
            {(logPaused || logLevel !== 'ALL' || Boolean(debouncedLogQuery)) && (
              <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                {logPaused ? (
                  <div
                    role="status"
                    className="inline-flex items-center gap-2 px-2.5 py-1 rounded-lg font-medium tabular-nums"
                    style={{
                      backgroundColor: 'rgba(245, 158, 11, 0.16)',
                      color: '#FCD34D',
                      border: '1px solid rgba(251, 191, 36, 0.42)',
                    }}
                  >
                    <span>已暂停 · 新到 {pausedNewCount} 条</span>
                    <button
                      type="button"
                      onClick={handleToggleLogPause}
                      className="underline underline-offset-2 font-semibold cursor-pointer"
                      style={{ color: '#FEF3C7' }}
                    >
                      立即恢复
                    </button>
                  </div>
                ) : (
                  <span />
                )}

                {(logLevel !== 'ALL' || Boolean(debouncedLogQuery)) && (
                  <div className="inline-flex items-center gap-2 tabular-nums" style={{ color: '#A9C2B6' }}>
                    <span>
                      匹配 {filteredLogEntries.length} / {logLines.length} 条
                    </span>
                    <button
                      type="button"
                      onClick={() => {
                        setLogLevel('ALL')
                        setLogQueryInput('')
                        setDebouncedLogQuery('')
                      }}
                      className="underline underline-offset-2 cursor-pointer"
                      style={{ color: '#6EE7B7' }}
                    >
                      重置筛选
                    </button>
                  </div>
                )}
              </div>
            )}

            <div
              ref={logBoxRef}
              className="h-72 overflow-y-auto font-mono text-xs leading-relaxed rounded-lg p-3.5 space-y-0.5"
              style={{
                backgroundColor: '#070D0B',
                color: '#D1E5DB',
                border: '1px solid rgba(209, 250, 229, 0.12)',
              }}
            >
              {logLines.length === 0 ? (
                <div style={{ color: '#8FA99D' }}>
                  {logPaused ? '当前视图已清空（日志流处于暂停缓冲状态）' : '等待实时 SSE 日志流输出…'}
                </div>
              ) : filteredLogEntries.length === 0 ? (
                <div className="py-6 text-center space-y-2" style={{ color: '#A9C2B6' }}>
                  <div>当前级别或关键词筛选条件下无匹配日志</div>
                  <button
                    type="button"
                    onClick={() => {
                      setLogLevel('ALL')
                      setLogQueryInput('')
                      setDebouncedLogQuery('')
                    }}
                    className="h-7 px-3 rounded-md text-xs font-medium cursor-pointer"
                    style={{
                      backgroundColor: '#14231D',
                      color: '#6EE7B7',
                      border: '1px solid rgba(52, 211, 153, 0.42)',
                    }}
                  >
                    重置筛选条件
                  </button>
                </div>
              ) : (
                filteredLogEntries.map((entry) => (
                  <div
                    key={entry.idx}
                    className="break-all"
                    style={{
                      color:
                        entry.level === 'ERROR'
                          ? '#FB7185'
                          : entry.level === 'WARN'
                          ? '#FBBF24'
                          : entry.level === 'INFO'
                          ? '#D1FAE5'
                          : '#9AB3A7',
                    }}
                  >
                    {entry.display}
                  </div>
                ))
              )}
            </div>
            </div>
          </CollapsiblePanel>
        </div>
      )}

      {/* Opaque Elevated Sticky Bottom Save Bar (Floats ONLY when dirty — zero wasted height or peek-through when clean) */}
      {stickySaveVisible && (
        <div
          ref={saveBarRef}
          className="em-sticky-dock sticky z-30 rounded-xl px-4 py-2.5 flex flex-wrap items-center justify-between gap-3"
          style={{
            bottom: 'var(--em-sticky-bottom)',
            backgroundColor: 'var(--bg-elevated)',
            border: '1px solid var(--accent)',
            boxShadow: 'var(--floating-bar-shadow)',
          }}
        >
          <div className="flex items-center gap-2 text-xs">
            <span
              className="w-2 h-2 rounded-full shrink-0"
              style={{ backgroundColor: dirty ? 'var(--warning)' : 'var(--accent)' }}
            />
            <span style={{ color: 'var(--text-secondary)' }}>
              {dirty ? '存在未保存的配置改动，保存后将原子写入并热生效' : '当前表单与磁盘 config.yaml 已同步'}
            </span>
          </div>

          <div className="flex items-center gap-2 ml-auto">
            {dirty && (
              <button
                type="button"
                disabled={savingCfg || discardingCfg}
                onClick={() => void loadAll(true)}
                className="em-btn-secondary h-8 px-3 rounded-lg text-xs disabled:opacity-55"
              >
                {discardingCfg ? '还原中…' : '放弃更改'}
              </button>
            )}
            <button
              type="button"
              onClick={() => void saveConfigForm()}
              disabled={!dirty || savingCfg}
              className="em-btn-primary h-8 min-w-[116px] px-4 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
            >
              {savingCfg ? (
                <>
                  <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                  <span>保存中…</span>
                </>
              ) : (
                <>
                  <Save className="w-3.5 h-3.5 shrink-0" />
                  <span>保存全部配置</span>
                </>
              )}
            </button>
          </div>
        </div>
      )}

      <DangerConfirmModal
        open={Boolean(pendingImportFile)}
        title="导入并覆盖全部系统配置"
        description="上传的 config.yaml 将经服务端校验迁移并覆盖当前全部配置，原文件会自动备份至 tmp/config.yaml.bak。"
        targetLabel={
          pendingImportFile
            ? privacyMode
              ? maskResourceName(pendingImportFile.name)
              : pendingImportFile.name
            : undefined
        }
        consequences={[
          '覆盖当前 115 / Telegram / 分类目录与清理策略配置',
          '自动热重载并立即对后台任务生效',
        ]}
        confirmLabel="确认导入覆盖"
        tone="danger"
        loading={importing}
        onConfirm={executeImportConfig}
        onCancel={() => setPendingImportFile(null)}
      />

      <DangerConfirmModal
        open={confirmRotateKey}
        title="重新生成 REST API 密钥"
        description="重新生成后旧 X-API-Key 立即失效，所有依赖旧密钥的脚本与第三方接入需同步替换。"
        confirmLabel="确认重置 API Key"
        tone="danger"
        loading={rotatingKey}
        onConfirm={executeRotateKey}
        onCancel={() => setConfirmRotateKey(false)}
      />
    </motion.div>
  )
}
