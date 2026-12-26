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
  Code2,
  SlidersHorizontal,
  AlertTriangle,
  Radio,
  WifiOff,
  Undo2,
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
  getCachedFullConfig,
  getCachedSettings,
  setCachedFullConfig,
  setCachedSettings,
  type FullConfigPayload,
  type SettingsPayload,
} from '@shared/api/client'
import type { SettingsSection } from '@shared/hooks/useUrlRouter'
import { SegmentedControl } from '@shared/components/SegmentedControl'
import { CollapsiblePanel } from '@shared/components/CollapsiblePanel'
import { DangerConfirmModal } from '@shared/components/DangerConfirmModal'
import { TagChipInput } from '@shared/components/TagChipInput'
import { McpSettingsCard } from '@shared/components/McpSettingsCard'
import { LockedControlGuard } from '@shared/components/LockedControlGuard'
import { ThemedCheckbox } from '@shared/components/ThemedCheckbox'
import { copyToClipboard } from '@shared/utils/clipboard'
import {
  maskAccount,
  maskPath,
  maskResourceName,
  maskText,
  maskUid,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { PrismSwitch } from '../components/PrismSwitch'
import { CloudExtractCookieCard } from '../components/CloudExtractCookieCard'

interface Props {
  section: SettingsSection
  onSectionChange: (next: SettingsSection) => void
  docsEnabled?: boolean
  onDirtyChange?: (dirty: boolean) => void
  discardSignal?: number
}

const SECTION_META: Record<SettingsSection, { title: string; subtitle: string }> = {
  general: {
    title: '常规运行',
    subtitle: '自动重试退避策略、Web/API 下载通知与默认保存目录控制',
  },
  core: {
    title: '核心凭证与目录',
    subtitle: 'Telegram 机器人热启停、115 AppID、云端在线解压 Cookie 通道、MCP 服务与分类目录映射',
  },
  media: {
    title: '媒体与清理',
    subtitle: '垃圾小文件清理阈值、防抖参数与 STRM/Emby 软链通知',
  },
  backup: {
    title: '配置与实时日志',
    subtitle: 'config.yaml 导入导出迁移、REST API 密钥、管理员密码与实时 SSE 日志终端',
  },
}

const CLEAN_PRESETS = ['50M', '100M', '200M', '400M']

type LogLevelFilter = 'ALL' | 'INFO' | 'WARN' | 'ERROR'

interface LogEntry {
  id: number
  raw: string
  level: Exclude<LogLevelFilter, 'ALL'> | 'OTHER'
}

const LOG_LEVEL_OPTIONS: ReadonlyArray<{ value: LogLevelFilter; label: string }> = [
  { value: 'ALL', label: '全部' },
  { value: 'INFO', label: 'INFO' },
  { value: 'WARN', label: 'WARN' },
  { value: 'ERROR', label: 'ERROR' },
]

function detectLogLevel(line: string): Exclude<LogLevelFilter, 'ALL'> | 'OTHER' {
  const structured = line.match(
    /(?:^|\s|\[)(CRITICAL|FATAL|ERROR|WARNING|WARN|INFO|DEBUG)(?:\]|\s|:|-|$)/i,
  )
  const tag = structured?.[1]?.toUpperCase()
  if (tag === 'ERROR' || tag === 'CRITICAL' || tag === 'FATAL') return 'ERROR'
  if (tag === 'WARN' || tag === 'WARNING') return 'WARN'
  if (tag === 'INFO') return 'INFO'
  if (tag === 'DEBUG') return 'OTHER'
  if (/\b(?:ERROR|CRITICAL|FATAL)\b/.test(line)) return 'ERROR'
  if (/\b(?:WARN|WARNING)\b/.test(line)) return 'WARN'
  if (/\bINFO\b/.test(line)) return 'INFO'
  return 'OTHER'
}

function formatLogLineForDisplay(line: string, privacyMode: boolean): string {
  if (!privacyMode) return line
  const bracketedPrefix = line.match(
    /^(\[\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\]\s*\[[A-Z]+\])/,
  )
  if (bracketedPrefix) {
    return `${bracketedPrefix[1]} ••••••••（隐私模式已脱敏）`
  }
  return maskText(line)
}

function getLogLevelPillStyle(level: LogLevelFilter, active: boolean): React.CSSProperties {
  if (!active) {
    return {
      backgroundColor: '#181B24',
      color: '#D4D4D8',
      border: '1px solid rgba(255, 255, 255, 0.16)',
    }
  }
  switch (level) {
    case 'ERROR':
      return {
        backgroundColor: 'rgba(244, 63, 94, 0.22)',
        color: '#FDA4AF',
        border: '1px solid rgba(251, 113, 133, 0.55)',
      }
    case 'WARN':
      return {
        backgroundColor: 'rgba(245, 158, 11, 0.22)',
        color: '#FDE68A',
        border: '1px solid rgba(251, 191, 36, 0.55)',
      }
    case 'INFO':
      return {
        backgroundColor: 'rgba(56, 189, 248, 0.20)',
        color: '#BAE6FD',
        border: '1px solid rgba(56, 189, 248, 0.52)',
      }
    default:
      return {
        backgroundColor: 'rgba(34, 211, 238, 0.20)',
        color: '#67E8F9',
        border: '1px solid rgba(34, 211, 238, 0.52)',
      }
  }
}

function serializeEditableConfig(cfg: FullConfigPayload | null, allowedUsers: string[]): string {
  if (!cfg) return ''
  return JSON.stringify({
    tg_enabled: Boolean(cfg.tg_enabled),
    bot_token: cfg.bot_token || '',
    allowed_user: allowedUsers,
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
  })
}

function serializeTgSection(cfg: FullConfigPayload | null, allowedUsers: string[]): string {
  if (!cfg) return ''
  return JSON.stringify({
    tg_enabled: Boolean(cfg.tg_enabled),
    bot_token: cfg.bot_token || '',
    allowed_user: allowedUsers,
  })
}

export default function SettingsPage({
  section,
  onSectionChange,
  docsEnabled = false,
  onDirtyChange,
  discardSignal = 0,
}: Props) {
  const { privacyMode, setPrivacyMode } = usePrivacyMode()
  const initialSettings = getCachedSettings()
  const initialCfg = getCachedFullConfig()

  const [settings, setSettings] = useState<SettingsPayload | null>(initialSettings)
  const [cfg, setCfg] = useState<FullConfigPayload | null>(initialCfg)
  const [savedCfg, setSavedCfg] = useState<FullConfigPayload | null>(initialCfg)
  const [allowedUserIds, setAllowedUserIds] = useState<string[]>(() =>
    (initialCfg?.allowed_user || []).map((v) => String(v)),
  )
  const [savedAllowedUserIds, setSavedAllowedUserIds] = useState<string[]>(() =>
    (initialCfg?.allowed_user || []).map((v) => String(v)),
  )

  const [initialLoading, setInitialLoading] = useState(!initialSettings || !initialCfg)
  const [loadError, setLoadError] = useState<string | null>(null)

  // Independent operation locks
  const [patchingKey, setPatchingKey] = useState<string | null>(null)
  const [resettingPath, setResettingPath] = useState(false)
  const [reloadingCfg, setReloadingCfg] = useState(false)
  const [savingCfg, setSavingCfg] = useState(false)
  const [restartingTg, setRestartingTg] = useState(false)
  const [confirmSaveAndRestartTg, setConfirmSaveAndRestartTg] = useState(false)

  // Backup / API Key / Password states
  const [showKey, setShowKey] = useState(false)
  const [copiedKey, setCopiedKey] = useState(false)
  const [importing, setImporting] = useState(false)
  const [pendingImportFile, setPendingImportFile] = useState<File | null>(null)
  const [confirmRotateKey, setConfirmRotateKey] = useState(false)
  const [rotatingKey, setRotatingKey] = useState(false)
  const importInputRef = useRef<HTMLInputElement | null>(null)

  // Password form with field-level validation
  const [curPwd, setCurPwd] = useState('')
  const [newPwd, setNewPwd] = useState('')
  const [newUser, setNewUser] = useState(initialSettings?.username || 'admin')
  const [changingPwd, setChangingPwd] = useState(false)
  const [pwdErrors, setPwdErrors] = useState<{
    newUser?: string
    curPwd?: string
    newPwd?: string
  }>({})

  // Live SSE logs (only connected while section === 'backup')
  const [logLines, setLogLines] = useState<LogEntry[]>([])
  const [autoScroll, setAutoScroll] = useState(true)
  const [logSseState, setLogSseState] = useState<'connecting' | 'connected' | 'disconnected'>('connecting')
  const [logReconnectNonce, setLogReconnectNonce] = useState(0)
  const [logLevelFilter, setLogLevelFilter] = useState<LogLevelFilter>('ALL')
  const [logKeyword, setLogKeyword] = useState('')
  const [debouncedLogKeyword, setDebouncedLogKeyword] = useState('')
  const [logKeywordComposing, setLogKeywordComposing] = useState(false)
  const [logPaused, setLogPaused] = useState(false)
  const [pausedLogCount, setPausedLogCount] = useState(0)
  const logBoxRef = useRef<HTMLDivElement | null>(null)
  const logSearchInputRef = useRef<HTMLInputElement | null>(null)
  const logLevelBtnRefs = useRef<Array<HTMLButtonElement | null>>([])
  const logNextIdRef = useRef(1)
  const logPausedRef = useRef(false)
  const pausedLogBufferRef = useRef<LogEntry[]>([])

  const toLogEntries = useCallback((lines: string[]): LogEntry[] => {
    return lines.map((raw) => ({
      id: logNextIdRef.current++,
      raw,
      level: detectLogLevel(raw),
    }))
  }, [])

  const loadAll = useCallback(async () => {
    setLoadError(null)
    if (!getCachedSettings() || !getCachedFullConfig()) {
      setInitialLoading(true)
    }
    try {
      const [sRes, cRes] = await Promise.all([api.getSettings(), api.getFullConfig()])
      setCachedSettings(sRes)
      setCachedFullConfig(cRes)
      setSettings(sRes)
      setCfg(cRes)
      setSavedCfg(cRes)
      setNewUser(sRes.username || 'admin')
      const uids = (cRes.allowed_user || []).map((v) => String(v))
      setAllowedUserIds(uids)
      setSavedAllowedUserIds(uids)
    } catch (err: any) {
      const msg = err?.message || '读取系统配置失败'
      setLoadError(msg)
      toast.error(msg)
    } finally {
      setInitialLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadAll()
  }, [loadAll])

  // Connect log SSE ONLY when viewing the 'backup' section
  useEffect(() => {
    if (section !== 'backup') return
    setLogSseState('connecting')
    const es = new EventSource('/api/v1/logs/stream?lines=150', { withCredentials: true })
    es.onopen = () => setLogSseState('connected')
    es.onerror = () => setLogSseState('disconnected')
    es.addEventListener('log_init', (ev: MessageEvent) => {
      try {
        const data = JSON.parse(ev.data)
        const incoming: string[] = Array.isArray(data.lines) ? data.lines : []
        if (!logPausedRef.current) {
          setLogLines(toLogEntries(incoming).slice(-500))
        }
        setLogSseState('connected')
      } catch {}
    })
    es.addEventListener('log_append', (ev: MessageEvent) => {
      try {
        const data = JSON.parse(ev.data)
        if (Array.isArray(data.lines) && data.lines.length > 0) {
          const entries = toLogEntries(data.lines)
          if (logPausedRef.current) {
            const nextBuf = [...pausedLogBufferRef.current, ...entries].slice(-500)
            pausedLogBufferRef.current = nextBuf
            setPausedLogCount(nextBuf.length)
          } else {
            setLogLines((prev) => [...prev, ...entries].slice(-500))
          }
        }
        setLogSseState('connected')
      } catch {}
    })
    return () => {
      es.close()
      logPausedRef.current = false
      pausedLogBufferRef.current = []
      setLogPaused(false)
      setPausedLogCount(0)
    }
  }, [section, logReconnectNonce, toLogEntries])

  // 150ms debounced keyword filter (IME composition-safe)
  useEffect(() => {
    if (logKeywordComposing) return
    const timer = window.setTimeout(() => {
      setDebouncedLogKeyword(logKeyword)
    }, 150)
    return () => window.clearTimeout(timer)
  }, [logKeyword, logKeywordComposing])

  // Masked display entries — strictly enforces privacy mode across filter/search/pause/clear
  const displayLogEntries = useMemo(
    () =>
      logLines.map((entry) => ({
        ...entry,
        display: formatLogLineForDisplay(entry.raw, privacyMode),
      })),
    [logLines, privacyMode],
  )

  const keywordMatchedLogs = useMemo(() => {
    const q = debouncedLogKeyword.trim().toLowerCase()
    if (!q) return displayLogEntries
    // Match strictly against `display` so privacy mode never leaks hidden plaintext via search
    return displayLogEntries.filter((entry) => entry.display.toLowerCase().includes(q))
  }, [displayLogEntries, debouncedLogKeyword])

  const logLevelCounts = useMemo(() => {
    const counts: Record<LogLevelFilter, number> = {
      ALL: keywordMatchedLogs.length,
      INFO: 0,
      WARN: 0,
      ERROR: 0,
    }
    for (const entry of keywordMatchedLogs) {
      if (entry.level === 'INFO') counts.INFO += 1
      else if (entry.level === 'WARN') counts.WARN += 1
      else if (entry.level === 'ERROR') counts.ERROR += 1
    }
    return counts
  }, [keywordMatchedLogs])

  const filteredLogEntries = useMemo(() => {
    if (logLevelFilter === 'ALL') return keywordMatchedLogs
    return keywordMatchedLogs.filter((entry) => entry.level === logLevelFilter)
  }, [keywordMatchedLogs, logLevelFilter])

  useEffect(() => {
    if (autoScroll && !logPaused && logBoxRef.current) {
      logBoxRef.current.scrollTop = logBoxRef.current.scrollHeight
    }
  }, [filteredLogEntries, autoScroll, logPaused])

  const handleToggleLogPause = () => {
    if (!logPausedRef.current) {
      logPausedRef.current = true
      setLogPaused(true)
    } else {
      logPausedRef.current = false
      const buffered = pausedLogBufferRef.current
      pausedLogBufferRef.current = []
      setPausedLogCount(0)
      if (buffered.length > 0) {
        setLogLines((prev) => [...prev, ...buffered].slice(-500))
      }
      setLogPaused(false)
      setAutoScroll(true)
    }
  }

  const handleClearLogView = () => {
    setLogLines([])
    toast.info('已清空当前视图')
  }

  const handleClearLogKeyword = () => {
    setLogKeyword('')
    setDebouncedLogKeyword('')
    logSearchInputRef.current?.focus()
  }

  const handleResetLogFilters = () => {
    setLogLevelFilter('ALL')
    setLogKeyword('')
    setDebouncedLogKeyword('')
  }

  const handleLogLevelKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>, idx: number) => {
    const len = LOG_LEVEL_OPTIONS.length
    let nextIdx = -1
    if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
      nextIdx = (idx + 1) % len
    } else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
      nextIdx = (idx - 1 + len) % len
    } else if (e.key === 'Home') {
      nextIdx = 0
    } else if (e.key === 'End') {
      nextIdx = len - 1
    }
    if (nextIdx >= 0) {
      e.preventDefault()
      setLogLevelFilter(LOG_LEVEL_OPTIONS[nextIdx].value)
      logLevelBtnRefs.current[nextIdx]?.focus()
    }
  }

  // Force mask API Key & clear plaintext log search query whenever privacy mode is enabled
  useEffect(() => {
    if (privacyMode) {
      setShowKey(false)
      setLogKeyword('')
      setDebouncedLogKeyword('')
    }
  }, [privacyMode])

  // Dirty tracking against saved snapshot
  const isDirty = useMemo(() => {
    if (!cfg || !savedCfg) return false
    return (
      serializeEditableConfig(cfg, allowedUserIds) !==
      serializeEditableConfig(savedCfg, savedAllowedUserIds)
    )
  }, [cfg, savedCfg, allowedUserIds, savedAllowedUserIds])

  const isTgDirty = useMemo(() => {
    if (!cfg || !savedCfg) return false
    return (
      serializeTgSection(cfg, allowedUserIds) !==
      serializeTgSection(savedCfg, savedAllowedUserIds)
    )
  }, [cfg, savedCfg, allowedUserIds, savedAllowedUserIds])

  useEffect(() => {
    if (onDirtyChange) onDirtyChange(isDirty)
    return () => {
      if (onDirtyChange) onDirtyChange(false)
    }
  }, [isDirty, onDirtyChange])

  // Sync revert when parent confirms discarding unsaved edits across section switches
  const prevDiscardRef = useRef(discardSignal)
  useEffect(() => {
    if (discardSignal !== prevDiscardRef.current) {
      prevDiscardRef.current = discardSignal
      if (savedCfg) {
        setCfg(savedCfg)
        setAllowedUserIds(savedAllowedUserIds)
      }
    }
  }, [discardSignal, savedCfg, savedAllowedUserIds])

  const discardChanges = () => {
    if (!savedCfg) return
    setCfg(savedCfg)
    setAllowedUserIds(savedAllowedUserIds)
    toast.info('已放弃未保存的更改并还原')
  }

  const patchQuick = async (lockKey: string, body: Record<string, any>, msg?: string) => {
    if (patchingKey) return
    setPatchingKey(lockKey)
    try {
      const res = await api.updateSettings(body)
      setCachedSettings(res)
      setSettings(res)
      if (msg) toast.success(msg)
    } catch (err: any) {
      toast.error(err?.message || '更新设置失败')
    } finally {
      setPatchingKey(null)
    }
  }

  const handleResetDefaultPath = async () => {
    if (resettingPath) return
    setResettingPath(true)
    try {
      await api.resetDefaultPath()
      await loadAll()
      toast.success('已重置记住的默认目录')
    } catch (err: any) {
      toast.error(err?.message || '重置默认目录失败')
    } finally {
      setResettingPath(false)
    }
  }

  const handleReloadConfig = async () => {
    if (reloadingCfg) return
    setReloadingCfg(true)
    try {
      await api.reloadConfig()
      await loadAll()
      toast.success('已从磁盘重载 config.yaml')
    } catch (err: any) {
      toast.error(err?.message || '重载磁盘配置失败')
    } finally {
      setReloadingCfg(false)
    }
  }

  const saveConfigForm = async (): Promise<boolean> => {
    if (!cfg || savingCfg) return false
    setSavingCfg(true)
    try {
      const payload = {
        ...cfg,
        allowed_user: allowedUserIds.join(', '),
      }
      const saved = await api.saveFullConfig(payload)
      const uids = (saved.allowed_user || []).map((v) => String(v))
      setCachedFullConfig(saved)
      setCfg(saved)
      setSavedCfg(saved)
      setAllowedUserIds(uids)
      setSavedAllowedUserIds(uids)
      const sRes = await api.getSettings()
      setCachedSettings(sRes)
      setSettings(sRes)
      toast.success('配置已原子保存至 config.yaml 并热生效')
      return true
    } catch (err: any) {
      toast.error(err?.message || '保存配置失败')
      return false
    } finally {
      setSavingCfg(false)
    }
  }

  const executeRestartTg = async () => {
    if (restartingTg) return
    setRestartingTg(true)
    try {
      const st = await api.tgRestart()
      setCfg((prev) => {
        const next = prev ? { ...prev, tg_status: st } : prev
        if (next) setCachedFullConfig(next)
        return next
      })
      setSavedCfg((prev) => (prev ? { ...prev, tg_status: st } : prev))
      toast.success(`TG Bot 状态已同步：${st.state}`)
    } catch (err: any) {
      toast.error(err?.message || '重启 TG Bot 失败')
    } finally {
      setRestartingTg(false)
    }
  }

  const handleRestartTgClick = () => {
    if (isTgDirty) {
      setConfirmSaveAndRestartTg(true)
      return
    }
    void executeRestartTg()
  }

  const handleSaveAndRestartTg = async () => {
    const ok = await saveConfigForm()
    setConfirmSaveAndRestartTg(false)
    if (ok) {
      await executeRestartTg()
    }
  }

  const executeImportConfig = async () => {
    if (!pendingImportFile) return
    setImporting(true)
    try {
      const res = await api.importConfigFile(pendingImportFile)
      toast.success(res.message || '配置导入成功并已热生效')
      setPendingImportFile(null)
      await loadAll()
    } catch (err: any) {
      toast.error(err?.message || '导入配置失败')
    } finally {
      setImporting(false)
    }
  }

  const handleCopyApiKey = async () => {
    if (!settings?.api_key) return
    const ok = await copyToClipboard(settings.api_key)
    if (ok) {
      setCopiedKey(true)
      toast.success('API Key 已复制到剪贴板')
      window.setTimeout(() => setCopiedKey(false), 2000)
    } else {
      toast.error('复制失败，请手动选中复制')
    }
  }

  const executeRotateKey = async () => {
    setRotatingKey(true)
    try {
      const res = await api.rotateApiKey()
      setSettings((s) => {
        const next = s ? { ...s, api_key: res.api_key } : s
        if (next) setCachedSettings(next)
        return next
      })
      if (!privacyMode) {
        setShowKey(true)
      }
      setConfirmRotateKey(false)
      toast.success('已生成新的 API Key 并写入 config.yaml')
    } catch (err: any) {
      toast.error(err?.message || '重置 API Key 失败')
    } finally {
      setRotatingKey(false)
    }
  }

  const handleChangePwd = async (e: React.FormEvent) => {
    e.preventDefault()
    if (changingPwd) return

    const errs: { newUser?: string; curPwd?: string; newPwd?: string } = {}
    if (!newUser.trim()) errs.newUser = '请输入管理员用户名'
    if (!curPwd) errs.curPwd = '请输入当前登录密码'
    if (newPwd.length < 6) errs.newPwd = '新密码长度不能少于 6 位'
    setPwdErrors(errs)
    if (Object.keys(errs).length > 0) return

    setChangingPwd(true)
    try {
      await api.changePassword(curPwd, newPwd, newUser.trim())
      setCurPwd('')
      setNewPwd('')
      setPwdErrors({})
      toast.success('登录账号/密码已更新并同步至 config.yaml')
    } catch (err: any) {
      toast.error(err?.message || '修改密码失败')
    } finally {
      setChangingPwd(false)
    }
  }

  // Category folder visual editor helpers
  const categories = cfg?.category_folder || []
  const setCategories = (next: any[]) => setCfg((prev) => (prev ? { ...prev, category_folder: next } : prev))

  const addCategory = () => {
    const idx = categories.length + 1
    setCategories([
      ...categories,
      { name: `cat_${idx}`, display_name: `新分类 ${idx}`, path_map: [{ name: '默认目录', path: '/115BotDownload' }] },
    ])
  }

  const updateCatField = (cIdx: number, field: string, value: string) => {
    setCategories(categories.map((c, i) => (i === cIdx ? { ...c, [field]: value } : c)))
  }

  const removeCategory = (cIdx: number) => {
    setCategories(categories.filter((_, i) => i !== cIdx))
  }

  const addSubPath = (cIdx: number) => {
    setCategories(
      categories.map((c, i) =>
        i === cIdx ? { ...c, path_map: [...(c.path_map || []), { name: '子目录', path: '/115BotDownload/Sub' }] } : c,
      ),
    )
  }

  const updateSubPath = (cIdx: number, pIdx: number, field: 'name' | 'path', value: string) => {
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
        return { text: tgState === 'disabled' ? '已关闭' : '已停止', bg: 'var(--bg-subtle)', fg: 'var(--text-secondary)', border: 'var(--border-control)' }
    }
  })()

  const origin = typeof window !== 'undefined' ? window.location.origin : 'https://panel.example.com'
  const meta = SECTION_META[section]
  const activeRetryCapLabel =
    settings?.retry_cap_options?.find((opt) => opt.hours === settings.retry_max_wait_hours)?.label ||
    `${settings?.retry_max_wait_hours ?? 24} 小时`
  const retryWaitSegments = (settings?.retry_wait_chain || '')
    .split(/\s*(?:→|->)\s*/)
    .map((seg) => seg.trim())
    .filter(Boolean)

  const canSaveSection = section === 'core' || section === 'media'
  const outerMaxW = section === 'backup' ? 'max-w-[1160px]' : 'max-w-[740px]'

  return (
    <motion.div
      key={section}
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.18, ease: [0.23, 1, 0.32, 1] }}
      className={`space-y-6 ${outerMaxW}`}
    >
      {/* Header */}
      <div className="flex flex-wrap items-start justify-between gap-3 max-w-[740px]">
        <div>
          <h1 className="text-xl sm:text-2xl font-semibold tracking-tight" style={{ color: 'var(--text-primary)' }}>
            {meta.title}
          </h1>
          <p className="text-xs mt-1 leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
            {meta.subtitle}（Schema v{cfg?.config_version ?? 2} / DB v{cfg?.db_schema_version ?? 2}）
          </p>
        </div>

        {canSaveSection && cfg && (
          <span
            className="inline-flex items-center gap-1.5 h-8 px-3 rounded-xl text-xs font-medium shrink-0"
            style={
              isDirty
                ? {
                    backgroundColor: 'var(--warning-soft)',
                    color: 'var(--warning)',
                    border: '1px solid var(--warning-border)',
                  }
                : {
                    backgroundColor: 'var(--bg-subtle)',
                    color: 'var(--text-secondary)',
                    border: '1px solid var(--border-subtle)',
                  }
            }
          >
            <span
              className="w-1.5 h-1.5 rounded-full shrink-0"
              style={{ backgroundColor: isDirty ? 'var(--warning)' : 'var(--success)' }}
            />
            {isDirty ? '存在未保存改动（见底栏保存）' : '已与磁盘配置同步'}
          </span>
        )}
      </div>

      {/* Mobile-only Section Switcher (Desktop uses 3-level left sidebar — zero redundant tabs!) */}
      <div className="md:hidden overflow-x-auto pb-1 no-scrollbar">
        <SegmentedControl<SettingsSection>
          ariaLabel="设置子模块"
          size="sm"
          value={section}
          onChange={onSectionChange}
          options={[
            { value: 'general', label: '常规运行' },
            { value: 'core', label: '核心凭证' },
            { value: 'media', label: '媒体清理' },
            { value: 'backup', label: '配置日志' },
          ]}
        />
      </div>

      {/* Initial Loading Skeleton or Dedicated Failure Card */}
      {initialLoading && !settings && !cfg ? (
        <div className="space-y-5 max-w-[740px]" aria-busy="true" aria-label="正在读取系统设置">
          {[1, 2, 3].map((n) => (
            <div key={n} className="prism-card rounded-2xl space-y-4">
              <div className="flex items-center justify-between gap-4">
                <div className="space-y-2 flex-1">
                  <div className="prism-skeleton h-5 w-40" />
                  <div className="prism-skeleton h-4 w-72 max-w-[80%]" />
                </div>
                <div className="prism-skeleton h-6 w-11 rounded-full" />
              </div>
              <div className="prism-skeleton h-10 w-full rounded-xl" />
            </div>
          ))}
        </div>
      ) : !settings && !cfg && loadError ? (
        <div
          role="alert"
          className="max-w-[740px] rounded-2xl p-6 flex flex-col sm:flex-row sm:items-center justify-between gap-4"
          style={{
            backgroundColor: 'var(--danger-soft)',
            border: '1px solid var(--danger-border)',
          }}
        >
          <div className="flex items-start gap-3">
            <AlertTriangle className="w-5 h-5 shrink-0 mt-0.5" style={{ color: 'var(--danger)' }} />
            <div className="space-y-1">
              <h2 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                读取系统配置失败
              </h2>
              <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                {loadError}
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={() => void loadAll()}
            className="prism-btn-primary h-9 min-w-[116px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 shrink-0"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            立即重试
          </button>
        </div>
      ) : (
        <>
          {/* SECTION 1: 常规运行 */}
          {section === 'general' && settings && (
            <div className="space-y-5 max-w-[740px]">
              <section data-setting-id="auto-retry" className="scroll-mt-24 prism-card prism-card-accent rounded-2xl space-y-5">
                <div className="flex items-center justify-between gap-4">
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <h2 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                        自动重试机制
                      </h2>
                      <span
                        className="text-xs font-medium min-w-[60px]"
                        style={{ color: 'var(--accent)' }}
                        aria-live="polite"
                      >
                        {patchingKey === 'auto_retry' ? '保存中…' : ''}
                      </span>
                    </div>
                    <p className="text-xs mt-1 leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                      默认关闭；开启后对未完成任务按 2 倍退避自动重新提交至 115 离线下载
                    </p>
                  </div>
                  <PrismSwitch
                    checked={Boolean(settings.auto_retry_enabled)}
                    disabled={patchingKey !== null}
                    onChange={(next) =>
                      void patchQuick(
                        'auto_retry',
                        { auto_retry_enabled: next },
                        next ? '已开启自动重试机制' : '已关闭自动重试机制',
                      )
                    }
                    ariaLabel="切换自动重试机制"
                  />
                </div>

                {/* Permanent >=12px Auto-Retry Rules Guide (always visible, never hidden behind flag) */}
                <div
                  className="rounded-xl p-3.5 text-xs space-y-2 leading-relaxed"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    border: '1px solid var(--border-subtle)',
                    color: 'var(--text-secondary)',
                  }}
                >
                  <div className="flex items-center gap-1.5 font-semibold" style={{ color: 'var(--text-primary)' }}>
                    <Info className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
                    自动重试工作规则（2 倍指数退避）
                  </div>
                  <ul className="list-disc list-inside space-y-1">
                    <li>
                      <strong style={{ color: 'var(--text-primary)' }}>触发条件</strong>
                      ：离线任务超时或连续 10 分钟无进度变化时自动进入后台重试队列。
                    </li>
                    <li>
                      <strong style={{ color: 'var(--text-primary)' }}>退避节奏</strong>
                      ：每轮等待时间翻倍，最大限度降低 115 接口频控风险；当前最长上限{' '}
                      <strong className="tabular-nums" style={{ color: 'var(--text-primary)' }}>
                        {activeRetryCapLabel}
                      </strong>
                      {settings.retry_attempt_count ? `（共 ${settings.retry_attempt_count} 次尝试）` : ''}。
                    </li>
                    <li>
                      <strong style={{ color: 'var(--text-primary)' }}>通知与管理</strong>
                      ：补全成功或最终失败时发一次通知，可在「任务队列 → 待重试」随时查看或手动立即重试。
                    </li>
                  </ul>
                  {retryWaitSegments.length > 0 && (
                    <div
                      className="pt-2 font-mono text-xs tabular-nums flex flex-wrap items-center gap-x-1 gap-y-0.5"
                      style={{ borderTop: '1px solid var(--border-subtle)' }}
                    >
                      <span className="whitespace-nowrap" style={{ color: 'var(--text-primary)' }}>
                        等待序列：
                      </span>
                      {retryWaitSegments.map((seg, idx) => (
                        <React.Fragment key={`chain-${seg}-${idx}`}>
                          {idx > 0 && (
                            <span className="whitespace-nowrap" style={{ color: 'var(--text-muted)' }}>
                              →
                            </span>
                          )}
                          <span className="whitespace-nowrap">{seg}</span>
                        </React.Fragment>
                      ))}
                    </div>
                  )}
                </div>

                {/* LockedControlGuard: Retry Cap locked when auto_retry_enabled is OFF */}
                <div
                  data-setting-id="retry-max-wait"
                  className="scroll-mt-24 pt-4 space-y-2.5"
                  style={{ borderTop: '1px solid var(--border-subtle)' }}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                      最长等待上限（每次翻倍，达到上限后标记为失败）
                    </span>
                    <span className="text-xs font-medium min-w-[60px] text-right" style={{ color: 'var(--accent)' }}>
                      {patchingKey === 'retry_cap' ? '保存中…' : ''}
                    </span>
                  </div>

                  <LockedControlGuard
                    locked={!Boolean(settings.auto_retry_enabled)}
                    reason="「自动重试机制」当前已关闭，开启后可调整最长退避等待上限。"
                    actionLabel="立即开启自动重试"
                    onAction={() =>
                      void patchQuick('auto_retry', { auto_retry_enabled: true }, '已开启自动重试机制')
                    }
                  >
                    <div className="flex flex-wrap gap-2">
                      {(settings.retry_cap_options || []).map((opt) => {
                        const active = settings.retry_max_wait_hours === opt.hours
                        return (
                          <button
                            key={opt.hours}
                            type="button"
                            disabled={patchingKey !== null}
                            onClick={() =>
                              void patchQuick(
                                'retry_cap',
                                { retry_max_wait_hours: opt.hours },
                                `重试上限已改为 ${opt.label}`,
                              )
                            }
                            className="h-8 px-3 rounded-xl text-xs font-medium cursor-pointer transition-[background-color,color,transform] duration-150 active:scale-[0.97] disabled:opacity-50"
                            style={{
                              backgroundColor: active ? 'var(--accent-solid)' : 'var(--bg-subtle)',
                              color: active ? 'var(--accent-solid-fg)' : 'var(--text-primary)',
                              border: `1px solid ${active ? 'var(--accent-border)' : 'var(--border-control)'}`,
                            }}
                          >
                            {opt.label}
                          </button>
                        )
                      })}
                    </div>
                  </LockedControlGuard>
                </div>
              </section>

              <section data-setting-id="notify-tg" className="scroll-mt-24 prism-card rounded-2xl space-y-5">
                <div className="space-y-3">
                  <div className="flex items-center justify-between gap-4">
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <h2 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                          Web / API 下载完成同步通知 Telegram
                        </h2>
                        <span className="text-xs font-medium min-w-[60px]" style={{ color: 'var(--accent)' }}>
                          {patchingKey === 'notify_tg' ? '保存中…' : ''}
                        </span>
                      </div>
                      <p className="text-xs mt-1 leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        开启后，从 Web 面板或 REST API 投递的下载任务完成时会向 Telegram 推送一条汇总消息
                      </p>
                    </div>
                    <PrismSwitch
                      checked={Boolean(settings.notify_tg_on_web_download)}
                      disabled={patchingKey !== null}
                      onChange={(next) =>
                        void patchQuick('notify_tg', { notify_tg_on_web_download: next }, '已更新 Telegram 通知设置')
                      }
                      ariaLabel="切换 Telegram 同步通知"
                    />
                  </div>

                  {/* Current TG Bot Runtime Dependency Hint */}
                  <div
                    className="rounded-xl px-3.5 py-2.5 text-xs flex flex-wrap items-center justify-between gap-2"
                    style={{
                      backgroundColor: tgState === 'running' ? 'var(--bg-subtle)' : 'var(--warning-soft)',
                      border: `1px solid ${
                        tgState === 'running' ? 'var(--border-subtle)' : 'var(--warning-border)'
                      }`,
                      color: tgState === 'running' ? 'var(--text-secondary)' : 'var(--warning)',
                    }}
                  >
                    <span className="inline-flex items-center gap-2">
                      <Send className="w-3.5 h-3.5 shrink-0" />
                      <span style={{ color: 'var(--text-primary)' }}>
                        当前 Telegram Bot 运行态：<strong>{tgBadge.text}</strong>
                        {tgState !== 'running'
                          ? '（未在线时无法实际推送消息，需先在核心凭证配置并启用）'
                          : ''}
                      </span>
                    </span>
                    <button
                      type="button"
                      onClick={() => onSectionChange('core')}
                      className="text-xs font-medium inline-flex items-center gap-1 hover:underline cursor-pointer shrink-0"
                      style={{ color: 'var(--accent)' }}
                    >
                      前往核心凭证
                      <ArrowRight className="w-3 h-3" />
                    </button>
                  </div>
                </div>

                <div
                  data-setting-id="default-save-path"
                  className="scroll-mt-24 pt-4 flex flex-wrap items-center justify-between gap-3 text-xs"
                  style={{ borderTop: '1px solid var(--border-subtle)' }}
                >
                  <div className="min-w-0 truncate" style={{ color: 'var(--text-secondary)' }}>
                    当前记忆默认目录：
                    <code className="font-mono font-medium ml-1" style={{ color: 'var(--accent)' }}>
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
                      className="prism-btn-secondary h-8 min-w-[116px] px-3 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-50"
                    >
                      {resettingPath ? (
                        <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin" />
                      ) : (
                        <RotateCcw className="w-3.5 h-3.5" />
                      )}
                      <span>{resettingPath ? '重置中…' : '重置默认目录'}</span>
                    </button>
                    <button
                      type="button"
                      disabled={reloadingCfg}
                      onClick={() => void handleReloadConfig()}
                      className="prism-btn-secondary h-8 min-w-[116px] px-3 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-50"
                    >
                      <RefreshCw
                        data-loading-spinner={reloadingCfg ? 'true' : undefined}
                        className={`w-3.5 h-3.5 ${reloadingCfg ? 'animate-spin' : ''}`}
                        style={{ color: 'var(--accent)' }}
                      />
                      <span>{reloadingCfg ? '重载中…' : '重载磁盘配置'}</span>
                    </button>
                  </div>
                </div>
              </section>
            </div>
          )}

          {/* SECTION 2: 核心凭证 */}
          {section === 'core' && (
            <div className="space-y-5 max-w-[740px]">
              {cfg && (
                <>
                  {/* Telegram Bot Configuration Card */}
                  <section data-setting-id="tg-bot" className="scroll-mt-24 prism-card prism-card-accent rounded-2xl space-y-4">
                    <div className="flex flex-wrap items-center justify-between gap-3">
                      <div className="flex flex-wrap items-center gap-2">
                        <Send className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                        <h2 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                          Telegram 机器人
                        </h2>
                        <span
                          className="text-xs font-medium px-2.5 py-0.5 rounded-full"
                          style={{
                            backgroundColor: tgBadge.bg,
                            color: tgBadge.fg,
                            border: `1px solid ${tgBadge.border}`,
                          }}
                        >
                          {tgBadge.text}
                        </span>
                      </div>

                      <div className="flex items-center gap-3">
                        <ThemedCheckbox
                          checked={Boolean(cfg.tg_enabled)}
                          disabled={privacyMode}
                          onChange={(next) => setCfg({ ...cfg, tg_enabled: next })}
                          label="启用 TG Bot"
                        />
                        <button
                          type="button"
                          onClick={handleRestartTgClick}
                          disabled={restartingTg || (!cfg.tg_enabled && !isTgDirty)}
                          className="prism-btn-secondary h-8 min-w-[88px] px-3 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                        >
                          <RefreshCw
                            data-loading-spinner={restartingTg ? 'true' : undefined}
                            className={`w-3.5 h-3.5 ${restartingTg ? 'animate-spin' : ''}`}
                          />
                          <span>{restartingTg ? '重启中…' : '热重启'}</span>
                        </button>
                      </div>
                    </div>

                    {cfg.tg_status?.last_error && (
                      <div
                        role="alert"
                        className="rounded-xl px-3.5 py-2.5 text-xs leading-relaxed"
                        style={{
                          backgroundColor: 'var(--danger-soft)',
                          border: '1px solid var(--danger-border)',
                          color: 'var(--danger)',
                        }}
                      >
                        最近异常：{privacyMode ? maskText(cfg.tg_status.last_error) : cfg.tg_status.last_error}
                      </div>
                    )}

                    <LockedControlGuard
                      locked={privacyMode || !Boolean(cfg.tg_enabled)}
                      reason={
                        privacyMode
                          ? '隐私脱敏模式已开启，Bot Token 与允许用户 ID 已隐藏并锁定编辑。'
                          : '「启用 TG Bot」当前未勾选，勾选后可配置 Bot Token、允许用户 ID 并热重启。'
                      }
                      actionLabel={privacyMode ? '关闭隐私模式' : '启用 TG Bot'}
                      onAction={() => {
                        if (privacyMode) setPrivacyMode(false)
                        else setCfg({ ...cfg, tg_enabled: true })
                      }}
                    >
                      <div className="space-y-3.5">
                        <div className="space-y-1.5">
                          <label htmlFor="cfg-bot-token" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                            Bot Token
                          </label>
                          <input
                            id="cfg-bot-token"
                            type="text"
                            value={privacyMode ? (cfg.bot_token ? '••••••••••••••••••••••••' : '') : (cfg.bot_token || '')}
                            onChange={(e) => setCfg({ ...cfg, bot_token: e.target.value })}
                            placeholder="123456:ABC-DEF..."
                            className="prism-input h-10 px-3.5 text-base sm:text-xs font-mono"
                          />
                          <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                            在 Telegram 中联系 <code>@BotFather</code> 创建机器人获取 Token，保存后可热重启立即生效。
                          </p>
                        </div>

                        <div className="space-y-1.5">
                          <label className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                            允许使用的 TG 用户 ID（按回车、逗号或粘贴自动拆分）
                          </label>
                          <TagChipInput
                            values={allowedUserIds}
                            onChange={setAllowedUserIds}
                            ariaLabel="允许的 TG 用户 ID"
                            placeholder="输入纯数字 User ID 后回车"
                            validate={(tok) => (/^-?\d+$/.test(tok) ? null : '须为数字 ID')}
                            formatDisplay={(tok) => (privacyMode ? maskUid(tok) : tok)}
                            disabled={privacyMode || !Boolean(cfg.tg_enabled)}
                          />
                          <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                            白名单保护：仅此处填写的 Telegram 数字 ID（可通过 <code>@userinfobot</code> 查询）能操作机器人。
                          </p>
                        </div>
                      </div>
                    </LockedControlGuard>
                  </section>

                  {/* 115 AppID & Default Save Path */}
                  <section data-setting-id="app-id-115" className="scroll-mt-24 prism-card rounded-2xl space-y-4">
                    <div>
                      <h2 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                        115 开放平台与默认路径
                      </h2>
                      <p className="text-xs mt-1 leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        在 115 开放平台（open.115.com）创建应用后获取 AppID，用于发起本机扫码授权。
                      </p>
                    </div>
                    <LockedControlGuard
                      locked={privacyMode}
                      reason="隐私脱敏模式已开启，AppID 与默认目录路径已打码并锁定编辑。"
                      actionLabel="关闭隐私模式"
                      onAction={() => setPrivacyMode(false)}
                    >
                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
                        <div className="space-y-1.5">
                          <label htmlFor="cfg-appid-115" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                            115 开放平台 AppID
                          </label>
                          <input
                            id="cfg-appid-115"
                            type="text"
                            value={privacyMode ? maskUid(cfg.app_id_115) : (cfg.app_id_115 || '')}
                            onChange={(e) => setCfg({ ...cfg, app_id_115: e.target.value })}
                            placeholder="100195123"
                            className="prism-input h-10 px-3.5 text-base sm:text-xs font-mono"
                          />
                        </div>
                        <div className="space-y-1.5">
                          <label htmlFor="cfg-default-path" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                            默认下载目录
                          </label>
                          <input
                            id="cfg-default-path"
                            type="text"
                            value={privacyMode ? maskPath(cfg.default_save_path) : (cfg.default_save_path || '')}
                            onChange={(e) => setCfg({ ...cfg, default_save_path: e.target.value })}
                            placeholder="/影视/电影/外语电影"
                            className="prism-input h-10 px-3.5 text-base sm:text-xs font-mono"
                          />
                        </div>
                      </div>
                    </LockedControlGuard>
                  </section>
                </>
              )}

              {/* 115 Cloud Online Extract Optional Cookie & QR Channel Card */}
              <CloudExtractCookieCard />

              {/* MCP Service Integration & Policy Management Panel */}
              <McpSettingsCard />

              {cfg && (
                <>
                  {/* Low-frequency TG MTProto / Large Video parameters collapsed by default */}
                  <CollapsiblePanel
                    title="高级 TG 转存参数（可选）"
                    summary="大视频转存 Bot 名称、TG API ID 与 TG API Hash"
                    icon={<SlidersHorizontal className="w-4 h-4" />}
                    defaultOpen={false}
                  >
                    <LockedControlGuard
                      locked={privacyMode}
                      reason="隐私脱敏模式已开启，高级转存凭据已锁定编辑。"
                      actionLabel="关闭隐私模式"
                      onAction={() => setPrivacyMode(false)}
                    >
                      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                        <div className="space-y-1.5">
                          <label htmlFor="cfg-bot-name" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                            大视频转存 Bot 名称
                          </label>
                          <input
                            id="cfg-bot-name"
                            type="text"
                            value={privacyMode ? maskAccount(cfg.bot_name) : (cfg.bot_name || '')}
                            onChange={(e) => setCfg({ ...cfg, bot_name: e.target.value })}
                            placeholder="@my_115_bot"
                            className="prism-input h-9 px-3 text-base sm:text-xs"
                          />
                        </div>
                        <div className="space-y-1.5">
                          <label htmlFor="cfg-tg-api-id" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                            TG API ID
                          </label>
                          <input
                            id="cfg-tg-api-id"
                            type="text"
                            value={privacyMode ? maskUid(cfg.tg_api_id) : (cfg.tg_api_id || '')}
                            onChange={(e) => setCfg({ ...cfg, tg_api_id: e.target.value })}
                            className="prism-input h-9 px-3 text-base sm:text-xs font-mono"
                          />
                        </div>
                        <div className="space-y-1.5">
                          <label htmlFor="cfg-tg-api-hash" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                            TG API Hash
                          </label>
                          <input
                            id="cfg-tg-api-hash"
                            type="text"
                            value={privacyMode ? (cfg.tg_api_hash ? '••••••••••••••••' : '') : (cfg.tg_api_hash || '')}
                            onChange={(e) => setCfg({ ...cfg, tg_api_hash: e.target.value })}
                            className="prism-input h-9 px-3 text-base sm:text-xs font-mono"
                          />
                        </div>
                      </div>
                    </LockedControlGuard>
                  </CollapsiblePanel>

                  {/* Category Folder Editor with explicit column headers & >=12px guidance */}
                  <section data-setting-id="category-folder" className="scroll-mt-24 prism-card rounded-2xl space-y-4">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div>
                        <h2 className="text-sm font-semibold flex items-center gap-2" style={{ color: 'var(--text-primary)' }}>
                          <Folder className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                          分类下载目录配置
                        </h2>
                        <p className="text-xs mt-1 leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                          配置后将在「添加下载」页与 Telegram 按钮菜单中直接平铺为快捷保存目录。大类负责分组展示，每个大类下可配置多个 115 绝对路径。
                        </p>
                      </div>
                      {!privacyMode && (
                        <button
                          type="button"
                          onClick={addCategory}
                          className="prism-btn-secondary h-8 px-3 rounded-xl text-xs inline-flex items-center gap-1 shrink-0"
                        >
                          <Plus className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                          新增分类
                        </button>
                      )}
                    </div>

                    <LockedControlGuard
                      locked={privacyMode}
                      reason="隐私脱敏模式已开启，分类目录与网盘路径已打码并锁定增删改。"
                      actionLabel="关闭隐私模式"
                      onAction={() => setPrivacyMode(false)}
                    >
                      {categories.length === 0 ? (
                        <div className="py-6 text-center text-xs" style={{ color: 'var(--text-secondary)' }}>
                          暂无分类目录，点击右上角「新增分类」添加
                        </div>
                      ) : (
                        <div className="divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
                          {categories.map((cat, cIdx) => (
                            <div
                              key={cIdx}
                              className="py-4 first:pt-1 last:pb-1 space-y-3"
                              style={{ borderColor: 'var(--border-subtle)' }}
                            >
                              {/* Category row explicit headers */}
                              <div className="grid grid-cols-1 sm:grid-cols-[minmax(0,1fr)_128px_auto] gap-2 items-end">
                                <div className="space-y-1">
                                  <span className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                                    大类显示名称
                                  </span>
                                  <input
                                    type="text"
                                    aria-label={`分类 ${cIdx + 1} 显示名`}
                                    value={privacyMode ? maskAccount(cat.display_name) : (cat.display_name || '')}
                                    onChange={(e) => updateCatField(cIdx, 'display_name', e.target.value)}
                                    placeholder="如：电影"
                                    className="prism-input h-9 px-3 text-base sm:text-xs font-medium"
                                  />
                                </div>
                                <div className="space-y-1">
                                  <span className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                                    内部标识（英文）
                                  </span>
                                  <input
                                    type="text"
                                    aria-label={`分类 ${cIdx + 1} 内部标识`}
                                    value={privacyMode ? maskAccount(cat.name) : (cat.name || '')}
                                    onChange={(e) => updateCatField(cIdx, 'name', e.target.value)}
                                    placeholder="如：movies"
                                    className="prism-input h-9 px-3 text-base sm:text-xs font-mono"
                                  />
                                </div>
                                <div className="flex items-center gap-1.5">
                                  <button
                                    type="button"
                                    onClick={() => addSubPath(cIdx)}
                                    className="prism-btn-secondary h-9 px-2.5 rounded-xl text-xs whitespace-nowrap"
                                  >
                                    + 子目录
                                  </button>
                                  <button
                                    type="button"
                                    onClick={() => removeCategory(cIdx)}
                                    className="h-9 w-9 rounded-xl inline-flex items-center justify-center cursor-pointer transition-transform active:scale-[0.95]"
                                    style={{
                                      color: 'var(--danger)',
                                      backgroundColor: 'var(--danger-soft)',
                                      border: '1px solid var(--danger-border)',
                                    }}
                                    title="删除分类"
                                    aria-label={`删除分类 ${cat.display_name || cIdx + 1}`}
                                  >
                                    <Trash2 className="w-4 h-4" />
                                  </button>
                                </div>
                              </div>

                              {/* Sub-path rows explicit column header */}
                              {(cat.path_map || []).length > 0 && (
                                <div
                                  className="space-y-2 pl-3"
                                  style={{ borderLeft: '2px solid var(--border-control)' }}
                                >
                                  <div className="hidden sm:grid sm:grid-cols-[144px_minmax(0,1fr)_32px] gap-2 text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                                    <span>子目录名称</span>
                                    <span>115 完整网盘路径（以 / 开头）</span>
                                    <span />
                                  </div>
                                  {(cat.path_map || []).map((pm, pIdx) => (
                                    <div
                                      key={pIdx}
                                      className="grid grid-cols-1 sm:grid-cols-[144px_minmax(0,1fr)_32px] gap-2 items-center"
                                    >
                                      <input
                                        type="text"
                                        aria-label="子目录名称"
                                        value={privacyMode ? maskAccount(pm.name) : (pm.name || '')}
                                        onChange={(e) => updateSubPath(cIdx, pIdx, 'name', e.target.value)}
                                        placeholder="如：外语电影"
                                        className="prism-input h-8 px-2.5 text-base sm:text-xs"
                                      />
                                      <input
                                        type="text"
                                        aria-label="115 完整网盘路径"
                                        value={privacyMode ? maskPath(pm.path) : (pm.path || '')}
                                        onChange={(e) => updateSubPath(cIdx, pIdx, 'path', e.target.value)}
                                        placeholder="/影视/电影/外语电影"
                                        className="prism-input h-8 px-2.5 text-base sm:text-xs font-mono"
                                      />
                                      <button
                                        type="button"
                                        onClick={() => removeSubPath(cIdx, pIdx)}
                                        className="h-8 w-8 rounded-lg inline-flex items-center justify-center cursor-pointer transition-transform active:scale-[0.95]"
                                        style={{ color: 'var(--text-secondary)' }}
                                        title="删除子目录"
                                        aria-label={`删除子目录 ${pm.name || pIdx + 1}`}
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
                      )}
                    </LockedControlGuard>
                  </section>
                </>
              )}
            </div>
          )}

          {/* SECTION 3: 媒体与清理 */}
          {section === 'media' && cfg && (
            <div className="space-y-5 max-w-[740px]">
              {/* Cleanup Policy & Log Level */}
              <section data-setting-id="clean-policy" className="scroll-mt-24 prism-card prism-card-accent rounded-2xl space-y-5">
                <h2 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                  垃圾文件清理与日志级别
                </h2>

                <div className="space-y-4">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div>
                      <div className="text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                        自动清理垃圾小文件
                      </div>
                      <div className="text-xs mt-0.5 leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        离线下载完成后自动清理广告图片、宣传短片与小于体积阈值的杂项文件
                      </div>
                    </div>
                    <SegmentedControl<'on' | 'off'>
                      ariaLabel="自动清理垃圾文件开关"
                      size="sm"
                      value={cfg.clean_policy?.switch === 'off' ? 'off' : 'on'}
                      onChange={(val) =>
                        setCfg({ ...cfg, clean_policy: { ...(cfg.clean_policy || {}), switch: val } })
                      }
                      options={[
                        { value: 'on', label: '开启' },
                        { value: 'off', label: '关闭' },
                      ]}
                    />
                  </div>

                  {/* LockedControlGuard: Threshold locked when clean_policy.switch === 'off' */}
                  <div
                    data-setting-id="clean-less-than"
                    className="scroll-mt-24 pt-4 space-y-2.5"
                    style={{ borderTop: '1px solid var(--border-subtle)' }}
                  >
                    <label htmlFor="cfg-clean-threshold" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                      小于此体积自动删除（clean_policy.less_than）
                    </label>
                    <LockedControlGuard
                      locked={cfg.clean_policy?.switch === 'off'}
                      reason="自动清理垃圾小文件当前已关闭，开启后可调整体积阈值。"
                      actionLabel="开启自动清理"
                      onAction={() =>
                        setCfg({ ...cfg, clean_policy: { ...(cfg.clean_policy || {}), switch: 'on' } })
                      }
                    >
                      <div className="space-y-2">
                        <div className="flex flex-wrap items-center gap-2">
                          <input
                            id="cfg-clean-threshold"
                            type="text"
                            value={cfg.clean_policy?.less_than || '400M'}
                            onChange={(e) =>
                              setCfg({
                                ...cfg,
                                clean_policy: { ...(cfg.clean_policy || {}), less_than: e.target.value },
                              })
                            }
                            placeholder="400M"
                            className="prism-input !w-36 h-9 px-3 text-base sm:text-xs font-mono"
                          />
                          <div className="flex flex-wrap items-center gap-1.5">
                            {CLEAN_PRESETS.map((preset) => {
                              const active = (cfg.clean_policy?.less_than || '').toUpperCase() === preset
                              return (
                                <button
                                  key={preset}
                                  type="button"
                                  onClick={() =>
                                    setCfg({
                                      ...cfg,
                                      clean_policy: { ...(cfg.clean_policy || {}), less_than: preset },
                                    })
                                  }
                                  className="h-8 px-2.5 rounded-lg text-xs font-mono cursor-pointer transition-[background-color,color,transform] duration-150 active:scale-[0.97]"
                                  style={{
                                    backgroundColor: active ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                                    color: active ? 'var(--accent)' : 'var(--text-secondary)',
                                    border: `1px solid ${active ? 'var(--accent-border)' : 'var(--border-control)'}`,
                                  }}
                                >
                                  {preset}
                                </button>
                              )
                            })}
                          </div>
                        </div>
                        <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                          支持格式如 <code>50M</code>、<code>200M</code>、<code>400M</code>、<code>1G</code>。防误删提醒：若经常下载动画单集、音乐或较小剧集，建议设在 <code>50M–150M</code> 避免误删正片。
                        </p>
                      </div>
                    </LockedControlGuard>
                  </div>

                  <div
                    className="pt-4 flex flex-wrap items-center justify-between gap-3"
                    style={{ borderTop: '1px solid var(--border-subtle)' }}
                  >
                    <div>
                      <div className="text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                        运行日志输出级别
                      </div>
                      <div className="text-xs mt-0.5" style={{ color: 'var(--text-secondary)' }}>
                        日常推荐 info；排查接口异常时可临时切至 debug
                      </div>
                    </div>
                    <SegmentedControl<'debug' | 'info' | 'warning' | 'error'>
                      ariaLabel="日志输出级别"
                      size="sm"
                      value={(['debug', 'info', 'warning', 'error'].includes(cfg.log_level || '')
                        ? cfg.log_level
                        : 'info') as 'debug' | 'info' | 'warning' | 'error'}
                      onChange={(val) => setCfg({ ...cfg, log_level: val })}
                      options={[
                        { value: 'debug', label: 'debug' },
                        { value: 'info', label: 'info' },
                        { value: 'warning', label: 'warn' },
                        { value: 'error', label: 'error' },
                      ]}
                    />
                  </div>
                </div>
              </section>

              {/* Debounce & Timeout Parameters with >=12px plain-language guidance */}
              <CollapsiblePanel
                settingId="debounce-params"
                title="消息合并与交互防抖参数"
                summary={`合并间隔 ${cfg.msgs_merge_interval ?? 3000}ms · 面板防抖 ${cfg.panel_refresh_debounce_sec ?? 3}s · 自动确认 ${cfg.file_confirm_auto_timeout_sec ?? 30}s`}
                icon={<SlidersHorizontal className="w-4 h-4" />}
                defaultOpen={false}
              >
                <div className="space-y-4">
                  <div className="grid grid-cols-1 sm:grid-cols-3 gap-3.5">
                    <div className="space-y-1.5">
                      <label htmlFor="cfg-merge-ms" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                        消息合并间隔（毫秒）
                      </label>
                      <input
                        id="cfg-merge-ms"
                        type="number"
                        value={cfg.msgs_merge_interval ?? 3000}
                        onChange={(e) => setCfg({ ...cfg, msgs_merge_interval: Number(e.target.value) })}
                        className="prism-input h-9 px-3 text-base sm:text-xs font-mono tabular-nums"
                      />
                      <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        TG 连续发多条磁力时，在此时间内自动合并为同一任务组提交（默认 3000ms）。
                      </p>
                    </div>
                    <div className="space-y-1.5">
                      <label htmlFor="cfg-debounce-sec" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                        TG 面板防抖间隔（秒）
                      </label>
                      <input
                        id="cfg-debounce-sec"
                        type="number"
                        step="0.5"
                        value={cfg.panel_refresh_debounce_sec ?? 3}
                        onChange={(e) => setCfg({ ...cfg, panel_refresh_debounce_sec: Number(e.target.value) })}
                        className="prism-input h-9 px-3 text-base sm:text-xs font-mono tabular-nums"
                      />
                      <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        编辑 TG 进度消息的最短时间间隔，避免高频刷新触发 Telegram 限速（默认 3s）。
                      </p>
                    </div>
                    <div className="space-y-1.5">
                      <label htmlFor="cfg-confirm-sec" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                        文件确认超时（秒）
                      </label>
                      <input
                        id="cfg-confirm-sec"
                        type="number"
                        value={cfg.file_confirm_auto_timeout_sec ?? 30}
                        onChange={(e) => setCfg({ ...cfg, file_confirm_auto_timeout_sec: Number(e.target.value) })}
                        className="prism-input h-9 px-3 text-base sm:text-xs font-mono tabular-nums"
                      />
                      <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        发送链接文件后等待点选确认的倒计时，超时自动投递；填 <code>0</code> 表示必须手动确认。
                      </p>
                    </div>
                  </div>
                </div>
              </CollapsiblePanel>

              {/* STRM Soft-link Section (create_strm -> locks mount_root & strm_root) */}
              <section data-setting-id="strm-emby" className="scroll-mt-24 prism-card rounded-2xl space-y-5">
                <div className="space-y-3.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <h2 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                        STRM 软链生成
                      </h2>
                      <p className="text-xs mt-0.5 leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        下载完成后自动在本地目录生成 <code>.strm</code> 文件，配合 CloudDrive2 挂载供媒体库秒扫。
                      </p>
                    </div>
                    <ThemedCheckbox
                      checked={Boolean(cfg.create_strm)}
                      disabled={privacyMode}
                      onChange={(next) => setCfg({ ...cfg, create_strm: next })}
                      label="下载完成后生成 .strm"
                    />
                  </div>

                  <LockedControlGuard
                    locked={privacyMode || !Boolean(cfg.create_strm)}
                    reason={
                      privacyMode
                        ? '隐私脱敏模式已开启，STRM 路径已打码并锁定编辑。'
                        : '「下载完成后生成 .strm」未勾选，开启后可配置 CD2 挂载目录与 STRM 输出目录。'
                    }
                    actionLabel={privacyMode ? '关闭隐私模式' : '开启 .strm 生成'}
                    onAction={() => {
                      if (privacyMode) setPrivacyMode(false)
                      else setCfg({ ...cfg, create_strm: true })
                    }}
                  >
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
                      <div className="space-y-1.5">
                        <label htmlFor="cfg-mount-root" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                          CD2 挂载根目录 (mount_root)
                        </label>
                        <input
                          id="cfg-mount-root"
                          type="text"
                          value={privacyMode ? maskPath(cfg.mount_root) : (cfg.mount_root || '')}
                          onChange={(e) => setCfg({ ...cfg, mount_root: e.target.value })}
                          placeholder="/CloudNAS/115"
                          className="prism-input h-9 px-3 text-base sm:text-xs font-mono"
                        />
                      </div>
                      <div className="space-y-1.5">
                        <label htmlFor="cfg-strm-root" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                          STRM 输出根目录 (strm_root)
                        </label>
                        <input
                          id="cfg-strm-root"
                          type="text"
                          value={privacyMode ? maskPath(cfg.strm_root) : (cfg.strm_root || '')}
                          onChange={(e) => setCfg({ ...cfg, strm_root: e.target.value })}
                          placeholder="/strm"
                          className="prism-input h-9 px-3 text-base sm:text-xs font-mono"
                        />
                      </div>
                    </div>
                  </LockedControlGuard>
                </div>

                {/* Emby Media Library Refresh — Independent Subsection (does NOT depend on STRM) */}
                <div
                  className="pt-5 space-y-3.5"
                  style={{ borderTop: '1px solid var(--border-subtle)' }}
                >
                  <div>
                    <h3 className="text-sm font-semibold flex items-center gap-2" style={{ color: 'var(--text-primary)' }}>
                      <Tv className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                      Emby 媒体库刷新通知（独立生效）
                    </h3>
                    <p className="text-xs mt-1 leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                      不依赖上方 STRM 软链开关：只要填写 Emby 服务器地址与 API Key，离线下载完成后即可自动触发 Emby 局部扫库（留空则不推送）。
                    </p>
                  </div>

                  <LockedControlGuard
                    locked={privacyMode}
                    reason="隐私脱敏模式已开启，Emby 服务器地址与 API Key 已打码并锁定编辑。"
                    actionLabel="关闭隐私模式"
                    onAction={() => setPrivacyMode(false)}
                  >
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
                      <div className="space-y-1.5">
                        <label htmlFor="cfg-emby-server" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                          Emby 服务器地址
                        </label>
                        <input
                          id="cfg-emby-server"
                          type="text"
                          value={privacyMode ? maskPath(cfg.emby_server) : (cfg.emby_server || '')}
                          onChange={(e) => setCfg({ ...cfg, emby_server: e.target.value })}
                          placeholder="http://emby:8096"
                          className="prism-input h-9 px-3 text-base sm:text-xs font-mono"
                        />
                      </div>
                      <div className="space-y-1.5">
                        <label htmlFor="cfg-emby-key" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                          Emby API Key
                        </label>
                        <input
                          id="cfg-emby-key"
                          type="text"
                          value={privacyMode ? (cfg.emby_api_key ? '••••••••••••••••' : '') : (cfg.emby_api_key || '')}
                          onChange={(e) => setCfg({ ...cfg, emby_api_key: e.target.value })}
                          placeholder="在 Emby 后台 API 密钥页面生成"
                          className="prism-input h-9 px-3 text-base sm:text-xs font-mono"
                        />
                      </div>
                    </div>
                  </LockedControlGuard>
                </div>
              </section>
            </div>
          )}

          {/* SECTION 4: 配置与实时日志 */}
          {section === 'backup' && (
            <div className="space-y-5">
              {/* Backup Export/Import */}
              <section data-setting-id="config-backup" className="scroll-mt-24 prism-card prism-card-accent rounded-2xl max-w-[740px] space-y-3.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h2 className="text-sm font-semibold flex items-center gap-2" style={{ color: 'var(--text-primary)' }}>
                    <HardDrive className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                    config.yaml 备份导出与导入迁移
                  </h2>
                  <span
                    className="text-xs font-mono px-2.5 py-0.5 rounded-full"
                    style={{
                      backgroundColor: 'var(--accent-soft)',
                      color: 'var(--accent)',
                      border: '1px solid var(--accent-border)',
                    }}
                  >
                    config v{cfg?.config_version ?? 2} · db v{cfg?.db_schema_version ?? 2}
                  </span>
                </div>
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  所有持久配置存于 <code style={{ color: 'var(--text-primary)' }}>{privacyMode ? maskPath(cfg?.data_dir || 'config/') : (cfg?.data_dir || 'config/')}</code>，运行日志位于{' '}
                  <code style={{ color: 'var(--text-primary)' }}>{privacyMode ? maskPath(cfg?.log_file || 'tmp/115bot.log') : (cfg?.log_file || 'tmp/115bot.log')}</code>。
                  导出文件含完整凭据与 Schema 版本号，适合跨版本与换机迁移。
                </p>

                <LockedControlGuard
                  locked={privacyMode}
                  reason="隐私脱敏模式已开启，已锁定导出明文配置文件（避免录屏/协助泄露凭据）。"
                  actionLabel="关闭隐私模式"
                  onAction={() => setPrivacyMode(false)}
                >
                  <div className="flex flex-wrap items-center gap-2.5 pt-1">
                    <a
                      href="/api/v1/config/export"
                      className="prism-btn-primary h-9 px-4 rounded-xl text-xs inline-flex items-center gap-1.5"
                    >
                      <Download className="w-3.5 h-3.5" />
                      导出 config.yaml
                    </a>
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
                      className="prism-btn-secondary h-9 px-4 rounded-xl text-xs inline-flex items-center gap-1.5"
                    >
                      <Upload className="w-3.5 h-3.5" />
                      导入 config.yaml 并热生效
                    </button>
                  </div>
                </LockedControlGuard>
              </section>

              {/* REST API Key */}
              <section data-setting-id="api-key" className="scroll-mt-24 prism-card rounded-2xl max-w-[740px] space-y-3.5">
                <div className="flex items-center justify-between gap-2">
                  <h2 className="text-sm font-semibold flex items-center gap-2" style={{ color: 'var(--text-primary)' }}>
                    <Key className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                    REST API 密钥
                  </h2>
                  {docsEnabled && (
                    <a
                      href="/docs"
                      target="_blank"
                      rel="noreferrer"
                      className="text-xs font-medium inline-flex items-center gap-1 hover:underline"
                      style={{ color: 'var(--accent)' }}
                    >
                      Swagger /docs
                      <ExternalLink className="w-3.5 h-3.5" />
                    </a>
                  )}
                </div>

                <LockedControlGuard
                  locked={privacyMode}
                  reason="隐私脱敏模式已开启，已禁止查看明文与复制 REST API 密钥。"
                  actionLabel="关闭隐私模式"
                  onAction={() => setPrivacyMode(false)}
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <div
                      className="flex-1 min-w-[200px] h-9 px-3 rounded-xl font-mono text-xs flex items-center truncate"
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
                      onClick={() => setShowKey((v) => !v)}
                      className="prism-btn-secondary h-9 w-9 rounded-xl inline-flex items-center justify-center"
                      title={showKey ? '隐藏密钥' : '显示密钥'}
                      aria-label={showKey ? '隐藏 API 密钥' : '显示 API 密钥'}
                    >
                      {showKey ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
                    </button>
                    <button
                      type="button"
                      disabled={!settings?.api_key}
                      onClick={() => void handleCopyApiKey()}
                      className="prism-btn-secondary h-9 min-w-[84px] px-3 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                    >
                      {copiedKey ? (
                        <>
                          <Check className="w-3.5 h-3.5" style={{ color: 'var(--success)' }} />
                          <span>已复制</span>
                        </>
                      ) : (
                        <>
                          <Copy className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                          <span>复制</span>
                        </>
                      )}
                    </button>
                    <button
                      type="button"
                      onClick={() => setConfirmRotateKey(true)}
                      className="h-9 px-3 rounded-xl text-xs font-medium cursor-pointer transition-transform active:scale-[0.97]"
                      style={{
                        backgroundColor: 'var(--danger-soft)',
                        color: 'var(--danger)',
                        border: '1px solid var(--danger-border)',
                      }}
                    >
                      重新生成
                    </button>
                  </div>
                </LockedControlGuard>
              </section>

              {/* Collapsible API curl snippet */}
              <div className="max-w-[740px]">
                <CollapsiblePanel
                  title="REST API 调用示例（curl）"
                  summary="查看 POST /api/v1/downloads/submit 外部接入代码模板"
                  icon={<Code2 className="w-4 h-4" />}
                  defaultOpen={false}
                >
                  <pre
                    className="text-xs font-mono rounded-xl p-3.5 overflow-x-auto leading-relaxed"
                    style={{
                      backgroundColor: '#0C0E12',
                      color: '#E4E4E7',
                      border: '1px solid var(--border-subtle)',
                    }}
                  >
{`curl -X POST "${privacyMode ? maskPath(origin) : origin}/api/v1/downloads/submit" \\
  -H "X-API-Key: ${!privacyMode && showKey ? settings?.api_key || 'demo_token_placeholder' : '<YOUR_API_KEY>'}" \\
  -H "Content-Type: application/json" \\
  -d '{"links":["magnet:?xt=urn:btih:..."],"notify_tg":true}'`}
                  </pre>
                </CollapsiblePanel>
              </div>

              {/* Change Password with explicit labels & inline validation */}
              <form
                data-setting-id="change-password"
                onSubmit={handleChangePwd}
                className="scroll-mt-24 prism-card rounded-2xl max-w-[740px] space-y-4"
              >
                <div>
                  <h2 className="text-sm font-semibold flex items-center gap-2" style={{ color: 'var(--text-primary)' }}>
                    <Shield className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                    修改 Web 登录账号与密码
                  </h2>
                  <p className="text-xs mt-1" style={{ color: 'var(--text-secondary)' }}>
                    保存后将立即加密写入 <code>config.yaml</code>，下次登录生效。
                  </p>
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                  <div className="space-y-1.5">
                    <label htmlFor="pwd-username" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                      管理员用户名
                    </label>
                    <input
                      id="pwd-username"
                      type="text"
                      value={privacyMode ? maskAccount(newUser) : newUser}
                      readOnly={privacyMode}
                      onChange={(e) => {
                        if (!privacyMode) {
                          setNewUser(e.target.value)
                          setPwdErrors((p) => ({ ...p, newUser: undefined }))
                        }
                      }}
                      placeholder="admin"
                      className="prism-input h-10 px-3 text-base sm:text-xs"
                    />
                    {pwdErrors.newUser && (
                      <p role="alert" className="text-xs" style={{ color: 'var(--danger)' }}>
                        {pwdErrors.newUser}
                      </p>
                    )}
                  </div>

                  <div className="space-y-1.5">
                    <label htmlFor="pwd-current" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                      当前登录密码
                    </label>
                    <input
                      id="pwd-current"
                      type="password"
                      autoComplete="current-password"
                      value={curPwd}
                      onChange={(e) => {
                        setCurPwd(e.target.value)
                        setPwdErrors((p) => ({ ...p, curPwd: undefined }))
                      }}
                      placeholder="输入当前密码"
                      className="prism-input h-10 px-3 text-base sm:text-xs"
                    />
                    {pwdErrors.curPwd && (
                      <p role="alert" className="text-xs" style={{ color: 'var(--danger)' }}>
                        {pwdErrors.curPwd}
                      </p>
                    )}
                  </div>

                  <div className="space-y-1.5">
                    <label htmlFor="pwd-new" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                      新密码（至少 6 位）
                    </label>
                    <input
                      id="pwd-new"
                      type="password"
                      autoComplete="new-password"
                      value={newPwd}
                      onChange={(e) => {
                        setNewPwd(e.target.value)
                        setPwdErrors((p) => ({ ...p, newPwd: undefined }))
                      }}
                      placeholder="输入 6 位以上新密码"
                      className="prism-input h-10 px-3 text-base sm:text-xs"
                    />
                    {pwdErrors.newPwd && (
                      <p role="alert" className="text-xs" style={{ color: 'var(--danger)' }}>
                        {pwdErrors.newPwd}
                      </p>
                    )}
                  </div>
                </div>

                <button
                  type="submit"
                  disabled={changingPwd}
                  className="prism-btn-secondary h-9 min-w-[128px] px-4 rounded-xl text-xs font-semibold inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
                >
                  {changingPwd && <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin" />}
                  <span>{changingPwd ? '更新中…' : '更新登录凭据'}</span>
                </button>
              </form>

              {/* Wide Live Monospace SSE Log Terminal (up to 1160px) */}
              <section
                data-setting-id="live-logs"
                className="scroll-mt-24 rounded-2xl p-4 sm:p-5 space-y-3"
                style={{
                  backgroundColor: '#0B0D11',
                  border: '1px solid var(--border-control)',
                }}
              >
                <div className="flex flex-wrap items-center justify-between gap-2.5">
                  <div className="flex flex-wrap items-center gap-2 text-xs font-semibold" style={{ color: '#F4F4F5' }}>
                    <Terminal className="w-4 h-4" style={{ color: '#10B981' }} />
                    <span>实时运行日志（tmp/115bot.log）</span>

                    {logSseState === 'connected' ? (
                      <span
                        className="inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full"
                        style={{
                          backgroundColor: 'rgba(16, 185, 129, 0.16)',
                          color: '#34D399',
                          border: '1px solid rgba(16, 185, 129, 0.35)',
                        }}
                      >
                        <Radio className="w-3 h-3" />
                        已连接
                      </span>
                    ) : logSseState === 'disconnected' ? (
                      <span className="inline-flex items-center gap-1.5">
                        <span
                          className="inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full"
                          style={{
                            backgroundColor: 'rgba(244, 63, 94, 0.18)',
                            color: '#FB7185',
                            border: '1px solid rgba(244, 63, 94, 0.38)',
                          }}
                        >
                          <WifiOff className="w-3 h-3" />
                          已断开
                        </span>
                        <button
                          type="button"
                          onClick={() => setLogReconnectNonce((n) => n + 1)}
                          className="h-6 px-2 rounded-md text-xs font-medium inline-flex items-center gap-1 cursor-pointer active:scale-[0.97]"
                          style={{
                            backgroundColor: '#1E2128',
                            color: '#F4F4F5',
                            border: '1px solid rgba(255,255,255,0.2)',
                          }}
                        >
                          <RefreshCw className="w-3 h-3" />
                          重连
                        </button>
                      </span>
                    ) : (
                      <span
                        className="inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full"
                        style={{
                          backgroundColor: 'rgba(245, 158, 11, 0.18)',
                          color: '#FBBF24',
                          border: '1px solid rgba(245, 158, 11, 0.35)',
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

                  <div className="flex flex-wrap items-center gap-3">
                    <ThemedCheckbox
                      checked={autoScroll}
                      onChange={setAutoScroll}
                      label={<span style={{ color: '#D4D4D8' }}>自动滚底</span>}
                    />
                    {privacyMode ? (
                      <button
                        type="button"
                        onClick={() => setPrivacyMode(false)}
                        className="px-2.5 py-1 rounded-lg text-xs inline-flex items-center gap-1 cursor-pointer"
                        style={{
                          backgroundColor: 'rgba(245, 158, 11, 0.16)',
                          color: '#FBBF24',
                          border: '1px solid rgba(251, 191, 36, 0.35)',
                        }}
                      >
                        关闭隐私模式以下载日志
                      </button>
                    ) : (
                      <a
                        href="/api/v1/logs/download"
                        className="px-2.5 py-1 rounded-lg text-xs inline-flex items-center gap-1"
                        style={{
                          backgroundColor: '#18181C',
                          color: '#E4E4E7',
                          border: '1px solid rgba(255,255,255,0.16)',
                        }}
                      >
                        <Download className="w-3 h-3" />
                        下载日志
                      </a>
                    )}
                  </div>
                </div>

                {/* Compact Practical Log Terminal Toolbar */}
                <div
                  className="rounded-xl px-2.5 py-2 flex flex-wrap items-center gap-2"
                  style={{
                    backgroundColor: '#12151C',
                    border: '1px solid rgba(255, 255, 255, 0.14)',
                  }}
                >
                  {/* Level Filter Pills with Live Tabular Match Counts (>=12px) */}
                  <div
                    role="radiogroup"
                    aria-label="日志级别筛选"
                    className="flex flex-wrap items-center gap-1.5"
                  >
                    {LOG_LEVEL_OPTIONS.map((opt, idx) => {
                      const active = logLevelFilter === opt.value
                      const count = logLevelCounts[opt.value]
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
                          onClick={() => setLogLevelFilter(opt.value)}
                          className="prism-terminal-btn h-8 px-2.5 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-[background-color,border-color,color,transform] duration-150 active:scale-[0.97]"
                          style={getLogLevelPillStyle(opt.value, active)}
                        >
                          <span>{opt.label}</span>
                          <span
                            className="font-mono text-xs tabular-nums px-1.5 rounded-md"
                            style={{
                              backgroundColor: active
                                ? 'rgba(0, 0, 0, 0.28)'
                                : 'rgba(255, 255, 255, 0.08)',
                              color: active ? 'inherit' : '#CBD5E1',
                            }}
                          >
                            {count}
                          </span>
                        </button>
                      )
                    })}
                  </div>

                  {/* 150ms Debounced Keyword Filter with One-Click Clear */}
                  <div className="relative flex-1 min-w-[180px] sm:min-w-[200px]">
                    <Search
                      className="w-3.5 h-3.5 absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none"
                      style={{ color: '#94A3B8' }}
                      aria-hidden="true"
                    />
                    <input
                      ref={logSearchInputRef}
                      type="text"
                      value={logKeyword}
                      onChange={(e) => setLogKeyword(e.target.value)}
                      onCompositionStart={() => setLogKeywordComposing(true)}
                      onCompositionEnd={(e) => {
                        setLogKeywordComposing(false)
                        setLogKeyword(e.currentTarget.value)
                      }}
                      onKeyDown={(e) => {
                        if (e.key === 'Escape' && logKeyword) {
                          e.preventDefault()
                          e.stopPropagation()
                          handleClearLogKeyword()
                        }
                      }}
                      placeholder={
                        privacyMode
                          ? '隐私模式：仅检索脱敏后时间/级别…'
                          : '关键词过滤（150ms 防抖）…'
                      }
                      aria-label="按关键词过滤实时日志"
                      className="prism-terminal-input w-full h-8 pl-8 pr-8 rounded-lg text-base sm:text-xs font-mono transition-[border-color] duration-150"
                      style={{
                        backgroundColor: '#0A0C10',
                        color: '#F4F4F5',
                        border: '1px solid rgba(255, 255, 255, 0.22)',
                      }}
                    />
                    {logKeyword.length > 0 && (
                      <button
                        type="button"
                        onClick={handleClearLogKeyword}
                        aria-label="清空关键词过滤"
                        title="清空关键词"
                        className="absolute right-1.5 top-1/2 -translate-y-1/2 w-6 h-6 rounded-md inline-flex items-center justify-center cursor-pointer transition-transform active:scale-[0.95]"
                        style={{
                          color: '#CBD5E1',
                          backgroundColor: 'rgba(255, 255, 255, 0.08)',
                        }}
                      >
                        <X className="w-3.5 h-3.5" />
                      </button>
                    )}
                  </div>

                  {/* Pause/Resume & Clear View Controls */}
                  <div className="flex flex-wrap items-center gap-1.5 shrink-0 ml-auto">
                    {logPaused && (
                      <span
                        aria-live="polite"
                        className="inline-flex items-center gap-1.5 h-8 px-2.5 rounded-lg text-xs font-medium tabular-nums whitespace-nowrap"
                        style={{
                          backgroundColor: 'rgba(245, 158, 11, 0.16)',
                          color: '#FDE68A',
                          border: '1px solid rgba(251, 191, 36, 0.42)',
                        }}
                      >
                        <span
                          className="w-1.5 h-1.5 rounded-full shrink-0"
                          style={{ backgroundColor: '#FBBF24' }}
                        />
                        已暂停 · 新到 {pausedLogCount} 条
                      </span>
                    )}

                    <button
                      type="button"
                      aria-pressed={logPaused}
                      onClick={handleToggleLogPause}
                      className="prism-terminal-btn h-8 px-2.5 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-[background-color,border-color,color,transform] duration-150 active:scale-[0.97]"
                      style={
                        logPaused
                          ? {
                              backgroundColor: 'rgba(245, 158, 11, 0.22)',
                              color: '#FDE68A',
                              border: '1px solid rgba(251, 191, 36, 0.52)',
                            }
                          : {
                              backgroundColor: '#181B24',
                              color: '#E4E4E7',
                              border: '1px solid rgba(255, 255, 255, 0.20)',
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
                          <Pause className="w-3.5 h-3.5 shrink-0" style={{ color: '#22D3EE' }} />
                          <span>暂停显示</span>
                        </>
                      )}
                    </button>

                    <button
                      type="button"
                      disabled={logLines.length === 0}
                      onClick={handleClearLogView}
                      title="仅清空前端终端当前显示数组，不删除服务器日志"
                      className="prism-terminal-btn h-8 px-2.5 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-[background-color,border-color,color,transform] duration-150 active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed"
                      style={{
                        backgroundColor: '#181B24',
                        color: '#E4E4E7',
                        border: '1px solid rgba(255, 255, 255, 0.20)',
                      }}
                    >
                      <Eraser className="w-3.5 h-3.5 shrink-0" style={{ color: '#A1A1AA' }} />
                      <span>清空视图</span>
                    </button>
                  </div>
                </div>

                <div
                  ref={logBoxRef}
                  className="prism-log-viewport h-80 overflow-y-auto font-mono text-xs leading-relaxed rounded-xl p-3.5 space-y-0.5"
                  style={{
                    backgroundColor: '#07080B',
                    color: '#D4D4D8',
                    border: '1px solid rgba(255,255,255,0.08)',
                  }}
                >
                  {logLines.length === 0 ? (
                    <div className="space-y-1" style={{ color: '#94A3B8' }}>
                      <div>等待日志流输出…</div>
                      {logPaused && pausedLogCount > 0 && (
                        <div className="tabular-nums" style={{ color: '#FCD34D' }}>
                          当前已暂停显示，缓冲队列暂存 {pausedLogCount} 条新日志，点击「恢复滚动」立即合并展示。
                        </div>
                      )}
                    </div>
                  ) : filteredLogEntries.length === 0 ? (
                    <div className="flex flex-wrap items-center justify-between gap-2 py-2">
                      <span style={{ color: '#94A3B8' }}>
                        当前筛选条件下暂无匹配日志
                        {privacyMode && debouncedLogKeyword.trim()
                          ? '（隐私模式下仅匹配脱敏后文本，不暴露原始明文）'
                          : ''}
                      </span>
                      <button
                        type="button"
                        onClick={handleResetLogFilters}
                        className="prism-terminal-btn h-7 px-2.5 rounded-lg text-xs font-medium cursor-pointer transition-[background-color,border-color,transform] duration-150 active:scale-[0.97]"
                        style={{
                          backgroundColor: '#181B24',
                          color: '#67E8F9',
                          border: '1px solid rgba(34, 211, 238, 0.40)',
                        }}
                      >
                        重置筛选
                      </button>
                    </div>
                  ) : (
                    filteredLogEntries.map((entry) => (
                      <div
                        key={entry.id}
                        className="break-all"
                        style={{
                          color:
                            entry.level === 'ERROR'
                              ? '#FB7185'
                              : entry.level === 'WARN'
                              ? '#FBBF24'
                              : entry.level === 'INFO'
                              ? '#E4E4E7'
                              : '#A1A1AA',
                        }}
                      >
                        {entry.display}
                      </div>
                    ))
                  )}
                </div>
              </section>
            </div>
          )}

          {/* Sticky Solid Unsaved Changes Save Bar (core / media sections) */}
          {canSaveSection && isDirty && (
            <div
              role="region"
              aria-label="未保存的配置更改操作栏"
              className="sticky bottom-[var(--prism-mobile-sticky-bottom)] md:bottom-3 z-25 max-w-[740px] rounded-2xl px-4 py-3 flex flex-wrap items-center justify-between gap-3"
              style={{
                backgroundColor: 'var(--bg-elevated)',
                border: '1px solid var(--accent-border)',
                boxShadow: 'var(--dock-shadow)',
              }}
            >
              <div className="flex items-center gap-2 text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                <span
                  className="w-2 h-2 rounded-full shrink-0"
                  style={{ backgroundColor: 'var(--warning)' }}
                />
                <span>检测到尚未保存的配置更改</span>
              </div>
              <div className="flex items-center gap-2 ml-auto">
                <button
                  type="button"
                  disabled={savingCfg}
                  onClick={discardChanges}
                  className="prism-btn-secondary h-9 px-3.5 rounded-xl text-xs inline-flex items-center gap-1.5 disabled:opacity-50"
                >
                  <Undo2 className="w-3.5 h-3.5" />
                  放弃更改
                </button>
                <button
                  type="button"
                  disabled={savingCfg}
                  onClick={() => void saveConfigForm()}
                  className="prism-btn-primary h-9 min-w-[128px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-60"
                >
                  {savingCfg ? (
                    <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin" />
                  ) : (
                    <Save className="w-3.5 h-3.5" />
                  )}
                  <span>{savingCfg ? '保存中…' : '保存全部配置'}</span>
                </button>
              </div>
            </div>
          )}
        </>
      )}

      {/* Structured DangerConfirmModals */}
      <DangerConfirmModal
        open={confirmSaveAndRestartTg}
        title="保存 Telegram 配置并热重启"
        description="检测到您修改了 Telegram 机器人开关、Bot Token 或允许用户列表但尚未保存。热重启需要基于最新已保存配置启动。"
        confirmLabel="保存并热重启"
        loadingLabel="正在保存并重启…"
        tone="info"
        loading={savingCfg || restartingTg}
        onConfirm={handleSaveAndRestartTg}
        onCancel={() => setConfirmSaveAndRestartTg(false)}
      />

      <DangerConfirmModal
        open={Boolean(pendingImportFile)}
        title="导入并覆盖全部系统配置"
        description="上传的 config.yaml 将经服务端校验迁移并覆盖当前全部配置，旧配置会自动备份到 tmp/config.yaml.bak。"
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
        description="重新生成后，旧的 X-API-Key 将立即失效，所有依赖旧密钥的自动化脚本或外部服务需同步更新。"
        confirmLabel="确认重置 API Key"
        tone="danger"
        loading={rotatingKey}
        onConfirm={executeRotateKey}
        onCancel={() => setConfirmRotateKey(false)}
      />
    </motion.div>
  )
}
