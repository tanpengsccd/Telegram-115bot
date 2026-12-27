import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertTriangle,
  ChevronRight,
  Clock,
  File,
  FileArchive,
  Folder,
  FolderOpen,
  KeyRound,
  Loader2,
  Lock,
  QrCode,
  RefreshCw,
  Search,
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
import {
  getPrivacySafeErrorMessage,
  getSafeFileExtLabel,
  maskPath,
  maskResourceName,
  toastPrivacyError,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { CloudExtractDrawer } from './CloudExtractDrawer'

const MANUAL_REFRESH_COOLDOWN_SEC = 5
const COOLDOWN_STORAGE_KEY = 'tg115_cloud_files_cooldown_until'

interface CrumbNode {
  cid: string
  name: string
  fullPath: string
}

interface CloudFilesBrowserProps {
  onOpenCookieSettings: () => void
  onRequestQrAuth?: () => void
}

function readCooldownLeft(): number {
  try {
    const raw = window.localStorage.getItem(COOLDOWN_STORAGE_KEY)
    if (!raw) return 0
    const until = Number(raw)
    if (!Number.isFinite(until)) return 0
    return Math.max(0, Math.ceil((until - Date.now()) / 1000))
  } catch {
    return 0
  }
}

function formatNowTime(): string {
  const d = new Date()
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

export function CloudFilesBrowser({
  onOpenCookieSettings,
  onRequestQrAuth,
}: CloudFilesBrowserProps) {
  const { privacyMode } = usePrivacyMode()

  // Directory navigation breadcrumb stack (committed ONLY after API succeeds — P1-06)
  const [crumbs, setCrumbs] = useState<CrumbNode[]>([
    { cid: '0', name: '根目录', fullPath: '/' },
  ])
  const currentCrumb = crumbs[crumbs.length - 1]
  const currentCrumbRef = useRef(currentCrumb)
  currentCrumbRef.current = currentCrumb

  // OpenAPI file list state
  const [listData, setListData] = useState<CloudFilesResponse | null>(null)
  const [items, setItems] = useState<CloudFileItem[]>([])
  const [loading, setLoading] = useState(true)
  const [loadingMore, setLoadingMore] = useState(false)
  const [pendingNavLabel, setPendingNavLabel] = useState<string | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [updatedTimeText, setUpdatedTimeText] = useState<string>('')
  const [onlyArchives, setOnlyArchives] = useState(false)

  // Manual 5s cooldown anti-spam
  const [cooldownLeft, setCooldownLeft] = useState<number>(() => readCooldownLeft())

  // 200ms debounced local search with Chinese IME composition protection
  const [searchInput, setSearchInput] = useState('')
  const [debouncedSearch, setDebouncedSearch] = useState('')
  const isComposingRef = useRef(false)

  // Request sequence guard prevents stale folder responses overwriting newer directory
  const reqSeqRef = useRef(0)

  // Cookie channel config & active task banner
  const [extractConfig, setExtractConfig] = useState<CloudExtractConfigPayload | null>(null)
  const [activeTask, setActiveTask] = useState<CloudExtractTaskState | null>(null)
  const activePollTimerRef = useRef<number | null>(null)
  const activePollGenRef = useRef(0)

  // Single-layer Online Extract Drawer
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [drawerFile, setDrawerFile] = useState<CloudFileItem | null>(null)
  const [drawerInitialActiveTask, setDrawerInitialActiveTask] = useState<CloudExtractTaskState | null>(null)

  // 200ms debounce (skipped while IME composing)
  useEffect(() => {
    if (isComposingRef.current) return
    const timer = window.setTimeout(() => {
      setDebouncedSearch(searchInput.trim().toLowerCase())
    }, 200)
    return () => window.clearTimeout(timer)
  }, [searchInput])

  // Clear local search on privacy mode toggle so hidden filenames cannot be probed
  useEffect(() => {
    if (privacyMode) {
      setSearchInput('')
      setDebouncedSearch('')
    }
  }, [privacyMode])

  // Cooldown countdown timer
  useEffect(() => {
    if (cooldownLeft <= 0) return
    const timer = window.setInterval(() => {
      const left = readCooldownLeft()
      setCooldownLeft(left)
      if (left <= 0) {
        try {
          window.localStorage.removeItem(COOLDOWN_STORAGE_KEY)
        } catch {}
      }
    }, 300)
    return () => window.clearInterval(timer)
  }, [cooldownLeft])

  const loadExtractMeta = useCallback(async () => {
    const [cfgRes, activeRes] = await Promise.allSettled([
      api.getCloudExtractConfig(),
      api.getActiveCloudExtract(true),
    ])
    if (cfgRes.status === 'fulfilled') {
      setExtractConfig(cfgRes.value)
    }
    if (activeRes.status === 'fulfilled') {
      const t = activeRes.value.has_active ? activeRes.value.task || null : null
      setActiveTask(t)
    }
  }, [])

  const loadFiles = useCallback(
    async (
      cid: string,
      archiveOnly: boolean,
      offset = 0,
      append = false,
      commitCrumbs?: CrumbNode[],
      targetNavLabel?: string,
    ) => {
      const seq = ++reqSeqRef.current
      if (append) setLoadingMore(true)
      else {
        setLoading(true)
        setPendingNavLabel(targetNavLabel || null)
      }
      setLoadError(null)

      try {
        const res = await api.listCloudFiles({
          cid,
          only_archives: archiveOnly,
          keep_dirs: archiveOnly,
          limit: 200,
          offset,
        })
        if (seq !== reqSeqRef.current) return
        // Atomically commit breadcrumb/cid alongside new directory items ONLY after success
        if (commitCrumbs && !append) {
          setCrumbs(commitCrumbs)
          setSearchInput('')
          setDebouncedSearch('')
        }
        setListData(res)
        setItems((prev) => (append ? [...prev, ...res.items] : res.items))
        setUpdatedTimeText(formatNowTime())
      } catch (err: any) {
        if (seq !== reqSeqRef.current) return
        const msg = err?.message || '读取 115 网盘文件列表失败'
        setLoadError(msg)
        toastPrivacyError(err, '读取 115 网盘文件列表失败')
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

  useEffect(() => {
    void loadExtractMeta()
  }, [loadExtractMeta])

  useEffect(() => {
    void loadFiles(currentCrumbRef.current.cid, onlyArchives, 0, false)
  }, [onlyArchives, loadFiles])

  // Gentle background polling for active task strip when drawer is closed & tab is visible
  useEffect(() => {
    activePollGenRef.current += 1
    if (activePollTimerRef.current !== null) {
      window.clearTimeout(activePollTimerRef.current)
      activePollTimerRef.current = null
    }

    const isRunning =
      activeTask && (activeTask.status === 'pending' || activeTask.status === 'running')
    if (!isRunning || drawerOpen) return

    const gen = activePollGenRef.current
    const tick = () => {
      activePollTimerRef.current = window.setTimeout(async () => {
        if (gen !== activePollGenRef.current) return
        if (typeof document !== 'undefined' && document.visibilityState !== 'visible') {
          tick()
          return
        }
        try {
          const res = await api.getActiveCloudExtract(true)
          if (gen !== activePollGenRef.current) return
          if (res.has_active && res.task) {
            setActiveTask(res.task)
            tick()
          } else {
            if (res.task?.status === 'completed') {
              toast.success('115 云端在线解压任务已完成')
            }
            setActiveTask(null)
          }
        } catch {
          if (gen === activePollGenRef.current) tick()
        }
      }, 3000)
    }

    tick()
    return () => {
      activePollGenRef.current += 1
      if (activePollTimerRef.current !== null) {
        window.clearTimeout(activePollTimerRef.current)
        activePollTimerRef.current = null
      }
    }
  }, [activeTask, drawerOpen])

  const handleManualRefresh = () => {
    if (loading || cooldownLeft > 0) return
    const until = Date.now() + MANUAL_REFRESH_COOLDOWN_SEC * 1000
    try {
      window.localStorage.setItem(COOLDOWN_STORAGE_KEY, String(until))
    } catch {}
    setCooldownLeft(MANUAL_REFRESH_COOLDOWN_SEC)
    void Promise.all([
      loadFiles(currentCrumb.cid, onlyArchives, 0, false),
      loadExtractMeta(),
    ])
  }

  const handleEnterDirectory = (item: CloudFileItem) => {
    if (loading || !item.is_dir || !item.file_id) return
    const nextPath =
      currentCrumb.fullPath === '/'
        ? `/${item.name}`
        : `${currentCrumb.fullPath}/${item.name}`
    const nextCrumbs = [
      ...crumbs,
      { cid: item.file_id, name: item.name, fullPath: nextPath },
    ]
    void loadFiles(item.file_id, onlyArchives, 0, false, nextCrumbs, item.name)
  }

  const handleClickBreadcrumb = (idx: number) => {
    if (loading || idx === crumbs.length - 1) return
    const target = crumbs[idx]
    if (!target) return
    const nextCrumbs = crumbs.slice(0, idx + 1)
    void loadFiles(target.cid, onlyArchives, 0, false, nextCrumbs, target.name)
  }

  const handleOpenExtractForFile = (item: CloudFileItem) => {
    if (loading || !item.extractable) return
    setDrawerInitialActiveTask(null)
    setDrawerFile(item)
    setDrawerOpen(true)
  }

  const handleReopenActiveTask = () => {
    if (!activeTask) return
    setDrawerFile(null)
    setDrawerInitialActiveTask(activeTask)
    setDrawerOpen(true)
  }

  const handleDrawerClose = useCallback(() => {
    setDrawerOpen(false)
    void loadExtractMeta()
  }, [loadExtractMeta])

  const handleDrawerTaskStateChange = useCallback(
    (nextTask: CloudExtractTaskState | null) => {
      if (nextTask && (nextTask.status === 'pending' || nextTask.status === 'running')) {
        setActiveTask(nextTask)
      } else {
        setActiveTask(null)
        if (nextTask?.status === 'completed') {
          void loadFiles(currentCrumb.cid, onlyArchives, 0, false)
        }
      }
    },
    [currentCrumb.cid, onlyArchives, loadFiles],
  )

  const filteredItems = useMemo(() => {
    if (!debouncedSearch) return items
    return items.filter((item) => {
      const displayName = privacyMode ? maskResourceName(item.name) : item.name
      const extSearchToken = privacyMode
        ? getSafeFileExtLabel(item.name, item.ext, true)
        : item.ext
      return `${displayName} ${extSearchToken}`.toLowerCase().includes(debouncedSearch)
    })
  }, [items, debouncedSearch, privacyMode])

  const cookieReady = Boolean(
    extractConfig?.enabled &&
      extractConfig?.cookie?.configured &&
      extractConfig?.cookie?.last_verified_ok !== false,
  )

  const cookiePill = useMemo(() => {
    if (!extractConfig) {
      return {
        label: 'Cookie 通道检测中…',
        ready: false,
        bg: 'var(--bg-subtle)',
        fg: 'var(--text-secondary)',
        border: 'var(--border-subtle)',
        dot: 'var(--text-muted)',
      }
    }
    if (cookieReady) {
      return {
        label: 'Cookie 通道：已就绪',
        ready: true,
        bg: 'var(--success-soft)',
        fg: 'var(--success)',
        border: 'var(--success-border)',
        dot: 'var(--success)',
      }
    }
    if (!extractConfig.enabled) {
      return {
        label: 'Cookie 通道：未启用 · 前往配置',
        ready: false,
        bg: 'var(--warning-soft)',
        fg: 'var(--warning)',
        border: 'var(--warning-border)',
        dot: 'var(--warning)',
      }
    }
    if (!extractConfig.cookie?.configured) {
      return {
        label: 'Cookie 通道：未配置 · 前往配置',
        ready: false,
        bg: 'var(--warning-soft)',
        fg: 'var(--warning)',
        border: 'var(--warning-border)',
        dot: 'var(--warning)',
      }
    }
    return {
      label: 'Cookie 通道：凭据异常 · 前往修复',
      ready: false,
      bg: 'var(--danger-soft)',
      fg: 'var(--danger)',
      border: 'var(--danger-border)',
      dot: 'var(--danger)',
    }
  }, [extractConfig, cookieReady])

  const renderStatusBadge = (item: CloudFileItem) => {
    if (item.is_dir) {
      return (
        <span
          className="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium whitespace-nowrap"
          style={{
            backgroundColor: 'var(--bg-subtle)',
            color: 'var(--text-secondary)',
            border: '1px solid var(--border-subtle)',
          }}
        >
          目录
        </span>
      )
    }
    if (item.extractable) {
      const safeExt = getSafeFileExtLabel(item.name, item.ext, privacyMode)
      const extLabel = safeExt === '文件' ? '压缩包' : safeExt
      return (
        <span
          className="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium whitespace-nowrap"
          style={{
            backgroundColor: 'var(--info-soft)',
            color: 'var(--info)',
            border: '1px solid var(--info-border)',
          }}
        >
          {extLabel} · 支持云解压
        </span>
      )
    }
    if (item.is_split_archive) {
      return (
        <span
          title={
            privacyMode
              ? '当前压缩包不可直接在线解压'
              : item.extract_block_reason || '115 云端在线解压暂不支持分卷压缩包'
          }
          className="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium whitespace-nowrap"
          style={{
            backgroundColor: 'var(--warning-soft)',
            color: 'var(--warning)',
            border: '1px solid var(--warning-border)',
          }}
        >
          不支持分卷
        </span>
      )
    }
    if (item.is_archive) {
      return (
        <span
          title={
            privacyMode
              ? '当前压缩包不可直接在线解压'
              : item.extract_block_reason || '暂不支持云端在线解压'
          }
          className="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium whitespace-nowrap"
          style={{
            backgroundColor: 'var(--warning-soft)',
            color: 'var(--warning)',
            border: '1px solid var(--warning-border)',
          }}
        >
          暂不支持云解压
        </span>
      )
    }
    const extBadge = getSafeFileExtLabel(item.name, item.ext, privacyMode)
    return (
      <span
        className="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium whitespace-nowrap"
        style={{
          backgroundColor: 'var(--bg-subtle)',
          color: 'var(--text-secondary)',
          border: '1px solid var(--border-subtle)',
        }}
      >
        {extBadge}
      </span>
    )
  }

  const renderRowAction = (item: CloudFileItem, fullWidth = false) => {
    const sizeCls = fullWidth
      ? 'w-full min-h-[44px] px-3.5 rounded-xl text-xs'
      : 'h-8 px-3 rounded-lg text-xs whitespace-nowrap'

    if (item.is_dir) {
      return (
        <button
          type="button"
          disabled={loading}
          onClick={() => handleEnterDirectory(item)}
          className={`prism-btn-secondary ${sizeCls} inline-flex items-center justify-center gap-1 disabled:opacity-45 disabled:cursor-not-allowed`}
        >
          <span>进入目录</span>
          <ChevronRight className="w-3.5 h-3.5 shrink-0" />
        </button>
      )
    }

    if (item.extractable) {
      return (
        <button
          type="button"
          disabled={loading}
          onClick={() => handleOpenExtractForFile(item)}
          className={`${sizeCls} font-medium inline-flex items-center justify-center gap-1.5 cursor-pointer transition-[background-color,border-color,transform] duration-150 active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed disabled:active:scale-100`}
          style={{
            backgroundColor: 'var(--accent-soft)',
            color: 'var(--accent)',
            border: '1px solid var(--accent-border)',
          }}
        >
          <FileArchive className="w-3.5 h-3.5 shrink-0" />
          <span>预览并解压</span>
        </button>
      )
    }

    if (item.is_split_archive) {
      return (
        <button
          type="button"
          disabled
          title={
            privacyMode
              ? '当前压缩包不可直接在线解压'
              : item.extract_block_reason || '115 云端在线解压暂不支持分卷压缩包'
          }
          className={`${sizeCls} font-medium inline-flex items-center justify-center opacity-55 cursor-not-allowed`}
          style={{
            backgroundColor: 'var(--bg-subtle)',
            color: 'var(--text-muted)',
            border: '1px solid var(--border-subtle)',
          }}
        >
          不支持分卷
        </button>
      )
    }

    return (
      <button
        type="button"
        disabled
        title={
          privacyMode
            ? item.is_archive
              ? '当前压缩包不可直接在线解压'
              : '非压缩包'
            : item.extract_block_reason || '非支持的在线解压压缩包'
        }
        className={`${sizeCls} font-medium inline-flex items-center justify-center opacity-50 cursor-not-allowed`}
        style={{
          backgroundColor: 'var(--bg-subtle)',
          color: 'var(--text-muted)',
          border: '1px solid var(--border-subtle)',
        }}
      >
        {item.is_archive ? '暂不支持' : '非压缩包'}
      </button>
    )
  }

  return (
    <div className="space-y-4">
      {/* Compact Active Cloud Extract Progress Strip */}
      {activeTask && (activeTask.status === 'pending' || activeTask.status === 'running') && (
        <button
          type="button"
          onClick={handleReopenActiveTask}
          className="w-full block text-left rounded-2xl p-3.5 cursor-pointer transition-[border-color,background-color,transform] duration-150 active:scale-[0.995]"
          style={{
            backgroundColor: 'var(--bg-surface)',
            border: '1px solid var(--accent-border)',
            boxShadow: 'var(--card-shadow)',
          }}
        >
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs mb-2">
            <div className="flex flex-wrap items-center gap-2 min-w-0">
              <Loader2
                data-loading-spinner="true"
                className="w-3.5 h-3.5 animate-spin shrink-0"
                style={{ color: 'var(--accent)' }}
              />
              <span className="font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
                正在云端解压：{privacyMode ? maskResourceName(activeTask.archive_name) : activeTask.archive_name}
              </span>
              <span
                className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium"
                style={{
                  backgroundColor: 'var(--info-soft)',
                  color: 'var(--info)',
                  border: '1px solid var(--info-border)',
                }}
              >
                <Lock className="w-3 h-3 shrink-0" />
                全局单任务锁
              </span>
              <span className="font-mono text-xs tabular-nums" style={{ color: 'var(--text-muted)' }}>
                {activeTask.extract_id}
              </span>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <span className="font-mono font-semibold tabular-nums" style={{ color: 'var(--accent)' }}>
                {activeTask.percent}%
              </span>
              <span className="inline-flex items-center gap-0.5 font-medium" style={{ color: 'var(--accent)' }}>
                查看详情
                <ChevronRight className="w-3.5 h-3.5" />
              </span>
            </div>
          </div>
          <div
            className="h-1.5 rounded-full overflow-hidden"
            style={{ backgroundColor: 'var(--bg-subtle)' }}
          >
            <div
              className="h-full rounded-full transition-[width] duration-300"
              style={{
                width: `${Math.max(5, activeTask.percent)}%`,
                backgroundColor: 'var(--accent-solid)',
              }}
            />
          </div>
        </button>
      )}

      {/* Main Browser Workspace Card */}
      <section
        className="relative rounded-2xl overflow-hidden"
        style={{
          backgroundColor: 'var(--bg-surface)',
          border: '1px solid var(--border-subtle)',
          boxShadow: 'var(--card-shadow)',
        }}
      >
        {listData && loading && <div className="prism-thin-progress z-10" aria-hidden="true" />}

        {/* Card Header: Title + Only Archives Checkbox + Cookie Status Pill + Manual Refresh */}
        <div
          className="p-4 sm:p-5 space-y-4"
          style={{ borderBottom: '1px solid var(--border-subtle)' }}
        >
          <div className="flex flex-col lg:flex-row lg:items-start justify-between gap-3">
            <div className="space-y-1 min-w-0">
              <h2 className="text-sm sm:text-base font-semibold flex items-center gap-2" style={{ color: 'var(--text-primary)' }}>
                <FolderOpen className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
                <span>网盘文件与压缩包浏览（官方 OpenAPI）</span>
              </h2>
              <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                目录列表通过官方 OpenAPI 只读拉取，不消耗 Cookie 配额；仅在点击「预览并解压」时按需调用可选 Cookie 通道。
              </p>
            </div>

            <div className="flex flex-wrap items-center gap-2.5 shrink-0">
              <div
                className="min-h-[34px] px-3 rounded-xl inline-flex items-center"
                style={{
                  backgroundColor: 'var(--bg-subtle)',
                  border: '1px solid var(--border-subtle)',
                }}
              >
                <ThemedCheckbox
                  checked={onlyArchives}
                  onChange={setOnlyArchives}
                  label="仅看压缩包"
                />
              </div>

              <button
                type="button"
                onClick={onOpenCookieSettings}
                className="min-h-[34px] px-3 rounded-xl text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer transition-transform active:scale-[0.97]"
                style={{
                  backgroundColor: cookiePill.bg,
                  color: cookiePill.fg,
                  border: `1px solid ${cookiePill.border}`,
                }}
                title="前往核心凭证管理 115 云端在线解压 Cookie 通道"
              >
                <span
                  className="w-1.5 h-1.5 rounded-full shrink-0"
                  style={{ backgroundColor: cookiePill.dot }}
                />
                {!cookiePill.ready && <KeyRound className="w-3.5 h-3.5 shrink-0" />}
                <span>{cookiePill.label}</span>
              </button>

              <button
                type="button"
                disabled={loading || cooldownLeft > 0}
                onClick={handleManualRefresh}
                className="prism-btn-secondary min-h-[34px] min-w-[118px] px-3 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-50 tabular-nums"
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
                    : updatedTimeText
                    ? `刷新 · ${updatedTimeText}`
                    : '刷新目录'}
                </span>
              </button>
            </div>
          </div>

          {/* Breadcrumb + Summary + 200ms Debounced Local Search */}
          <div className="flex flex-col md:flex-row md:items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-2 min-w-0">
              <nav
                aria-label="网盘目录面包屑"
                className="flex items-center gap-1 overflow-x-auto no-scrollbar max-w-full py-0.5 text-xs"
              >
                {crumbs.map((node, idx) => {
                  const isLast = idx === crumbs.length - 1
                  const label =
                    idx === 0
                      ? node.name
                      : privacyMode
                      ? maskPath(node.name)
                      : node.name
                  return (
                    <React.Fragment key={`${node.cid}-${idx}`}>
                      {idx > 0 && (
                        <ChevronRight className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--text-muted)' }} />
                      )}
                      {isLast ? (
                        <span
                          aria-current="location"
                          className="font-semibold px-2 py-1 rounded-lg whitespace-nowrap"
                          style={{
                            backgroundColor: 'var(--bg-subtle)',
                            color: 'var(--text-primary)',
                          }}
                        >
                          {label}
                        </span>
                      ) : (
                        <button
                          type="button"
                          disabled={loading}
                          onClick={() => handleClickBreadcrumb(idx)}
                          className="px-2 py-1 rounded-lg font-medium whitespace-nowrap cursor-pointer transition-colors hover:bg-[var(--bg-subtle)] disabled:opacity-45 disabled:cursor-not-allowed"
                          style={{ color: 'var(--text-secondary)' }}
                        >
                          {label}
                        </button>
                      )}
                    </React.Fragment>
                  )
                })}
              </nav>

              {loading && pendingNavLabel && (
                <span
                  role="status"
                  className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-xs font-medium whitespace-nowrap"
                  style={{
                    backgroundColor: 'var(--info-soft)',
                    color: 'var(--info)',
                    border: '1px solid var(--info-border)',
                  }}
                >
                  <Loader2 data-loading-spinner="true" className="w-3 h-3 animate-spin shrink-0" />
                  <span>
                    正在进入「{pendingNavLabel === '根目录' ? pendingNavLabel : privacyMode ? maskPath(pendingNavLabel) : pendingNavLabel}」…
                  </span>
                </span>
              )}

              {listData && (
                <span
                  className="px-2.5 py-0.5 rounded-full text-xs tabular-nums whitespace-nowrap"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    color: 'var(--text-secondary)',
                    border: '1px solid var(--border-subtle)',
                  }}
                >
                  共 {filteredItems.length} 项 · {listData.extractable_count} 个可云解压
                </span>
              )}
            </div>

            <div className="relative w-full md:w-64 shrink-0">
              <Search
                className="w-3.5 h-3.5 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none"
                style={{ color: 'var(--text-muted)' }}
              />
              <input
                type="text"
                aria-label="搜索当前目录文件"
                value={searchInput}
                onCompositionStart={() => {
                  isComposingRef.current = true
                }}
                onCompositionEnd={(e) => {
                  isComposingRef.current = false
                  setDebouncedSearch(e.currentTarget.value.trim().toLowerCase())
                }}
                onChange={(e) => setSearchInput(e.target.value)}
                placeholder="筛选当前目录文件名…"
                className="prism-input h-9 pl-8 pr-8 text-base sm:text-xs"
              />
              {searchInput && (
                <button
                  type="button"
                  onClick={() => {
                    setSearchInput('')
                    setDebouncedSearch('')
                  }}
                  aria-label="清空搜索词"
                  className="absolute right-2 top-1/2 -translate-y-1/2 w-6 h-6 rounded-md inline-flex items-center justify-center cursor-pointer"
                  style={{ color: 'var(--text-secondary)' }}
                >
                  <X className="w-3.5 h-3.5" />
                </button>
              )}
            </div>
          </div>
        </div>

        {/* Error State */}
        {loadError && !listData ? (
          <div className="p-6">
            <div
              role="alert"
              className="rounded-2xl p-5 flex flex-col sm:flex-row sm:items-center justify-between gap-4 text-xs leading-relaxed"
              style={{
                backgroundColor: 'var(--danger-soft)',
                border: '1px solid var(--danger-border)',
              }}
            >
              <div className="flex items-start gap-3">
                <AlertTriangle className="w-5 h-5 shrink-0 mt-0.5" style={{ color: 'var(--danger)' }} />
                <div className="space-y-1">
                  <div className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                    无法读取 115 网盘文件列表
                  </div>
                  <div style={{ color: 'var(--text-secondary)' }}>
                    {getPrivacySafeErrorMessage(loadError, '加载云端目录失败，请重试', privacyMode)}
                  </div>
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-2 shrink-0">
                {onRequestQrAuth && (
                  <button
                    type="button"
                    onClick={onRequestQrAuth}
                    className="prism-btn-secondary h-9 px-3.5 rounded-xl text-xs inline-flex items-center gap-1.5"
                  >
                    <QrCode className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                    检查 115 扫码授权
                  </button>
                )}
                <button
                  type="button"
                  disabled={loading}
                  onClick={() => void loadFiles(currentCrumb.cid, onlyArchives, 0, false)}
                  className="prism-btn-primary h-9 min-w-[104px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5"
                >
                  <RefreshCw
                    data-loading-spinner={loading ? 'true' : undefined}
                    className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`}
                  />
                  <span>{loading ? '重试中…' : '立即重试'}</span>
                </button>
              </div>
            </div>
          </div>
        ) : loading && !listData ? (
          /* Initial Structural Skeleton */
          <div className="divide-y" style={{ borderColor: 'var(--border-subtle)' }} aria-busy="true" aria-label="正在加载网盘目录">
            {[1, 2, 3, 4, 5, 6].map((n) => (
              <div key={n} className="p-4 flex items-center justify-between gap-4" style={{ borderColor: 'var(--border-subtle)' }}>
                <div className="flex items-center gap-3 flex-1 min-w-0">
                  <div className="prism-skeleton w-5 h-5 rounded-md shrink-0" />
                  <div className="space-y-1.5 flex-1">
                    <div className="prism-skeleton h-4 w-2/3 max-w-md" />
                    <div className="prism-skeleton h-3 w-32" />
                  </div>
                </div>
                <div className="prism-skeleton h-8 w-24 rounded-lg shrink-0" />
              </div>
            ))}
          </div>
        ) : filteredItems.length === 0 ? (
          /* Empty State */
          <div className="p-12 text-center space-y-2.5">
            <div className="text-xs sm:text-sm" style={{ color: 'var(--text-secondary)' }}>
              {debouncedSearch
                ? `当前目录未找到匹配「${searchInput.trim()}」的文件`
                : onlyArchives
                ? '当前目录暂无压缩包或子目录'
                : '当前目录为空'}
            </div>
            <div className="flex items-center justify-center gap-2">
              {debouncedSearch && (
                <button
                  type="button"
                  onClick={() => {
                    setSearchInput('')
                    setDebouncedSearch('')
                  }}
                  className="prism-btn-secondary h-8 px-3 rounded-lg text-xs"
                >
                  清空搜索词
                </button>
              )}
              {onlyArchives && (
                <button
                  type="button"
                  onClick={() => setOnlyArchives(false)}
                  className="prism-btn-secondary h-8 px-3 rounded-lg text-xs"
                >
                  显示全部文件
                </button>
              )}
            </div>
          </div>
        ) : (
          <>
            {/* Desktop Fixed-Column Header (>= lg) */}
            <div
              className="hidden lg:grid items-center gap-4 px-5 py-2.5 text-xs font-medium whitespace-nowrap"
              style={{
                gridTemplateColumns: 'minmax(0, 1fr) 112px 176px 144px',
                backgroundColor: 'var(--bg-subtle)',
                color: 'var(--text-secondary)',
                borderBottom: '1px solid var(--border-subtle)',
              }}
            >
              <span>名称与类型</span>
              <span className="text-right">大小</span>
              <span>状态 / 支持度</span>
              <span className="text-right">操作</span>
            </div>

            {/* Desktop Rows (>= lg) */}
            <div className="hidden lg:block divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
              {filteredItems.map((item) => {
                const displayName = privacyMode ? maskResourceName(item.name) : item.name
                return (
                  <div
                    key={`${item.file_id || item.pick_code || item.name}`}
                    className="grid items-center gap-4 px-5 py-3.5 prism-row-hover"
                    style={{
                      gridTemplateColumns: 'minmax(0, 1fr) 112px 176px 144px',
                      borderColor: 'var(--border-subtle)',
                    }}
                  >
                    <div className="min-w-0">
                      {item.is_dir ? (
                        <button
                          type="button"
                          disabled={loading}
                          onClick={() => handleEnterDirectory(item)}
                          className="flex items-center gap-2.5 min-w-0 max-w-full text-left cursor-pointer group disabled:opacity-50 disabled:cursor-not-allowed"
                        >
                          <Folder className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
                          <span
                            className="text-sm font-medium truncate group-hover:underline"
                            style={{ color: 'var(--text-primary)' }}
                          >
                            {displayName}
                          </span>
                        </button>
                      ) : (
                        <div className="flex items-start gap-2.5 min-w-0">
                          {item.is_archive ? (
                            <FileArchive
                              className="w-4 h-4 shrink-0 mt-0.5"
                              style={{ color: item.extractable ? 'var(--info)' : 'var(--warning)' }}
                            />
                          ) : (
                            <File
                              className="w-4 h-4 shrink-0 mt-0.5"
                              style={{ color: 'var(--text-muted)' }}
                            />
                          )}
                          <div className="min-w-0">
                            <div
                              className="text-sm font-medium break-all leading-snug"
                              style={{ color: 'var(--text-primary)' }}
                            >
                              {displayName}
                            </div>
                            {item.updated_text && (
                              <div
                                className="mt-0.5 text-xs font-mono tabular-nums inline-flex items-center gap-1"
                                style={{ color: 'var(--text-muted)' }}
                              >
                                <Clock className="w-3 h-3 shrink-0" />
                                {item.updated_text}
                              </div>
                            )}
                          </div>
                        </div>
                      )}
                    </div>

                    <div
                      className="text-xs font-mono tabular-nums text-right whitespace-nowrap"
                      style={{ color: 'var(--text-secondary)' }}
                    >
                      {item.is_dir ? '—' : item.size_text}
                    </div>

                    <div className="min-w-0">{renderStatusBadge(item)}</div>

                    <div className="flex justify-end shrink-0 whitespace-nowrap">
                      {renderRowAction(item, false)}
                    </div>
                  </div>
                )
              })}
            </div>

            {/* Mobile & Tablet Stacked Cards (< lg) */}
            <div className="lg:hidden divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
              {filteredItems.map((item) => {
                const displayName = privacyMode ? maskResourceName(item.name) : item.name
                return (
                  <div
                    key={`m-${item.file_id || item.pick_code || item.name}`}
                    className="p-4 space-y-3"
                    style={{ borderColor: 'var(--border-subtle)' }}
                  >
                    <div className="flex items-start justify-between gap-2.5">
                      <div className="flex items-start gap-2.5 min-w-0 flex-1">
                        {item.is_dir ? (
                          <Folder className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--accent)' }} />
                        ) : item.is_archive ? (
                          <FileArchive
                            className="w-4 h-4 shrink-0 mt-0.5"
                            style={{ color: item.extractable ? 'var(--info)' : 'var(--warning)' }}
                          />
                        ) : (
                          <File className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--text-muted)' }} />
                        )}
                        <div className="min-w-0 space-y-1">
                          {item.is_dir ? (
                            <button
                              type="button"
                              disabled={loading}
                              onClick={() => handleEnterDirectory(item)}
                              className="block text-left text-sm font-medium break-all cursor-pointer hover:underline disabled:opacity-50 disabled:cursor-not-allowed"
                              style={{ color: 'var(--text-primary)' }}
                            >
                              {displayName}
                            </button>
                          ) : (
                            <div
                              className="text-sm font-medium break-all leading-snug"
                              style={{ color: 'var(--text-primary)' }}
                            >
                              {displayName}
                            </div>
                          )}
                          <div
                            className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs font-mono tabular-nums"
                            style={{ color: 'var(--text-secondary)' }}
                          >
                            <span>{item.is_dir ? '文件夹' : item.size_text}</span>
                            {item.updated_text && <span>{item.updated_text}</span>}
                          </div>
                        </div>
                      </div>
                      <div className="shrink-0">{renderStatusBadge(item)}</div>
                    </div>

                    {item.is_split_archive && item.extract_block_reason && (
                      <p className="text-xs leading-relaxed" style={{ color: 'var(--warning)' }}>
                        {privacyMode
                          ? '当前压缩包不可直接在线解压（不支持分卷压缩包）'
                          : item.extract_block_reason}
                      </p>
                    )}

                    <div>{renderRowAction(item, true)}</div>
                  </div>
                )
              })}
            </div>

            {/* Load More Pagination */}
            {listData?.has_more && (
              <div
                className="px-5 py-3.5 flex justify-center"
                style={{ borderTop: '1px solid var(--border-subtle)' }}
              >
                <button
                  type="button"
                  disabled={loading || loadingMore}
                  onClick={() => void loadFiles(currentCrumb.cid, onlyArchives, items.length, true)}
                  className="prism-btn-secondary h-9 min-w-[140px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-50"
                >
                  {loadingMore && (
                    <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin" />
                  )}
                  <span>{loadingMore ? '加载中…' : '加载更多文件'}</span>
                </button>
              </div>
            )}
          </>
        )}
      </section>

      {/* Single-Layer Online Extract Drawer */}
      <CloudExtractDrawer
        open={drawerOpen}
        file={drawerFile}
        currentDirPath={currentCrumb.fullPath}
        initialActiveTask={drawerInitialActiveTask}
        extractConfig={extractConfig}
        onClose={handleDrawerClose}
        onNavigateToCookieSettings={onOpenCookieSettings}
        onTaskStateChange={handleDrawerTaskStateChange}
        onRefreshConfig={loadExtractMeta}
      />
    </div>
  )
}
