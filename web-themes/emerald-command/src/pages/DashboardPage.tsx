import React, { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  CheckCircle2,
  AlertTriangle,
  HardDrive,
  Ticket,
  FolderOpen,
  QrCode,
  ArrowRight,
  X,
  Loader2,
  ExternalLink,
  History,
  Trash2,
  RefreshCw,
  DownloadCloud,
  ListTodo,
  Cloud,
  Send,
  Bot,
  Activity,
  Settings,
} from 'lucide-react'
import { toast } from 'sonner'
import { motion } from 'motion/react'
import {
  api,
  getCachedStatus,
  getCachedTasks,
  setCachedStatus,
  setCachedTasks,
  type OperationRecord,
  type QrSession,
  type StatusResponse,
  type TaskCounts,
  type TgStatus,
} from '@shared/api/client'
import {
  scrollToSettingAnchor,
  type RouteTab,
  type SettingsSection,
  type TaskFilter,
} from '@shared/hooks/useUrlRouter'
import {
  maskAccount,
  maskPath,
  maskText,
  maskUid,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { DangerConfirmModal } from '@shared/components/DangerConfirmModal'
import { LockedControlGuard } from '@shared/components/LockedControlGuard'
import { QrSafeFrame } from '@shared/components/QrSafeFrame'
import { OVERLAY_PRIORITY, useOverlayLayer } from '@shared/hooks/useOverlayLayer'
import { RefreshControlBar } from '../components/RefreshControlBar'

interface Props {
  onNavigate: (
    tab: RouteTab,
    section?: SettingsSection,
    replace?: boolean,
    taskFilter?: TaskFilter,
  ) => void
  qrTriggerCount?: number
  docsEnabled?: boolean
}

function getSourceStyle(source: string) {
  if (source === 'Web') {
    return { bg: 'var(--accent-soft)', fg: 'var(--accent-ink)', border: 'var(--accent-border)' }
  }
  if (source === 'TG') {
    return { bg: 'var(--info-soft)', fg: 'var(--info)', border: 'var(--info-border)' }
  }
  if (source === 'API') {
    return { bg: 'var(--warning-soft)', fg: 'var(--warning)', border: 'var(--warning-border)' }
  }
  return { bg: 'var(--bg-subtle)', fg: 'var(--text-secondary)', border: 'var(--border-subtle)' }
}

function getTgBadge(tg?: TgStatus, privacyMode = false) {
  const st = tg?.state || 'unconfigured'
  switch (st) {
    case 'running':
      return {
        label: tg?.bot_username
          ? `在线 · ${privacyMode ? maskAccount(tg.bot_username) : tg.bot_username}`
          : 'Bot 在线',
        dot: 'var(--success)',
        bg: 'var(--success-soft)',
        fg: 'var(--success)',
        border: 'var(--success-border)',
      }
    case 'starting':
      return {
        label: '启动中',
        dot: 'var(--info)',
        bg: 'var(--info-soft)',
        fg: 'var(--info)',
        border: 'var(--info-border)',
      }
    case 'error':
      return {
        label: '运行异常',
        dot: 'var(--danger)',
        bg: 'var(--danger-soft)',
        fg: 'var(--danger)',
        border: 'var(--danger-border)',
      }
    case 'stopped':
      return {
        label: '已停止',
        dot: 'var(--warning)',
        bg: 'var(--warning-soft)',
        fg: 'var(--warning)',
        border: 'var(--warning-border)',
      }
    case 'disabled':
      return {
        label: '纯 Web 模式',
        dot: 'var(--text-muted)',
        bg: 'var(--bg-subtle)',
        fg: 'var(--text-secondary)',
        border: 'var(--border-strong)',
      }
    default:
      return {
        label: '未配置 Bot',
        dot: 'var(--warning)',
        bg: 'var(--warning-soft)',
        fg: 'var(--warning)',
        border: 'var(--warning-border)',
      }
  }
}

function DashboardSkeleton() {
  return (
    <div className="space-y-4" aria-busy="true" aria-label="正在加载运行总览">
      {/* KPI 4-cell skeleton */}
      <div
        className="rounded-xl overflow-hidden grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-px"
        style={{
          backgroundColor: 'var(--border-subtle)',
          border: '1px solid var(--border-strong)',
          boxShadow: 'var(--card-shadow)',
        }}
      >
        {[1, 2, 3, 4].map((n) => (
          <div key={n} className="p-4 space-y-2.5" style={{ backgroundColor: 'var(--bg-surface)' }}>
            <div className="h-3.5 w-28 rounded animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
            <div className="text-xl font-bold tabular-nums" style={{ color: 'var(--text-muted)' }}>
              —
            </div>
            <div className="h-1.5 w-full rounded-full animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
          </div>
        ))}
      </div>

      {/* Refresh bar skeleton */}
      <div
        className="h-12 rounded-xl animate-pulse"
        style={{ backgroundColor: 'var(--bg-surface)', border: '1px solid var(--border-strong)' }}
      />

      {/* Middle 2-column skeleton */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
        <div
          className="em-panel rounded-xl lg:col-span-7 space-y-3"
          style={{ minHeight: '220px' }}
        >
          <div className="h-4 w-32 rounded animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
          <div className="h-20 w-full rounded-lg animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
          <div className="h-9 w-full rounded-lg animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
        </div>
        <div
          className="em-panel rounded-xl lg:col-span-5 space-y-3"
          style={{ minHeight: '220px' }}
        >
          <div className="h-4 w-36 rounded animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
          <div className="h-16 w-full rounded-lg animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
          <div className="h-8 w-44 rounded-lg animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
        </div>
      </div>

      {/* Audit table skeleton */}
      <div className="em-table-shell rounded-xl p-4 space-y-2.5">
        <div className="h-4 w-40 rounded animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
        {[1, 2, 3].map((row) => (
          <div key={row} className="h-9 w-full rounded animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
        ))}
      </div>
    </div>
  )
}

export default function DashboardPage({
  onNavigate,
  qrTriggerCount = 0,
  docsEnabled,
}: Props) {
  const { privacyMode } = usePrivacyMode()
  const initialCache = getCachedStatus()
  const initialTasks = getCachedTasks()

  const [data, setData] = useState<StatusResponse | null>(initialCache)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [rateLimitedNotice, setRateLimitedNotice] = useState<string | null>(
    initialCache?.rate_limited ? initialCache.error || '115 接口触发频率限制，已保留缓存数据' : null,
  )
  const [tgStatus, setTgStatus] = useState<TgStatus | undefined>(initialCache?.tg_status)
  const [restartingTg, setRestartingTg] = useState(false)
  const [taskCounts, setTaskCounts] = useState<TaskCounts>(
    initialTasks?.counts || { all: 0, run: 0, retry: 0, done: 0, fail: 0 },
  )
  const [loading, setLoading] = useState(!initialCache)
  const [ops, setOps] = useState<OperationRecord[]>(
    Array.isArray(initialCache?.recent_operations) ? initialCache!.recent_operations! : [],
  )
  const [opsLoading, setOpsLoading] = useState(false)

  // Request sequence guards prevent stale async overwrite
  const statusSeqRef = useRef(0)
  const opsSeqRef = useRef(0)
  const userEditedQuickPathRef = useRef(false)

  // Inline Quick Dispatch state
  const [quickLinks, setQuickLinks] = useState('')
  const [quickPath, setQuickPath] = useState(initialCache?.default_save_path || '')
  const [quickSubmitting, setQuickSubmitting] = useState(false)

  // QR modal state (recursive setTimeout + monotonic pollGenRef prevents overlapping polls)
  const [qrOpen, setQrOpen] = useState(false)
  const [qrSession, setQrSession] = useState<QrSession | null>(null)
  const [qrLoading, setQrLoading] = useState(false)
  const [qrError, setQrError] = useState<string | null>(null)
  const pollTimerRef = useRef<number | null>(null)
  const pollGenRef = useRef(0)
  const qrDialogRef = useRef<HTMLDivElement | null>(null)

  // Structured confirmations
  const [confirmClearOps, setConfirmClearOps] = useState(false)
  const [clearingOps, setClearingOps] = useState(false)
  const [confirmReauth, setConfirmReauth] = useState(false)

  const goConfigureAppId = () => {
    onNavigate('settings', 'core')
    scrollToSettingAnchor('app-id-115')
  }

  const loadTelemetry = async (force = false) => {
    const seq = ++statusSeqRef.current
    setLoading(true)
    setLoadError(null)
    try {
      const [statusRes, tasksRes] = await Promise.all([
        api.status(force),
        api.listTasks('all', 50).catch(() => null),
      ])
      if (seq !== statusSeqRef.current) return

      if (statusRes.rate_limited) {
        setRateLimitedNotice(
          statusRes.error || '115 开放平台触发接口限流，当前保留上次缓存快照，建议稍后再手动刷新。',
        )
        // Preserve previous cached account/storage/quota if rate-limited response omitted them
        setData((prev) => {
          const merged: StatusResponse = prev
            ? {
                ...prev,
                ...statusRes,
                authorized: statusRes.authorized || prev.authorized,
                account: statusRes.account ?? prev.account,
                quota: statusRes.quota ?? prev.quota,
                storage: statusRes.storage ?? prev.storage,
                categories:
                  statusRes.categories && statusRes.categories.length > 0
                    ? statusRes.categories
                    : prev.categories,
                recent_operations:
                  Array.isArray(statusRes.recent_operations) && statusRes.recent_operations.length > 0
                    ? statusRes.recent_operations
                    : prev.recent_operations,
                cached: true,
              }
            : statusRes
          setCachedStatus(merged)
          return merged
        })
      } else {
        setRateLimitedNotice(null)
        setCachedStatus(statusRes)
        setData(statusRes)
      }

      if (!userEditedQuickPathRef.current && !quickPath && statusRes.default_save_path) {
        setQuickPath(statusRes.default_save_path)
      }
      if (statusRes.tg_status) {
        setTgStatus(statusRes.tg_status)
      } else {
        api
          .tgStatus()
          .then((t) => {
            if (seq === statusSeqRef.current) setTgStatus(t)
          })
          .catch(() => {})
      }
      if (Array.isArray(statusRes.recent_operations)) {
        setOps(statusRes.recent_operations)
      }
      if (tasksRes) {
        setCachedTasks(tasksRes)
        setTaskCounts(tasksRes.counts)
      }
    } catch (err: any) {
      if (seq !== statusSeqRef.current) return
      const msg = err?.message || '获取控制台状态失败'
      setLoadError(msg)
      toast.error(msg)
    } finally {
      if (seq === statusSeqRef.current) {
        setLoading(false)
      }
    }
  }

  const loadOpsOnly = async () => {
    const seq = ++opsSeqRef.current
    setOpsLoading(true)
    try {
      const [opsRes, tasksRes] = await Promise.all([
        api.operations(15),
        api.listTasks('all', 50).catch(() => null),
      ])
      if (seq !== opsSeqRef.current) return
      const items = opsRes.items || []
      setOps(items)
      const cur = getCachedStatus()
      if (cur) setCachedStatus({ ...cur, recent_operations: items })
      if (tasksRes) {
        setCachedTasks(tasksRes)
        setTaskCounts(tasksRes.counts)
      }
    } catch {
      // silent background refresh
    } finally {
      if (seq === opsSeqRef.current) {
        setOpsLoading(false)
      }
    }
  }

  const handleRestartTg = async () => {
    if (restartingTg) return
    setRestartingTg(true)
    try {
      const next = await api.tgRestart()
      setTgStatus(next)
      const cur = getCachedStatus()
      if (cur) setCachedStatus({ ...cur, tg_status: next })
      toast.success(`Telegram Bot 热重启已提交（当前状态：${next.state}）`)
    } catch (err: any) {
      toast.error(err?.message || '热重启 Telegram Bot 失败')
    } finally {
      setRestartingTg(false)
    }
  }

  const executeClearOps = async () => {
    setClearingOps(true)
    try {
      await api.clearOperations()
      setOps([])
      const cur = getCachedStatus()
      if (cur) setCachedStatus({ ...cur, recent_operations: [] })
      setConfirmClearOps(false)
      toast.success('已清空近期操作审计记录')
    } catch (err: any) {
      toast.error(err?.message || '清空失败')
    } finally {
      setClearingOps(false)
    }
  }

  const handleQuickSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (quickSubmitting) return
    if (data && !data.authorized) {
      toast.error('请先完成 115 开放平台授权后再投递任务')
      return
    }
    if (!quickLinks.trim()) {
      toast.error('请先粘贴 magnet / ed2k / 迅雷链接')
      return
    }
    setQuickSubmitting(true)
    try {
      const res = await api.submitDownload({
        raw_text: quickLinks.trim(),
        save_path: quickPath.trim() || undefined,
        notify_tg: Boolean(data?.notify_tg_on_web_download),
        remember_path: true,
      })
      toast.success(`已投递 ${res.accepted_count} 条任务至 ${maskPath(res.target_display_path, privacyMode)}`)
      setQuickLinks('')
      void loadOpsOnly()
    } catch (err: any) {
      toast.error(err?.message || '快速投递失败')
    } finally {
      setQuickSubmitting(false)
    }
  }

  const stopQrPolling = () => {
    pollGenRef.current += 1
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current)
      pollTimerRef.current = null
    }
  }

  const scheduleQrPoll = (sessionId: string, gen: number) => {
    pollTimerRef.current = window.setTimeout(async () => {
      if (gen !== pollGenRef.current) return
      try {
        const st = await api.qrStatus(sessionId)
        if (gen !== pollGenRef.current) return
        setQrSession(st)
        if (st.status === 'authorized') {
          stopQrPolling()
          toast.success('115 开放平台扫码授权成功')
          window.setTimeout(() => {
            setQrOpen(false)
            void loadTelemetry(true)
          }, 700)
          return
        }
        if (st.status === 'expired' || st.status === 'error' || st.status === 'cancelled') {
          stopQrPolling()
          return
        }
        scheduleQrPoll(sessionId, gen)
      } catch (err: any) {
        if (gen !== pollGenRef.current) return
        stopQrPolling()
        setQrError(err?.message || '轮询扫码状态失败，请重新生成二维码')
      }
    }, 2000)
  }

  const beginQrFlow = async () => {
    stopQrPolling()
    const gen = pollGenRef.current
    setQrOpen(true)
    setQrLoading(true)
    setQrError(null)
    setQrSession(null)
    try {
      const res = await api.qrStart()
      if (gen !== pollGenRef.current) return
      setQrSession(res)
      scheduleQrPoll(res.session_id, gen)
    } catch (err: any) {
      if (gen !== pollGenRef.current) return
      const msg = err?.message || '生成二维码失败，请检查 115 AppID 配置与网络'
      setQrError(msg)
      toast.error(msg)
    } finally {
      if (gen === pollGenRef.current) {
        setQrLoading(false)
      }
    }
  }

  const requestQrAuth = () => {
    if (data && !data.authorized && data.can_qr_auth === false) {
      toast.info('尚未配置 115 AppID，正在前往核心凭证设置…')
      goConfigureAppId()
      return
    }
    if (data?.authorized) {
      setConfirmReauth(true)
    } else {
      void beginQrFlow()
    }
  }

  const closeQr = () => {
    stopQrPolling()
    if (qrSession?.session_id && (qrSession.status === 'waiting' || qrSession.status === 'scanned')) {
      api.qrCancel(qrSession.session_id).catch(() => {})
    }
    setQrOpen(false)
  }

  const prevQrTrigger = useRef(qrTriggerCount)
  useEffect(() => {
    if (qrTriggerCount > prevQrTrigger.current) {
      prevQrTrigger.current = qrTriggerCount
      requestQrAuth()
    }
  }, [qrTriggerCount])

  useOverlayLayer(qrOpen, closeQr, {
    priority: OVERLAY_PRIORITY.MODAL,
    containerRef: qrDialogRef,
  })

  useEffect(() => {
    if (getCachedStatus()) {
      if (!initialCache?.tg_status) {
        api.tgStatus().then((t) => setTgStatus(t)).catch(() => {})
      }
      void loadOpsOnly()
    } else {
      void loadTelemetry(false)
    }
    return () => stopQrPolling()
  }, [])

  // First-load equal-structure skeleton (never falsely reports unauthorized!)
  if (!data && loading) {
    return <DashboardSkeleton />
  }

  // First-load failure card with explicit retry
  if (!data && !loading && loadError) {
    return (
      <div
        role="alert"
        className="em-panel rounded-2xl max-w-lg mx-auto my-8 space-y-4 text-center"
        style={{ borderColor: 'var(--danger-border)' }}
      >
        <div
          className="w-11 h-11 rounded-xl mx-auto flex items-center justify-center"
          style={{ backgroundColor: 'var(--danger-soft)', color: 'var(--danger)' }}
        >
          <AlertTriangle className="w-5 h-5" />
        </div>
        <div className="space-y-1.5">
          <h1 className="text-base font-semibold" style={{ color: 'var(--text-primary)' }}>
            运行总览加载失败
          </h1>
          <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
            {privacyMode ? maskText(loadError) : loadError}
          </p>
        </div>
        <div className="flex justify-center">
          <button
            type="button"
            onClick={() => void loadTelemetry(true)}
            className="em-btn-primary h-9 min-w-[116px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            立即重试
          </button>
        </div>
      </div>
    )
  }

  const storagePct =
    data?.storage && data.storage.total_bytes > 0
      ? Math.min(100, Math.round((data.storage.used_bytes / data.storage.total_bytes) * 100))
      : 0

  const quotaPct =
    data?.quota && data.quota.total > 0
      ? Math.min(100, Math.round((data.quota.surplus / data.quota.total) * 100))
      : 0

  const flatCategories = (data?.categories || []).flatMap((cat) =>
    (cat.path_map || []).map((pm) => {
      const catLabel = privacyMode ? maskAccount(cat.display_name) : cat.display_name
      const subLabel = privacyMode ? maskAccount(pm.name) : pm.name
      return {
        key: `${cat.name}-${pm.path}`,
        label: catLabel + (pm.name && pm.name !== cat.display_name ? ` / ${subLabel}` : ''),
        path: pm.path,
      }
    }),
  )

  const activeTg = tgStatus || data?.tg_status
  const tgMeta = getTgBadge(activeTg, privacyMode)
  const showTgAlert = activeTg?.state === 'error' || activeTg?.state === 'stopped'
  const isUnauthorized = Boolean(data && !data.authorized)
  const canQrAuth = data?.can_qr_auth !== false

  const qrFrameState: 'loading' | 'ready' | 'error' = qrLoading
    ? 'loading'
    : qrError || qrSession?.status === 'expired' || qrSession?.status === 'error'
    ? 'error'
    : qrSession?.qr_data_url
    ? 'ready'
    : 'loading'

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.16, ease: [0.23, 1, 0.32, 1] }}
      className="space-y-4"
    >
      {/* Actionable TG Bot Error/Stopped Alert Banner */}
      {showTgAlert && (
        <div
          role="alert"
          className="rounded-xl px-4 py-3 flex flex-wrap items-center justify-between gap-3 text-xs"
          style={{
            backgroundColor: 'var(--danger-soft)',
            border: '1px solid var(--danger-border)',
            color: 'var(--danger)',
          }}
        >
          <div className="flex items-start gap-2.5 min-w-0 flex-1">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
            <div className="space-y-0.5 min-w-0">
              <div className="font-semibold">
                Telegram Bot {activeTg?.state === 'error' ? '运行异常' : '已停止运行'}
              </div>
              {activeTg?.last_error && (
                <div className="break-all leading-relaxed" style={{ color: 'var(--text-primary)' }}>
                  {privacyMode ? maskText(activeTg.last_error) : activeTg.last_error}
                </div>
              )}
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <button
              type="button"
              disabled={restartingTg}
              onClick={() => void handleRestartTg()}
              className="em-btn-secondary h-8 min-w-[96px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
            >
              <RefreshCw
                data-loading-spinner={restartingTg ? 'true' : undefined}
                className={`w-3.5 h-3.5 shrink-0 ${restartingTg ? 'animate-spin' : ''}`}
                style={{ color: 'var(--accent)' }}
              />
              <span>{restartingTg ? '重启中…' : '热重启 Bot'}</span>
            </button>
            <button
              type="button"
              onClick={() => {
                onNavigate('settings', 'core')
                scrollToSettingAnchor('tg-bot')
              }}
              className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
            >
              <Settings className="w-3.5 h-3.5 shrink-0" />
              <span>前往设置</span>
            </button>
          </div>
        </div>
      )}

      {/* 115 Rate-Limited Preservation Banner */}
      {rateLimitedNotice && (
        <div
          role="status"
          className="rounded-xl px-4 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs"
          style={{
            backgroundColor: 'var(--warning-soft)',
            border: '1px solid var(--warning-border)',
            color: 'var(--warning)',
          }}
        >
          <div className="flex items-center gap-2 min-w-0">
            <AlertTriangle className="w-4 h-4 shrink-0" />
            <span className="leading-relaxed">
              {privacyMode ? maskText(rateLimitedNotice) : rateLimitedNotice}
            </span>
          </div>
          <span className="text-xs font-medium shrink-0">已沿用上次缓存</span>
        </div>
      )}

      {/* Compact Single-Row 4-Cell Precision KPI Strip (gap-px produces crisp 2x2 & 1x4 dividers) */}
      <section
        aria-label="核心运行指标"
        aria-busy={loading}
        className="rounded-xl overflow-hidden grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-px"
        style={{
          backgroundColor: 'var(--border-subtle)',
          border: '1px solid var(--border-strong)',
          boxShadow: 'var(--card-shadow)',
        }}
      >
        {/* KPI 1: 115 Storage */}
        <div className="p-3.5 sm:p-4 space-y-2" style={{ backgroundColor: 'var(--bg-surface)' }}>
          <div className="flex items-center justify-between text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
            <span>115 网盘可用空间</span>
            <HardDrive className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
          </div>
          {data?.storage ? (
            <>
              <div className="flex items-baseline justify-between gap-2">
                <span className="text-xl font-bold tracking-tight tabular-nums" style={{ color: 'var(--text-primary)' }}>
                  {data.storage.remain}
                </span>
                <span className="text-xs tabular-nums" style={{ color: 'var(--text-muted)' }}>
                  {data.storage.used} / {data.storage.total}
                </span>
              </div>
              <div className="w-full h-1.5 rounded-full overflow-hidden" style={{ backgroundColor: 'var(--bg-subtle)' }}>
                <div
                  className="h-full rounded-full transition-[width] duration-300"
                  style={{
                    width: `${storagePct}%`,
                    backgroundColor: storagePct > 90 ? 'var(--warning)' : 'var(--accent)',
                  }}
                />
              </div>
            </>
          ) : (
            <div className="text-sm font-semibold tabular-nums py-1" style={{ color: 'var(--text-muted)' }}>
              {loading ? '—' : '暂无容量数据'}
            </div>
          )}
        </div>

        {/* KPI 2: Offline Quota */}
        <div className="p-3.5 sm:p-4 space-y-2" style={{ backgroundColor: 'var(--bg-surface)' }}>
          <div className="flex items-center justify-between text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
            <span>离线下载配额余量</span>
            <Ticket className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--info)' }} />
          </div>
          {data?.quota ? (
            <>
              <div className="flex items-baseline justify-between gap-2">
                <span className="text-xl font-bold tracking-tight tabular-nums" style={{ color: 'var(--accent-ink)' }}>
                  {data.quota.surplus}
                </span>
                <span className="text-xs tabular-nums" style={{ color: 'var(--text-muted)' }}>
                  已用 {data.quota.used} / 共 {data.quota.total}
                </span>
              </div>
              <div className="w-full h-1.5 rounded-full overflow-hidden" style={{ backgroundColor: 'var(--bg-subtle)' }}>
                <div
                  className="h-full rounded-full transition-[width] duration-300"
                  style={{
                    width: `${quotaPct}%`,
                    backgroundColor: quotaPct < 15 ? 'var(--danger)' : 'var(--info)',
                  }}
                />
              </div>
            </>
          ) : (
            <div className="text-sm font-semibold tabular-nums py-1" style={{ color: 'var(--text-muted)' }}>
              {loading ? '—' : '暂无配额数据'}
            </div>
          )}
        </div>

        {/* KPI 3: Bot & Runtime Policy */}
        <div className="p-3.5 sm:p-4 space-y-2" style={{ backgroundColor: 'var(--bg-surface)' }}>
          <div className="flex items-center justify-between text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
            <span>Bot 与自动策略</span>
            <Bot className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
          </div>
          <div className="flex items-center gap-2">
            <span
              className="inline-flex items-center gap-1.5 text-xs font-semibold px-2 py-0.5 rounded-full truncate"
              style={{
                backgroundColor: tgMeta.bg,
                color: tgMeta.fg,
                border: `1px solid ${tgMeta.border}`,
              }}
            >
              <span className="w-1.5 h-1.5 rounded-full shrink-0" style={{ backgroundColor: tgMeta.dot }} />
              <span className="truncate">{tgMeta.label}</span>
            </span>
          </div>
          <div className="flex items-center justify-between gap-2 text-xs tabular-nums" style={{ color: 'var(--text-muted)' }}>
            <span>重试：{data?.auto_retry_enabled ? data.retry_max_wait_label || '开启' : '关闭'}</span>
            <button
              type="button"
              onClick={() => onNavigate('settings', 'general')}
              className="hover:underline font-medium"
              style={{ color: 'var(--accent-ink)' }}
            >
              通知：{data?.notify_tg_on_web_download ? '开' : '关'}
            </button>
          </div>
        </div>

        {/* KPI 4: Queue Summary (click any status to jump straight into filtered TasksPage) */}
        <div className="p-3.5 sm:p-4 space-y-2" style={{ backgroundColor: 'var(--bg-surface)' }}>
          <div className="flex items-center justify-between text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
            <span>统一任务队列汇总</span>
            <button
              type="button"
              onClick={() => onNavigate('tasks', undefined, false, 'all')}
              className="inline-flex items-center gap-0.5 text-xs font-medium hover:underline"
              style={{ color: 'var(--accent-ink)' }}
            >
              查看 <ArrowRight className="w-3 h-3" />
            </button>
          </div>
          <div className="grid grid-cols-4 gap-1.5 tabular-nums">
            <button
              type="button"
              onClick={() => onNavigate('tasks', undefined, false, 'run')}
              className="rounded-lg px-1.5 py-1 text-center transition-transform active:scale-[0.96] cursor-pointer"
              style={{ backgroundColor: 'var(--info-soft)', color: 'var(--info)', border: '1px solid var(--info-border)' }}
              title="筛选进行中的任务"
            >
              <div className="text-xs font-bold">{taskCounts.run ?? 0}</div>
              <div className="text-[11px]">进行</div>
            </button>
            <button
              type="button"
              onClick={() => onNavigate('tasks', undefined, false, 'retry')}
              className="rounded-lg px-1.5 py-1 text-center transition-transform active:scale-[0.96] cursor-pointer"
              style={{ backgroundColor: 'var(--warning-soft)', color: 'var(--warning)', border: '1px solid var(--warning-border)' }}
              title="筛选待重试的任务"
            >
              <div className="text-xs font-bold">{taskCounts.retry ?? 0}</div>
              <div className="text-[11px]">重试</div>
            </button>
            <button
              type="button"
              onClick={() => onNavigate('tasks', undefined, false, 'done')}
              className="rounded-lg px-1.5 py-1 text-center transition-transform active:scale-[0.96] cursor-pointer"
              style={{ backgroundColor: 'var(--success-soft)', color: 'var(--success)', border: '1px solid var(--success-border)' }}
              title="筛选已完成的任务"
            >
              <div className="text-xs font-bold">{taskCounts.done ?? 0}</div>
              <div className="text-[11px]">完成</div>
            </button>
            <button
              type="button"
              onClick={() => onNavigate('tasks', undefined, false, 'fail')}
              className="rounded-lg px-1.5 py-1 text-center transition-transform active:scale-[0.96] cursor-pointer"
              style={{ backgroundColor: 'var(--danger-soft)', color: 'var(--danger)', border: '1px solid var(--danger-border)' }}
              title="直达已失败任务列表 (?tab=tasks&filter=fail)"
            >
              <div className="text-xs font-bold">{taskCounts.fail ?? 0}</div>
              <div className="text-[11px]">失败</div>
            </button>
          </div>
        </div>
      </section>

      {/* Refresh Control Bar (Manual Default, Absolute Timestamp Countdown, 5s Cooldown) */}
      <RefreshControlBar
        storageKey="tg115_refresh_dashboard"
        defaultIntervalSec={0}
        updatedText={data?.updated_text || data?.server_time}
        cached={data?.cached}
        loading={loading}
        onForceRefresh={() => loadTelemetry(true)}
      />

      {/* Middle 2-Column Operational Area: Quick Dispatch + 115 Account / QR Card */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
        {/* Left: Quick Dispatch Workbench */}
        <section className="em-panel rounded-xl lg:col-span-7 flex flex-col justify-between gap-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-semibold flex items-center gap-2" style={{ color: 'var(--text-primary)' }}>
              <DownloadCloud className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
              快速磁力投递台
            </h2>
            <button
              type="button"
              onClick={() => onNavigate('download')}
              className="text-xs font-medium inline-flex items-center gap-1 hover:underline"
              style={{ color: 'var(--accent-ink)' }}
            >
              高级文件解析与批量预览 <ArrowRight className="w-3.5 h-3.5" />
            </button>
          </div>

          <LockedControlGuard
            locked={isUnauthorized}
            reason={
              canQrAuth
                ? '115 开放平台尚未授权，快速磁力投递暂不可用；请先完成扫码绑定。'
                : '尚未配置 115 开放平台 AppID 且未授权，请先前往核心凭证填写 AppID。'
            }
            actionLabel={canQrAuth ? '115 扫码授权' : '配置 115 AppID'}
            onAction={canQrAuth ? requestQrAuth : goConfigureAppId}
          >
            <form onSubmit={handleQuickSubmit} className="space-y-3">
              <textarea
                rows={3}
                aria-label="快速粘贴下载链接"
                value={privacyMode ? (quickLinks.trim() ? maskText(quickLinks) : '') : quickLinks}
                readOnly={privacyMode}
                onChange={(e) => {
                  if (!privacyMode) setQuickLinks(e.target.value)
                }}
                placeholder={
                  privacyMode
                    ? '隐私脱敏模式已开启：链接输入已隐藏并锁定编辑（关闭顶栏隐私开关后可输入）'
                    : '直接粘贴 magnet:? / ed2k:// / thunder:// 链接（支持多行），点击右侧立即投递入队…'
                }
                className="em-input p-3 text-base sm:text-xs font-mono leading-relaxed resize-y"
              />

              <div className="flex flex-wrap items-center gap-2">
                <div className="flex-1 min-w-[180px] flex items-center gap-1.5">
                  <FolderOpen className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                  <input
                    type="text"
                    aria-label="投递目标路径"
                    value={privacyMode ? maskPath(quickPath) : quickPath}
                    readOnly={privacyMode}
                    onChange={(e) => {
                      if (!privacyMode) {
                        userEditedQuickPathRef.current = true
                        setQuickPath(e.target.value)
                      }
                    }}
                    placeholder={
                      privacyMode
                        ? '/•••/•••（隐私脱敏模式已锁定）'
                        : data?.default_save_path || '/115BotDownload'
                    }
                    className="em-input h-8 px-2.5 text-base sm:text-xs font-mono"
                  />
                </div>
                <button
                  type="submit"
                  disabled={quickSubmitting || !quickLinks.trim() || privacyMode}
                  className="em-btn-primary h-8 min-w-[100px] px-4 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-50"
                >
                  {quickSubmitting ? (
                    <>
                      <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                      <span>投递中…</span>
                    </>
                  ) : (
                    <>
                      <Send className="w-3.5 h-3.5 shrink-0" />
                      <span>立即投递</span>
                    </>
                  )}
                </button>
              </div>

              {flatCategories.length > 0 && (
                <div className="flex flex-wrap items-center gap-1.5 pt-1">
                  <span className="text-xs" style={{ color: 'var(--text-muted)' }}>快捷目录：</span>
                  {flatCategories.slice(0, 6).map((cat) => {
                    const active = quickPath === cat.path
                    return (
                      <button
                        key={cat.key}
                        type="button"
                        onClick={() => {
                          userEditedQuickPathRef.current = true
                          setQuickPath(cat.path)
                        }}
                        className="h-7 px-2.5 rounded-md text-xs font-medium transition-colors active:scale-[0.97]"
                        style={{
                          backgroundColor: active ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                          color: active ? 'var(--accent-ink)' : 'var(--text-secondary)',
                          border: `1px solid ${active ? 'var(--accent-border)' : 'var(--border-control)'}`,
                        }}
                        title={privacyMode ? maskPath(cat.path) : cat.path}
                      >
                        {cat.label}
                      </button>
                    )
                  })}
                  <button
                    type="button"
                    onClick={() => {
                      onNavigate('settings', 'core')
                      scrollToSettingAnchor('category-folder')
                    }}
                    className="text-xs ml-auto hover:underline"
                    style={{ color: 'var(--text-secondary)' }}
                  >
                    配置目录 ({flatCategories.length})
                  </button>
                </div>
              )}
            </form>
          </LockedControlGuard>
        </section>

        {/* Right: 115 Account & QR Authorization Card */}
        <section className="em-panel rounded-xl lg:col-span-5 flex flex-col justify-between gap-4">
          <div className="flex items-start justify-between gap-2">
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <h2 className="text-sm font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
                  {data?.authorized && data.account
                    ? privacyMode
                      ? maskAccount(data.account.user_name)
                      : data.account.user_name
                    : '115 开放平台未授权'}
                </h2>
                {data?.authorized ? (
                  <span
                    className="inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full shrink-0"
                    style={{
                      backgroundColor: 'var(--success-soft)',
                      color: 'var(--success)',
                      border: '1px solid var(--success-border)',
                    }}
                  >
                    <CheckCircle2 className="w-3 h-3" />
                    已授权
                  </span>
                ) : (
                  <span
                    className="inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full shrink-0"
                    style={{
                      backgroundColor: 'var(--warning-soft)',
                      color: 'var(--warning)',
                      border: '1px solid var(--warning-border)',
                    }}
                  >
                    <AlertTriangle className="w-3 h-3" />
                    需授权
                  </span>
                )}
              </div>
              <p className="text-xs mt-1 font-mono tabular-nums" style={{ color: 'var(--text-muted)' }}>
                {data?.version || 'Telegram-115Bot'} · 默认目录{' '}
                {data?.default_save_path
                  ? privacyMode
                    ? maskPath(data.default_save_path)
                    : data.default_save_path
                  : '未设置'}
              </p>
            </div>
            {data?.authorized || canQrAuth ? (
              <button
                type="button"
                onClick={requestQrAuth}
                className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 shrink-0"
              >
                <QrCode className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                {data?.authorized ? '重新扫码' : '扫码授权'}
              </button>
            ) : (
              <button
                type="button"
                onClick={goConfigureAppId}
                className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 shrink-0"
              >
                <Settings className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                配置 AppID
              </button>
            )}
          </div>

          {data?.authorized && data.account ? (
            <div
              className="grid grid-cols-3 gap-2 py-2.5 text-xs tabular-nums"
              style={{
                borderTop: '1px solid var(--border-subtle)',
                borderBottom: '1px solid var(--border-subtle)',
              }}
            >
              <div>
                <div className="text-xs" style={{ color: 'var(--text-muted)' }}>用户 UID</div>
                <div className="font-mono font-medium mt-0.5 truncate" style={{ color: 'var(--text-primary)' }}>
                  {String(data.account.user_id ?? '').trim()
                    ? privacyMode
                      ? maskUid(data.account.user_id)
                      : String(data.account.user_id).trim()
                    : '—'}
                </div>
              </div>
              <div>
                <div className="text-xs" style={{ color: 'var(--text-muted)' }}>会员等级</div>
                <div className="font-semibold mt-0.5 truncate" style={{ color: 'var(--accent-ink)' }}>
                  {data.account.vip_level}
                </div>
              </div>
              <div>
                <div className="text-xs" style={{ color: 'var(--text-muted)' }}>到期时间</div>
                <div className="font-mono mt-0.5 truncate" style={{ color: 'var(--text-primary)' }}>
                  {data.account.vip_expire}
                </div>
              </div>
            </div>
          ) : (
            <div
              className="rounded-lg px-3.5 py-2.5 text-xs leading-relaxed"
              style={{
                backgroundColor: 'var(--warning-soft)',
                border: '1px solid var(--warning-border)',
                color: 'var(--warning)',
              }}
            >
              {canQrAuth
                ? '115 Token 尚未配置或已失效，请点击右上角「扫码授权」通过手机 115 App 完成绑定。'
                : '尚未配置 115 开放平台 AppID，请先前往「系统设置 → 核心凭证」填写 AppID，再回来扫码授权。'}
            </div>
          )}

          {data?.quota?.reset_packages && data.quota.reset_packages.length > 0 && (
            <div className="space-y-1 text-xs tabular-nums" style={{ color: 'var(--text-secondary)' }}>
              {data.quota.reset_packages.slice(0, 2).map((pkg, idx) => (
                <div key={idx} className="flex items-center justify-between gap-2">
                  <span className="truncate">{pkg.name}</span>
                  <span className="font-mono shrink-0" style={{ color: 'var(--text-muted)' }}>
                    {pkg.expire_text}（{pkg.countdown}）
                  </span>
                </div>
              ))}
            </div>
          )}

          <div className="flex flex-wrap items-center gap-2 pt-1">
            <button
              type="button"
              onClick={() => onNavigate('tasks')}
              className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
            >
              <ListTodo className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
              任务队列
            </button>
            <button
              type="button"
              onClick={() => onNavigate('cloud')}
              className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
            >
              <Cloud className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
              115 云端
            </button>
            {(docsEnabled === true || data?.docs_enabled === true) && (
              <a
                href="/docs"
                target="_blank"
                rel="noreferrer"
                className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 ml-auto"
              >
                Swagger API
                <ExternalLink className="w-3 h-3" style={{ color: 'var(--text-muted)' }} />
              </a>
            )}
          </div>
        </section>
      </div>

      {/* Bottom High-Density Tabular Operations Audit Stream */}
      <section className="em-table-shell rounded-xl">
        <div
          className="px-4 py-3 flex flex-wrap items-center justify-between gap-2"
          style={{ borderBottom: '1px solid var(--border-subtle)' }}
        >
          <h2 className="text-sm font-semibold flex items-center gap-2" style={{ color: 'var(--text-primary)' }}>
            <History className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
            近期操作审计流水
            <span className="text-xs font-normal tabular-nums" style={{ color: 'var(--text-muted)' }}>
              ({ops.length} 条 · Web / API / TG)
            </span>
          </h2>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => void loadOpsOnly()}
              disabled={opsLoading}
              className="em-btn-secondary h-8 min-w-[82px] px-2.5 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
            >
              <RefreshCw
                data-loading-spinner={opsLoading ? 'true' : undefined}
                className={`w-3.5 h-3.5 shrink-0 ${opsLoading ? 'animate-spin' : ''}`}
                style={{ color: 'var(--accent)' }}
              />
              <span>{opsLoading ? '刷新中…' : '刷新'}</span>
            </button>
            {ops.length > 0 && (
              <button
                type="button"
                onClick={() => setConfirmClearOps(true)}
                className="em-btn-danger h-8 px-2.5 rounded-lg text-xs inline-flex items-center gap-1.5"
              >
                <Trash2 className="w-3.5 h-3.5 shrink-0" />
                清空记录
              </button>
            )}
          </div>
        </div>

        {ops.length === 0 ? (
          <div className="py-10 px-4 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
            暂无操作记录，投递下载、修改系统配置或清理云端任务后会在此实时沉淀
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-xs">
              <thead>
                <tr>
                  <th className="em-th w-20">来源</th>
                  <th className="em-th w-36">动作</th>
                  <th className="em-th">操作明细摘要</th>
                  <th className="em-th text-right w-40">记录时间</th>
                </tr>
              </thead>
              <tbody>
                {ops.map((op) => {
                  const st = getSourceStyle(op.source)
                  return (
                    <tr key={op.id} className="em-row">
                      <td className="em-td whitespace-nowrap">
                        <span
                          className="inline-flex items-center px-2 py-0.5 rounded text-xs font-semibold"
                          style={{
                            backgroundColor: st.bg,
                            color: st.fg,
                            border: `1px solid ${st.border}`,
                          }}
                        >
                          {op.source}
                        </span>
                      </td>
                      <td className="em-td font-medium whitespace-nowrap" style={{ color: 'var(--text-primary)' }}>
                        {op.action}
                      </td>
                      <td className="em-td break-all" style={{ color: 'var(--text-secondary)' }}>
                        {privacyMode ? maskText(op.summary) : op.summary}
                      </td>
                      <td className="em-td text-right font-mono text-xs tabular-nums whitespace-nowrap" style={{ color: 'var(--text-muted)' }}>
                        {op.created_text}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* 115 QR Authorization Modal (Fixed 242x242px 3-State QrSafeFrame, Portaled to body) */}
      {qrOpen &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={qrDialogRef}
            tabIndex={-1}
            className="fixed inset-0 z-[75] flex items-center justify-center p-4 outline-none"
            style={{
              backgroundColor: 'rgba(6, 12, 10, 0.62)',
              backdropFilter: 'blur(4px)',
              WebkitBackdropFilter: 'blur(4px)',
            }}
            onMouseDown={(e) => {
              if (e.target === e.currentTarget) closeQr()
            }}
            role="dialog"
            aria-modal="true"
            aria-label="115 开放平台扫码授权"
          >
            <div
              className="w-full max-w-[388px] rounded-2xl p-6 relative space-y-4"
              style={{
                backgroundColor: 'var(--bg-elevated)',
                border: '1px solid var(--border-control)',
                boxShadow: '0 24px 64px -16px rgba(0,0,0,0.48)',
              }}
            >
              <button
                type="button"
                onClick={closeQr}
                aria-label="关闭扫码窗口"
                className="em-btn-ghost absolute right-3 top-3 w-9 h-9 rounded-xl inline-flex items-center justify-center"
              >
                <X className="w-4 h-4" />
              </button>
              <div className="space-y-1 pr-8">
                <h3 className="text-base font-semibold flex items-center gap-2" style={{ color: 'var(--text-primary)' }}>
                  <Activity className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
                  115 开放平台扫码授权
                </h3>
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  打开手机 115 App 扫一扫确认登录；未扫码直接关闭不会影响原授权会话
                </p>
              </div>

              <div className="flex flex-col items-center justify-center py-2 gap-3.5">
                <QrSafeFrame
                  src={qrSession?.qr_data_url}
                  size={208}
                  state={qrFrameState}
                  loadingLabel="正在申请 115 登录二维码…"
                  errorMessage={qrError || qrSession?.message || '二维码已过期或加载失败'}
                  onRetry={() => void beginQrFlow()}
                  retrying={qrLoading}
                />

                <div
                  className="text-xs font-medium px-3 py-1.5 rounded-full text-center"
                  style={{
                    backgroundColor:
                      qrSession?.status === 'authorized'
                        ? 'var(--success-soft)'
                        : qrSession?.status === 'scanned'
                        ? 'var(--info-soft)'
                        : qrFrameState === 'error'
                        ? 'var(--danger-soft)'
                        : 'var(--bg-subtle)',
                    color:
                      qrSession?.status === 'authorized'
                        ? 'var(--success)'
                        : qrSession?.status === 'scanned'
                        ? 'var(--info)'
                        : qrFrameState === 'error'
                        ? 'var(--danger)'
                        : 'var(--text-secondary)',
                  }}
                >
                  {qrError || qrSession?.message || '正在生成二维码…'}
                </div>
              </div>
            </div>
          </div>,
          document.body,
        )}

      <DangerConfirmModal
        open={confirmClearOps}
        title="清空近期操作审计记录"
        description="将清空本地 SQLite 中保存的 Web / API / TG 操作审计流水，不影响已下载文件或任务队列。"
        confirmLabel="确认清空记录"
        tone="warning"
        loading={clearingOps}
        onConfirm={executeClearOps}
        onCancel={() => setConfirmClearOps(false)}
      />

      <DangerConfirmModal
        open={confirmReauth}
        title="重新扫码授权 115 账号"
        description="当前 115 账号已处于有效授权状态。生成新二维码仅用于切换账号或刷新 Token，未扫码直接关闭不会影响当前会话。"
        targetLabel={
          data?.account
            ? `${privacyMode ? maskAccount(data.account.user_name) : data.account.user_name} (UID: ${
                String(data.account.user_id ?? '').trim()
                  ? privacyMode
                    ? maskUid(data.account.user_id)
                    : String(data.account.user_id).trim()
                  : '—'
              })`
            : undefined
        }
        confirmLabel="生成授权二维码"
        tone="info"
        onConfirm={() => {
          setConfirmReauth(false)
          void beginQrFlow()
        }}
        onCancel={() => setConfirmReauth(false)}
      />
    </motion.div>
  )
}
