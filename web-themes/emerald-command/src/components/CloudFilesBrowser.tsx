import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertTriangle,
  CheckCircle2,
  ChevronRight,
  Clock,
  FileArchive,
  FileText,
  Folder,
  FolderOpen,
  Loader2,
  QrCode,
  RefreshCw,
  Search,
  Settings,
  X,
} from 'lucide-react'
import { toast } from 'sonner'
import {
  api,
  type CloudExtractConfigPayload,
  type CloudExtractTaskState,
  type CloudFileItem,
  type CloudFilesResponse,
} from '@shared/api/client'
import { ThemedCheckbox } from '@shared/components/ThemedCheckbox'
import type { RouteTab, SettingsSection } from '@shared/hooks/useUrlRouter'
import {
  getPrivacySafeErrorMessage,
  getSafeFileExtLabel,
  maskLink,
  maskPath,
  maskResourceName,
  toastPrivacyError,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { CloudExtractDrawer } from './CloudExtractDrawer'

const MANUAL_COOLDOWN_SEC = 5
const PAGE_LIMIT = 100

interface BreadcrumbNode {
  cid: string
  name: string
}

export interface CloudFilesBrowserProps {
  onNavigate?: (tab: RouteTab, section?: SettingsSection) => void
  onTriggerQr?: () => void
  onOpenExtractSettings: () => void
}

function formatClockNow(): string {
  const now = new Date()
  const hh = String(now.getHours()).padStart(2, '0')
  const mm = String(now.getMinutes()).padStart(2, '0')
  const ss = String(now.getSeconds()).padStart(2, '0')
  return `${hh}:${mm}:${ss}`
}

function readInitialCidFromUrl(): string {
  if (typeof window === 'undefined') return '0'
  try {
    const cid = new URLSearchParams(window.location.search).get('cid')
    return cid && cid.trim() ? cid.trim() : '0'
  } catch {
    return '0'
  }
}

function syncCidToUrl(cid: string) {
  if (typeof window === 'undefined') return
  try {
    const url = new URL(window.location.href)
    if (url.searchParams.get('tab') !== 'cloud' || url.searchParams.get('view') !== 'files') {
      return
    }
    if (!cid || cid === '0') {
      url.searchParams.delete('cid')
    } else {
      url.searchParams.set('cid', cid)
    }
    const nextHref = url.toString()
    if (nextHref !== window.location.href) {
      window.history.replaceState(window.history.state, '', nextHref)
    }
  } catch {}
}

function CloudFilesSkeleton() {
  return (
    <div className="p-4 space-y-2.5" aria-busy="true" aria-label="正在加载 115 网盘文件列表">
      {[1, 2, 3, 4, 5].map((n) => (
        <div
          key={n}
          className="h-12 rounded-lg animate-pulse"
          style={{ backgroundColor: 'var(--bg-subtle)' }}
        />
      ))}
    </div>
  )
}

function getFileStatusBadge(
  item: CloudFileItem,
  privacyMode: boolean,
): {
  label: string
  bg: string
  fg: string
  border: string
  rowClass: string
} {
  if (item.is_dir) {
    return {
      label: '文件夹',
      bg: 'var(--bg-subtle)',
      fg: 'var(--text-secondary)',
      border: 'var(--border-subtle)',
      rowClass: '',
    }
  }
  if (item.extractable) {
    const safeExt = getSafeFileExtLabel(item.name, item.ext, privacyMode)
    const extUpper = safeExt === '文件' ? 'ARCHIVE' : safeExt
    return {
      label: `${extUpper} · 支持云解压`,
      bg: 'var(--info-soft)',
      fg: 'var(--info)',
      border: 'var(--info-border)',
      rowClass: '',
    }
  }
  if (item.is_split_archive) {
    return {
      label: '不支持分卷',
      bg: 'var(--warning-soft)',
      fg: 'var(--warning)',
      border: 'var(--warning-border)',
      rowClass: 'em-row-warning',
    }
  }
  if (item.is_archive) {
    return {
      label: '不支持云解压',
      bg: 'var(--warning-soft)',
      fg: 'var(--warning)',
      border: 'var(--warning-border)',
      rowClass: 'em-row-warning',
    }
  }
  const extUpper = getSafeFileExtLabel(item.name, item.ext, privacyMode)
  return {
    label: extUpper,
    bg: 'var(--bg-subtle)',
    fg: 'var(--text-secondary)',
    border: 'var(--border-subtle)',
    rowClass: '',
  }
}

export function CloudFilesBrowser({
  onNavigate,
  onTriggerQr,
  onOpenExtractSettings,
}: CloudFilesBrowserProps) {
  const { privacyMode } = usePrivacyMode()

  const [cid, setCid] = useState<string>(() => readInitialCidFromUrl())
  const [breadcrumbs, setBreadcrumbs] = useState<BreadcrumbNode[]>([{ cid: '0', name: '根目录' }])
  const [onlyArchives, setOnlyArchives] = useState(false)

  const [filesData, setFilesData] = useState<CloudFilesResponse | null>(null)
  const [items, setItems] = useState<CloudFileItem[]>([])
  const [loading, setLoading] = useState(true)
  const [loadingMore, setLoadingMore] = useState(false)
  const [pendingNavLabel, setPendingNavLabel] = useState<string | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [updatedTime, setUpdatedTime] = useState<string>('')

  // 5-second manual refresh cooldown
  const cooldownUntilRef = useRef<number>(0)
  const [cooldownLeft, setCooldownLeft] = useState(0)

  // Request sequence guard prevents stale folder responses overwriting newer navigation
  const reqSeqRef = useRef(0)

  // 200ms debounced local search with Chinese IME isComposing protection
  const [searchInput, setSearchInput] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')
  const isComposingRef = useRef(false)
  const searchTimerRef = useRef<number | null>(null)

  // Cookie channel config + active extract task banner
  const [extractConfig, setExtractConfig] = useState<CloudExtractConfigPayload | null>(null)
  const [activeTask, setActiveTask] = useState<CloudExtractTaskState | null>(null)

  // Single-layer Extract Drawer state
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [drawerArchive, setDrawerArchive] = useState<CloudFileItem | null>(null)
  const [drawerResumeTask, setDrawerResumeTask] = useState<CloudExtractTaskState | null>(null)

  const activePollGenRef = useRef(0)
  const activePollTimerRef = useRef<number | null>(null)

  const stopActivePoll = useCallback(() => {
    activePollGenRef.current += 1
    if (activePollTimerRef.current !== null) {
      window.clearTimeout(activePollTimerRef.current)
      activePollTimerRef.current = null
    }
  }, [])

  useEffect(() => {
    return () => {
      stopActivePoll()
      if (searchTimerRef.current !== null) {
        window.clearTimeout(searchTimerRef.current)
      }
    }
  }, [stopActivePoll])

  const scheduleSearchFilter = useCallback((val: string) => {
    if (searchTimerRef.current !== null) {
      window.clearTimeout(searchTimerRef.current)
    }
    searchTimerRef.current = window.setTimeout(() => {
      searchTimerRef.current = null
      setDebouncedQuery(val.trim().toLowerCase())
    }, 200)
  }, [])

  // Immediately clear search input & debounced query on entering privacy mode (anti-side-channel)
  useEffect(() => {
    if (privacyMode) {
      if (searchTimerRef.current !== null) {
        window.clearTimeout(searchTimerRef.current)
        searchTimerRef.current = null
      }
      setSearchInput('')
      setDebouncedQuery('')
    }
  }, [privacyMode])

  // Cooldown ticker
  useEffect(() => {
    if (cooldownLeft <= 0) return
    const timer = window.setInterval(() => {
      const left =
        cooldownUntilRef.current > Date.now()
          ? Math.ceil((cooldownUntilRef.current - Date.now()) / 1000)
          : 0
      setCooldownLeft(left)
    }, 300)
    return () => window.clearInterval(timer)
  }, [cooldownLeft])

  const loadFiles = useCallback(
    async (
      targetCid: string,
      filterArchives: boolean,
      appendOffset = 0,
      commitBreadcrumbs?: BreadcrumbNode[],
      targetNavLabel?: string,
    ) => {
      const seq = ++reqSeqRef.current
      if (appendOffset > 0) {
        setLoadingMore(true)
      } else {
        setLoading(true)
        setPendingNavLabel(targetNavLabel || null)
        setLoadError(null)
      }

      try {
        const res = await api.listCloudFiles({
          cid: targetCid,
          only_archives: filterArchives,
          keep_dirs: true,
          limit: PAGE_LIMIT,
          offset: appendOffset,
        })
        if (seq !== reqSeqRef.current) return

        setFilesData(res)
        setUpdatedTime(formatClockNow())
        if (appendOffset > 0) {
          setItems((prev) => {
            const seen = new Set(prev.map((x) => x.file_id || x.name))
            const merged = [...prev]
            for (const it of res.items || []) {
              const key = it.file_id || it.name
              if (!seen.has(key)) merged.push(it)
            }
            return merged
          })
        } else {
          // Atomically update cid, breadcrumbs, URL and file items ONLY after API succeeds
          setCid(targetCid)
          if (commitBreadcrumbs) {
            // P2-03: Cancel any pending search debounce timer before clearing search on folder switch
            if (searchTimerRef.current !== null) {
              window.clearTimeout(searchTimerRef.current)
              searchTimerRef.current = null
            }
            setBreadcrumbs(commitBreadcrumbs)
            setSearchInput('')
            setDebouncedQuery('')
          } else if (targetCid !== '0') {
            setBreadcrumbs((prev) => {
              if (prev.some((b) => b.cid === targetCid)) return prev
              const segLabel = (res.path || `目录 ${targetCid}`).replace(/^\/+/, '')
              return [{ cid: '0', name: '根目录' }, { cid: targetCid, name: segLabel }]
            })
          }
          setItems(res.items || [])
          syncCidToUrl(targetCid)
        }
      } catch (err: any) {
        if (seq !== reqSeqRef.current) return
        const msg = err?.message || '获取 115 网盘文件列表失败'
        setLoadError(msg)
        toastPrivacyError(err, '获取 115 网盘文件列表失败')
      } finally {
        if (seq === reqSeqRef.current) {
          setLoading(false)
          setLoadingMore(false)
          setPendingNavLabel(null)
        }
      }
    },
    [],
  )

  const loadMeta = useCallback(async (refreshActive = false) => {
    const [cfgRes, actRes] = await Promise.allSettled([
      api.getCloudExtractConfig(),
      api.getActiveCloudExtract(refreshActive),
    ])
    if (cfgRes.status === 'fulfilled') {
      setExtractConfig(cfgRes.value)
    }
    if (actRes.status === 'fulfilled') {
      const task = actRes.value.has_active ? actRes.value.task || null : null
      setActiveTask(task)
    }
  }, [])

  // Initial load (official OpenAPI + Cookie config + active extract task)
  useEffect(() => {
    void loadFiles(cid, onlyArchives, 0)
    void loadMeta(false)
  }, [])

  // Light recursive polling of active task ONLY when running AND drawer is closed AND tab visible
  useEffect(() => {
    stopActivePoll()
    if (!activeTask || (activeTask.status !== 'pending' && activeTask.status !== 'running') || drawerOpen) {
      return
    }
    const gen = activePollGenRef.current

    const tick = async () => {
      if (gen !== activePollGenRef.current) return
      if (typeof document !== 'undefined' && document.visibilityState !== 'visible') {
        activePollTimerRef.current = window.setTimeout(() => void tick(), 4000)
        return
      }
      try {
        const res = await api.getActiveCloudExtract(true)
        if (gen !== activePollGenRef.current) return
        if (res.has_active && res.task) {
          setActiveTask(res.task)
          activePollTimerRef.current = window.setTimeout(() => void tick(), 3000)
        } else {
          if (res.task?.status === 'completed') {
            toast.success('115 云端在线解压已完成（原压缩包完整保留）')
          } else if (res.task?.status === 'failed') {
            toastPrivacyError(
              res.task.message ? new Error(res.task.message) : null,
              '115 云端在线解压失败',
            )
          }
          setActiveTask(null)
        }
      } catch {
        if (gen !== activePollGenRef.current) return
        activePollTimerRef.current = window.setTimeout(() => void tick(), 5000)
      }
    }

    activePollTimerRef.current = window.setTimeout(() => void tick(), 3000)
    return () => stopActivePoll()
  }, [activeTask?.extract_id, activeTask?.status, drawerOpen, stopActivePoll])

  const handleManualRefresh = () => {
    if (loading || cooldownLeft > 0) return
    cooldownUntilRef.current = Date.now() + MANUAL_COOLDOWN_SEC * 1000
    setCooldownLeft(MANUAL_COOLDOWN_SEC)
    void loadFiles(cid, onlyArchives, 0)
    void loadMeta(true)
  }

  const handleToggleOnlyArchives = (next: boolean) => {
    setOnlyArchives(next)
    void loadFiles(cid, next, 0)
  }

  const handleEnterFolder = (folder: CloudFileItem) => {
    if (loading || !folder.is_dir || !folder.file_id) return
    const existingIdx = breadcrumbs.findIndex((b) => b.cid === folder.file_id)
    const nextBreadcrumbs =
      existingIdx >= 0
        ? breadcrumbs.slice(0, existingIdx + 1)
        : [...breadcrumbs, { cid: folder.file_id, name: folder.name }]
    void loadFiles(folder.file_id, onlyArchives, 0, nextBreadcrumbs, folder.name)
  }

  const handleClickBreadcrumb = (idx: number) => {
    const target = breadcrumbs[idx]
    if (loading || !target || target.cid === cid) return
    const nextBreadcrumbs = breadcrumbs.slice(0, idx + 1)
    void loadFiles(target.cid, onlyArchives, 0, nextBreadcrumbs, target.name)
  }

  const currentCloudPath = useMemo(() => {
    if (breadcrumbs.length <= 1) return '/'
    return (
      '/' +
      breadcrumbs
        .slice(1)
        .map((b) => b.name.replace(/^\/+|\/+$/g, ''))
        .filter(Boolean)
        .join('/')
    )
  }, [breadcrumbs])

  const visibleItems = useMemo(() => {
    if (!debouncedQuery) return items
    return items.filter((item) => {
      if (privacyMode) {
        // P1-X01B: Under privacy mode, search ONLY matches masked display name + privacy-safe ext badge (never raw name, raw ext, or pick_code)
        const maskedName = maskResourceName(item.name)
        const safeExt = getSafeFileExtLabel(item.name, item.ext, true)
        return `${maskedName} ${safeExt}`.toLowerCase().includes(debouncedQuery)
      }
      const hay = `${item.name} ${item.ext} ${item.pick_code}`.toLowerCase()
      return hay.includes(debouncedQuery)
    })
  }, [items, debouncedQuery, privacyMode])

  const cookieReady = Boolean(
    extractConfig?.enabled &&
      extractConfig.cookie.configured &&
      extractConfig.cookie.last_verified_ok !== false,
  )

  const cookiePillMeta = useMemo(() => {
    if (!extractConfig) {
      return {
        label: 'Cookie 通道检测中…',
        ready: false,
        bg: 'var(--bg-subtle)',
        fg: 'var(--text-secondary)',
        border: 'var(--border-subtle)',
      }
    }
    if (!extractConfig.enabled) {
      return {
        label: 'Cookie 通道：未启用 · 前往配置',
        ready: false,
        bg: 'var(--warning-soft)',
        fg: 'var(--warning)',
        border: 'var(--warning-border)',
      }
    }
    if (!extractConfig.cookie.configured) {
      return {
        label: 'Cookie 通道：未配置 · 前往配置',
        ready: false,
        bg: 'var(--warning-soft)',
        fg: 'var(--warning)',
        border: 'var(--warning-border)',
      }
    }
    if (extractConfig.cookie.last_verified_ok === false) {
      return {
        label: 'Cookie 通道：校验失效 · 前往更新',
        ready: false,
        bg: 'var(--danger-soft)',
        fg: 'var(--danger)',
        border: 'var(--danger-border)',
      }
    }
    return {
      label: 'Cookie 通道：已就绪',
      ready: true,
      bg: 'var(--success-soft)',
      fg: 'var(--success)',
      border: 'var(--success-border)',
    }
  }, [extractConfig])

  // P1-07: Drawer session, pick_code & inspect sequence guard prevents late conflict-inspection from hijacking a newly opened or re-submitted drawer
  const drawerSessionSeqRef = useRef(0)
  const drawerPickCodeRef = useRef('')
  const inspectReqSeqRef = useRef(0)

  const invalidateInspectActiveTask = useCallback(() => {
    inspectReqSeqRef.current += 1
  }, [])

  const openExtractDrawerForArchive = (item: CloudFileItem) => {
    if (loading || !item.extractable) return
    drawerSessionSeqRef.current += 1
    inspectReqSeqRef.current += 1
    drawerPickCodeRef.current = item.pick_code
    setDrawerResumeTask(null)
    setDrawerArchive(item)
    setDrawerOpen(true)
  }

  const openActiveProgressDrawer = () => {
    if (!activeTask) return
    drawerSessionSeqRef.current += 1
    inspectReqSeqRef.current += 1
    drawerPickCodeRef.current = activeTask.pick_code || ''
    setDrawerArchive(null)
    setDrawerResumeTask(activeTask)
    setDrawerOpen(true)
  }

  const handleDrawerClose = useCallback(() => {
    drawerSessionSeqRef.current += 1
    inspectReqSeqRef.current += 1
    drawerPickCodeRef.current = ''
    setDrawerOpen(false)
  }, [])

  const handleTaskStarted = useCallback((task: CloudExtractTaskState) => {
    // P1-07B: Invalidate any in-flight conflict inspection so a late response cannot overwrite the newly submitted task
    inspectReqSeqRef.current += 1
    setActiveTask(task)
  }, [])

  const handleTaskFinished = useCallback(
    (_task: CloudExtractTaskState | null, completed: boolean) => {
      setActiveTask(null)
      if (completed) {
        void loadFiles(cid, onlyArchives, 0)
      }
    },
    [cid, onlyArchives, loadFiles],
  )

  const handleInspectActiveTask = useCallback(() => {
    const inspectSeq = ++inspectReqSeqRef.current
    const seq = drawerSessionSeqRef.current
    const expectedPickCode = drawerPickCodeRef.current
    void api
      .getActiveCloudExtract(true)
      .then((res) => {
        if (
          inspectSeq !== inspectReqSeqRef.current ||
          seq !== drawerSessionSeqRef.current ||
          expectedPickCode !== drawerPickCodeRef.current
        ) {
          return
        }
        if (res.has_active && res.task) {
          drawerSessionSeqRef.current += 1
          inspectReqSeqRef.current += 1
          drawerPickCodeRef.current = res.task.pick_code || ''
          setActiveTask(res.task)
          setDrawerArchive(null)
          setDrawerResumeTask(res.task)
        } else {
          setActiveTask(null)
          toast.info('先前的云端解压任务已结束，现在可以重新提交解压')
        }
      })
      .catch((err: any) => {
        if (
          inspectSeq !== inspectReqSeqRef.current ||
          seq !== drawerSessionSeqRef.current ||
          expectedPickCode !== drawerPickCodeRef.current
        ) {
          return
        }
        toastPrivacyError(err, '查询活跃云端解压任务失败')
      })
  }, [])

  const extractableCount = useMemo(
    () => visibleItems.filter((it) => it.extractable).length,
    [visibleItems],
  )

  return (
    <div className="space-y-4">
      {/* Compact Live Active Cloud Extract Banner (when a task is running) */}
      {activeTask && (activeTask.status === 'pending' || activeTask.status === 'running') && (
        <div
          className="rounded-xl px-4 py-3 flex flex-wrap items-center justify-between gap-3"
          style={{
            backgroundColor: 'var(--accent-soft)',
            border: '1px solid var(--accent-border)',
          }}
        >
          <div className="flex items-center gap-3 min-w-0 flex-1">
            <Loader2
              data-loading-spinner="true"
              className="w-4 h-4 animate-spin shrink-0"
              style={{ color: 'var(--accent)' }}
            />
            <div className="min-w-0 flex-1 space-y-1">
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <span className="font-semibold" style={{ color: 'var(--accent-ink)' }}>
                  正在云端解压
                </span>
                <span className="font-medium truncate" style={{ color: 'var(--text-primary)' }}>
                  {privacyMode ? maskResourceName(activeTask.archive_name) : activeTask.archive_name}
                </span>
                <span className="font-mono tabular-nums font-semibold" style={{ color: 'var(--accent-ink)' }}>
                  {Math.max(0, Math.min(100, Math.round(activeTask.percent ?? 0)))}%
                </span>
              </div>
              <div
                className="h-1.5 max-w-md rounded-full overflow-hidden"
                style={{ backgroundColor: 'var(--bg-surface)' }}
              >
                <div
                  className="h-full rounded-full transition-[width] duration-300"
                  style={{
                    width: `${Math.max(5, Math.min(100, Math.round(activeTask.percent ?? 0)))}%`,
                    backgroundColor: 'var(--accent-solid)',
                  }}
                />
              </div>
            </div>
          </div>
          <button
            type="button"
            onClick={openActiveProgressDrawer}
            className="em-btn-secondary h-8 px-3 rounded-lg text-xs shrink-0 inline-flex items-center gap-1.5"
          >
            <span>查看实时进度</span>
            <ChevronRight className="w-3.5 h-3.5" />
          </button>
        </div>
      )}

      {/* Main Browser Workspace Shell */}
      <section className="em-panel rounded-xl space-y-3.5 min-w-0">
        {/* Card Header: Title + Only Archives Checkbox + Cookie Channel Pill + Manual Refresh */}
        <div className="flex flex-col lg:flex-row lg:items-start lg:justify-between gap-3 min-w-0">
          <div className="space-y-0.5 min-w-0 flex-1">
            <h2 className="text-sm sm:text-[15px] font-semibold" style={{ color: 'var(--text-primary)' }}>
              网盘文件与压缩包浏览（官方 OpenAPI）
            </h2>
            <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
              目录列表全程通过官方 OpenAPI 只读拉取，零 Cookie 风控消耗；仅点击「预览并解压」时按需触发 Cookie 通道。
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2 min-w-0 max-w-full lg:justify-end">
            <div
              className="min-h-[44px] sm:min-h-[32px] px-2.5 rounded-lg inline-flex items-center max-w-full"
              style={{
                backgroundColor: 'var(--bg-subtle)',
                border: '1px solid var(--border-subtle)',
              }}
            >
              <ThemedCheckbox
                checked={onlyArchives}
                onChange={handleToggleOnlyArchives}
                label="仅看压缩包"
              />
            </div>

            <button
              type="button"
              onClick={onOpenExtractSettings}
              className="min-h-[44px] sm:min-h-[32px] px-2.5 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 max-w-full transition-transform active:scale-[0.97]"
              style={{
                backgroundColor: cookiePillMeta.bg,
                color: cookiePillMeta.fg,
                border: `1px solid ${cookiePillMeta.border}`,
              }}
              title="前往系统设置 / 核心凭证管理 115 云端在线解压 Cookie 通道"
            >
              {cookiePillMeta.ready ? (
                <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
              ) : (
                <Settings className="w-3.5 h-3.5 shrink-0" />
              )}
              <span className="truncate">{cookiePillMeta.label}</span>
            </button>

            <button
              type="button"
              disabled={loading || cooldownLeft > 0}
              onClick={handleManualRefresh}
              className="em-btn-secondary min-h-[44px] sm:min-h-[32px] min-w-[104px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 max-w-full tabular-nums disabled:opacity-50"
            >
              <RefreshCw
                data-loading-spinner={loading ? 'true' : undefined}
                className={`w-3.5 h-3.5 shrink-0 ${loading ? 'animate-spin' : ''}`}
                style={{ color: 'var(--accent)' }}
              />
              <span>
                {loading
                  ? '刷新中…'
                  : cooldownLeft > 0
                  ? `冷却 ${cooldownLeft}s`
                  : updatedTime
                  ? `刷新 · ${updatedTime}`
                  : '刷新目录'}
              </span>
            </button>
          </div>
        </div>

        {/* Breadcrumb Path + Summary + 200ms Debounced IME-Safe Local Search */}
        <div
          className="pt-3 flex flex-wrap items-center justify-between gap-2.5"
          style={{ borderTop: '1px solid var(--border-subtle)' }}
        >
          <div className="flex flex-wrap items-center gap-2 min-w-0 flex-1">
            <nav
              aria-label="115 网盘目录路径"
              className="flex flex-wrap items-center gap-1 text-xs min-w-0"
            >
              {breadcrumbs.map((crumb, idx) => {
                const isLast = idx === breadcrumbs.length - 1
                const displayName =
                  idx === 0
                    ? crumb.name
                    : privacyMode
                    ? maskResourceName(crumb.name)
                    : crumb.name
                return (
                  <React.Fragment key={`${crumb.cid}-${idx}`}>
                    {idx > 0 && (
                      <ChevronRight
                        className="w-3.5 h-3.5 shrink-0"
                        style={{ color: 'var(--text-muted)' }}
                      />
                    )}
                    {isLast ? (
                      <span
                        aria-current="page"
                        className="inline-flex items-center gap-1 px-2 py-1 rounded-md font-semibold max-w-[200px] truncate"
                        style={{
                          backgroundColor: 'var(--bg-subtle)',
                          color: 'var(--text-primary)',
                        }}
                        title={displayName}
                      >
                        <FolderOpen className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                        <span className="truncate">{displayName}</span>
                      </span>
                    ) : (
                      <button
                        type="button"
                        disabled={loading}
                        onClick={() => handleClickBreadcrumb(idx)}
                        className="em-btn-ghost px-2 py-1 rounded-md text-xs font-medium max-w-[160px] truncate disabled:opacity-45 disabled:cursor-not-allowed"
                        title={displayName}
                      >
                        {displayName}
                      </button>
                    )}
                  </React.Fragment>
                )
              })}
            </nav>

            {loading && pendingNavLabel && (
              <span
                role="status"
                className="inline-flex items-center gap-1.5 text-xs px-2 py-0.5 rounded-full font-medium shrink-0"
                style={{
                  backgroundColor: 'var(--info-soft)',
                  color: 'var(--info)',
                  border: '1px solid var(--info-border)',
                }}
              >
                <Loader2 data-loading-spinner="true" className="w-3 h-3 animate-spin shrink-0" />
                <span>
                  正在进入「{pendingNavLabel === '根目录' ? pendingNavLabel : privacyMode ? maskResourceName(pendingNavLabel) : pendingNavLabel}」…
                </span>
              </span>
            )}

            <span
              className="text-xs px-2 py-0.5 rounded-full tabular-nums shrink-0"
              style={{
                backgroundColor: 'var(--bg-subtle)',
                color: 'var(--text-secondary)',
                border: '1px solid var(--border-subtle)',
              }}
            >
              共 {visibleItems.length} 项 · {extractableCount} 个可云解压
            </span>
          </div>

          {/* 200ms Debounced IME-Safe Local Search */}
          <div className="relative w-full sm:w-64 shrink-0">
            <Search
              className="w-3.5 h-3.5 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none"
              style={{ color: 'var(--text-muted)' }}
            />
            <input
              type="text"
              aria-label="按名称或扩展名筛选当前目录"
              value={searchInput}
              onCompositionStart={() => {
                isComposingRef.current = true
              }}
              onCompositionEnd={(e) => {
                isComposingRef.current = false
                scheduleSearchFilter(e.currentTarget.value)
              }}
              onChange={(e) => {
                const nextVal = e.target.value
                setSearchInput(nextVal)
                if (!isComposingRef.current) {
                  scheduleSearchFilter(nextVal)
                }
              }}
              placeholder="按名称筛选当前目录…"
              className="em-input h-8 pl-8 pr-8 text-base sm:text-xs"
            />
            {searchInput && (
              <button
                type="button"
                onClick={() => {
                  if (searchTimerRef.current !== null) {
                    window.clearTimeout(searchTimerRef.current)
                    searchTimerRef.current = null
                  }
                  setSearchInput('')
                  setDebouncedQuery('')
                }}
                aria-label="清空目录筛选关键词"
                className="em-btn-ghost absolute right-1 top-1/2 -translate-y-1/2 w-6 h-6 rounded-md inline-flex items-center justify-center"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            )}
          </div>
        </div>
      </section>

      {/* OpenAPI Error Alert */}
      {loadError && (
        <div
          role="alert"
          className="rounded-xl px-4 py-3 flex flex-wrap items-center justify-between gap-3 text-xs leading-relaxed"
          style={{
            backgroundColor: 'var(--danger-soft)',
            border: '1px solid var(--danger-border)',
            color: 'var(--danger)',
          }}
        >
          <div className="flex items-start gap-2.5 min-w-0 flex-1">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
            <div className="space-y-0.5">
              <div className="font-semibold">无法加载 115 网盘目录</div>
              <div style={{ color: 'var(--text-primary)' }}>
                {getPrivacySafeErrorMessage(loadError, '加载云端目录失败，请重试', privacyMode)}
              </div>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <button
              type="button"
              disabled={loading}
              onClick={() => void loadFiles(cid, onlyArchives, 0)}
              className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
            >
              <RefreshCw className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
              <span>立即重试</span>
            </button>
            {(onTriggerQr || onNavigate) && (
              <button
                type="button"
                onClick={() => (onTriggerQr ? onTriggerQr() : onNavigate?.('dashboard'))}
                className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
              >
                <QrCode className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                <span>检查 115 授权</span>
              </button>
            )}
          </div>
        </div>
      )}

      {/* File Table (Desktop >= 1024px) & Cards (Mobile < 1024px) */}
      <section
        className={`em-table-shell rounded-xl transition-opacity duration-150 ${
          loading && filesData ? 'opacity-70' : 'opacity-100'
        }`}
      >
        {loading && !filesData ? (
          <CloudFilesSkeleton />
        ) : visibleItems.length === 0 ? (
          <div className="py-12 px-4 text-center space-y-2">
            <div className="text-xs" style={{ color: 'var(--text-muted)' }}>
              {debouncedQuery
                ? `当前目录未找到包含「${searchInput.trim()}」的条目`
                : onlyArchives
                ? '当前目录下暂无压缩包或子目录'
                : '当前目录为空'}
            </div>
            {(debouncedQuery || onlyArchives) && (
              <div className="flex items-center justify-center gap-2">
                {debouncedQuery && (
                  <button
                    type="button"
                    onClick={() => {
                      // P2-03: Cancel any pending search debounce timer before clearing search
                      if (searchTimerRef.current !== null) {
                        window.clearTimeout(searchTimerRef.current)
                        searchTimerRef.current = null
                      }
                      setSearchInput('')
                      setDebouncedQuery('')
                    }}
                    className="em-btn-secondary h-8 px-3 rounded-lg text-xs"
                  >
                    清空搜索
                  </button>
                )}
                {onlyArchives && (
                  <button
                    type="button"
                    onClick={() => handleToggleOnlyArchives(false)}
                    className="em-btn-secondary h-8 px-3 rounded-lg text-xs"
                  >
                    显示全部文件
                  </button>
                )}
              </div>
            )}
          </div>
        ) : (
          <>
            {/* Desktop Precision Table (Zero horizontal overflow at 1024x700 & 1440x900) */}
            <div className="hidden lg:block">
              <table className="w-full border-collapse text-xs table-fixed">
                <colgroup>
                  <col />
                  <col style={{ width: '104px' }} />
                  <col style={{ width: '168px' }} />
                  <col style={{ width: '136px' }} />
                </colgroup>
                <thead>
                  <tr>
                    <th className="em-th">名称与类型</th>
                    <th className="em-th text-right">大小</th>
                    <th className="em-th">状态 / 支持度</th>
                    <th className="em-th text-right">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {visibleItems.map((item) => {
                    const badge = getFileStatusBadge(item, privacyMode)
                    const displayName = privacyMode
                      ? maskResourceName(item.name)
                      : item.name
                    const displayPickCode = item.pick_code
                      ? privacyMode
                        ? maskLink(item.pick_code)
                        : item.pick_code
                      : ''

                    return (
                      <tr
                        key={item.file_id || item.name}
                        className={`em-row ${badge.rowClass}`}
                      >
                        <td className="em-td overflow-hidden">
                          <div className="flex items-center gap-2.5 min-w-0">
                            {item.is_dir ? (
                              <Folder
                                className="w-4 h-4 shrink-0"
                                style={{ color: 'var(--accent)' }}
                              />
                            ) : item.is_archive ? (
                              <FileArchive
                                className="w-4 h-4 shrink-0"
                                style={{
                                  color: item.extractable ? 'var(--info)' : 'var(--warning)',
                                }}
                              />
                            ) : (
                              <FileText
                                className="w-4 h-4 shrink-0"
                                style={{ color: 'var(--text-muted)' }}
                              />
                            )}
                            <div className="min-w-0 flex-1">
                              {item.is_dir ? (
                                <button
                                  type="button"
                                  disabled={loading}
                                  onClick={() => handleEnterFolder(item)}
                                  className="block max-w-full font-medium truncate text-left hover:underline disabled:opacity-50 disabled:cursor-not-allowed"
                                  style={{ color: 'var(--text-primary)' }}
                                  title={displayName}
                                >
                                  {displayName}
                                </button>
                              ) : (
                                <div
                                  className="font-medium truncate"
                                  style={{ color: 'var(--text-primary)' }}
                                  title={displayName}
                                >
                                  {displayName}
                                </div>
                              )}
                              {!item.is_dir && displayPickCode && (
                                <div
                                  className="font-mono text-xs truncate mt-0.5 flex items-center gap-2"
                                  style={{ color: 'var(--text-muted)' }}
                                >
                                  <span>{displayPickCode}</span>
                                  {item.updated_text && (
                                    <span className="inline-flex items-center gap-1 tabular-nums">
                                      <Clock className="w-3 h-3 shrink-0" />
                                      {item.updated_text}
                                    </span>
                                  )}
                                </div>
                              )}
                            </div>
                          </div>
                        </td>

                        <td
                          className="em-td text-right font-mono tabular-nums whitespace-nowrap"
                          style={{ color: 'var(--text-secondary)' }}
                        >
                          {item.is_dir ? '—' : item.size_text}
                        </td>

                        <td className="em-td whitespace-nowrap">
                          <span
                            className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium"
                            style={{
                              backgroundColor: badge.bg,
                              color: badge.fg,
                              border: `1px solid ${badge.border}`,
                            }}
                            title={
                              privacyMode
                                ? item.is_archive && !item.extractable
                                  ? '当前压缩包不可直接在线解压'
                                  : badge.label
                                : item.extract_block_reason || badge.label
                            }
                          >
                            {badge.label}
                          </span>
                        </td>

                        <td className="em-td text-right whitespace-nowrap">
                          {item.is_dir ? (
                            <button
                              type="button"
                              disabled={loading}
                              onClick={() => handleEnterFolder(item)}
                              className="em-btn-secondary h-7 px-2.5 rounded-lg text-xs inline-flex items-center gap-1 disabled:opacity-45 disabled:cursor-not-allowed"
                            >
                              <span>进入目录</span>
                              <ChevronRight className="w-3.5 h-3.5 shrink-0" />
                            </button>
                          ) : item.extractable ? (
                            <button
                              type="button"
                              disabled={loading}
                              onClick={() => openExtractDrawerForArchive(item)}
                              className="em-btn-secondary h-7 px-2.5 rounded-lg text-xs inline-flex items-center gap-1 disabled:opacity-45 disabled:cursor-not-allowed"
                              style={{
                                borderColor: 'var(--accent)',
                                color: 'var(--accent-ink)',
                                backgroundColor: 'var(--accent-soft)',
                              }}
                            >
                              <span>预览并解压</span>
                            </button>
                          ) : (
                            <button
                              type="button"
                              disabled
                              aria-disabled="true"
                              title={
                                privacyMode
                                  ? item.is_archive
                                    ? '当前压缩包不可直接在线解压'
                                    : '非压缩包'
                                  : item.extract_block_reason || '非压缩包'
                              }
                              className="em-btn-secondary h-7 px-2.5 rounded-lg text-xs opacity-45 cursor-not-allowed"
                            >
                              {item.is_split_archive
                                ? '不支持分卷'
                                : item.is_archive
                                ? '不支持云解压'
                                : '非压缩包'}
                            </button>
                          )}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>

            {/* Mobile & Tablet Stacked Cards (< 1024px, >= 44px touch targets) */}
            <div className="lg:hidden divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
              {visibleItems.map((item) => {
                const badge = getFileStatusBadge(item, privacyMode)
                const displayName = privacyMode
                  ? maskResourceName(item.name)
                  : item.name
                const displayPickCode = item.pick_code
                  ? privacyMode
                    ? maskLink(item.pick_code)
                    : item.pick_code
                  : ''

                return (
                  <div
                    key={`m-${item.file_id || item.name}`}
                    className={`em-row ${badge.rowClass} p-3.5 space-y-2.5`}
                    style={{ borderColor: 'var(--border-subtle)' }}
                  >
                    <div className="flex items-start gap-2.5 min-w-0">
                      {item.is_dir ? (
                        <Folder
                          className="w-4 h-4 shrink-0 mt-0.5"
                          style={{ color: 'var(--accent)' }}
                        />
                      ) : item.is_archive ? (
                        <FileArchive
                          className="w-4 h-4 shrink-0 mt-0.5"
                          style={{
                            color: item.extractable ? 'var(--info)' : 'var(--warning)',
                          }}
                        />
                      ) : (
                        <FileText
                          className="w-4 h-4 shrink-0 mt-0.5"
                          style={{ color: 'var(--text-muted)' }}
                        />
                      )}
                      <div className="min-w-0 flex-1 space-y-1">
                        <div
                          className="text-xs font-medium break-all"
                          style={{ color: 'var(--text-primary)' }}
                        >
                          {displayName}
                        </div>
                        <div className="flex flex-wrap items-center gap-2 text-xs">
                          <span
                            className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium"
                            style={{
                              backgroundColor: badge.bg,
                              color: badge.fg,
                              border: `1px solid ${badge.border}`,
                            }}
                          >
                            {badge.label}
                          </span>
                          {!item.is_dir && (
                            <span
                              className="font-mono tabular-nums"
                              style={{ color: 'var(--text-secondary)' }}
                            >
                              {item.size_text}
                            </span>
                          )}
                          {!item.is_dir && displayPickCode && (
                            <span
                              className="font-mono truncate max-w-[140px]"
                              style={{ color: 'var(--text-muted)' }}
                            >
                              {displayPickCode}
                            </span>
                          )}
                        </div>
                      </div>
                    </div>

                    <div className="flex items-center justify-end">
                      {item.is_dir ? (
                        <button
                          type="button"
                          disabled={loading}
                          onClick={() => handleEnterFolder(item)}
                          className="em-btn-secondary min-h-[44px] px-3.5 rounded-xl text-xs inline-flex items-center gap-1 disabled:opacity-45 disabled:cursor-not-allowed"
                        >
                          <span>进入目录</span>
                          <ChevronRight className="w-4 h-4 shrink-0" />
                        </button>
                      ) : item.extractable ? (
                        <button
                          type="button"
                          disabled={loading}
                          onClick={() => openExtractDrawerForArchive(item)}
                          className="em-btn-secondary min-h-[44px] px-3.5 rounded-xl text-xs inline-flex items-center gap-1.5 disabled:opacity-45 disabled:cursor-not-allowed"
                          style={{
                            borderColor: 'var(--accent)',
                            color: 'var(--accent-ink)',
                            backgroundColor: 'var(--accent-soft)',
                          }}
                        >
                          <span>预览并解压</span>
                        </button>
                      ) : (
                        <button
                          type="button"
                          disabled
                          aria-disabled="true"
                          className="em-btn-secondary min-h-[44px] px-3.5 rounded-xl text-xs opacity-45 cursor-not-allowed"
                        >
                          {item.is_split_archive
                            ? '不支持分卷'
                            : item.is_archive
                            ? '不支持云解压'
                            : '非压缩包'}
                        </button>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>

            {/* Load More Pagination */}
            {filesData?.has_more && (
              <div
                className="p-3 text-center"
                style={{
                  backgroundColor: 'var(--bg-subtle)',
                  borderTop: '1px solid var(--border-subtle)',
                }}
              >
                <button
                  type="button"
                  disabled={loading || loadingMore}
                  onClick={() => void loadFiles(cid, onlyArchives, items.length)}
                  className="em-btn-secondary h-9 px-4 rounded-xl text-xs inline-flex items-center gap-1.5 disabled:opacity-50"
                >
                  {loadingMore && (
                    <Loader2
                      data-loading-spinner="true"
                      className="w-3.5 h-3.5 animate-spin shrink-0"
                    />
                  )}
                  <span>{loadingMore ? '加载更多中…' : '加载更多目录项'}</span>
                </button>
              </div>
            )}
          </>
        )}
      </section>

      {/* Single-Layer Right Sheet (Desktop) / Bottom Sheet (Mobile) Online Extract Drawer */}
      <CloudExtractDrawer
        open={drawerOpen}
        archive={drawerArchive}
        parentCloudPath={currentCloudPath}
        cookieReady={cookieReady}
        initialActiveTask={drawerResumeTask}
        onClose={handleDrawerClose}
        onOpenSettings={onOpenExtractSettings}
        onTaskStarted={handleTaskStarted}
        onTaskFinished={handleTaskFinished}
        onInspectActiveTask={handleInspectActiveTask}
        onInvalidateInspectActiveTask={invalidateInspectActiveTask}
      />
    </div>
  )
}
