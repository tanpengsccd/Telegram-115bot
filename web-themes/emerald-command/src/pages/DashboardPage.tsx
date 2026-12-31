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
  clearAccountScopedCaches,
  getAuthSessionGen,
  getCachedStatus,
  getClientCacheEpoch,
  getCurrentAccountScope,
  isKnownAccountScope,
  resolveAccountScope,
  setCachedStatus,
  setCachedTasks,
  subscribeClientCacheEpoch,
  type OperationRecord,
  type QrSession,
  type StatusResponse,
  type TaskCounts,
  type TaskItemCounts,
  type TgStatus,
} from '@shared/api/client'
import {
  scrollToSettingAnchor,
  type RouteTab,
  type SettingsSection,
  type TaskFilter,
} from '@shared/hooks/useUrlRouter'
import {
  formatSafeTgState,
  getPrivacySafeErrorMessage,
  getPrivacySafeMessage,
  maskAccount,
  maskPath,
  maskText,
  maskUid,
  readStoredPrivacyMode,
  toastPrivacyError,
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
  autoOpenQr?: boolean
  onAutoOpenQrConsumed?: () => void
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
  autoOpenQr = false,
  onAutoOpenQrConsumed,
  docsEnabled,
}: Props) {
  const { privacyMode } = usePrivacyMode()
  const initialCache = getCachedStatus()

  const [data, setData] = useState<StatusResponse | null>(initialCache)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [rateLimitedNotice, setRateLimitedNotice] = useState<string | null>(
    initialCache?.rate_limited ? initialCache.error || '115 接口触发频率限制，已保留缓存数据' : null,
  )
  const [tgStatus, setTgStatus] = useState<TgStatus | undefined>(initialCache?.tg_status)
  const [restartingTg, setRestartingTg] = useState(false)
  const [taskCounts, setTaskCounts] = useState<TaskCounts>({
    all: 0,
    run: 0,
    retry: 0,
    done: 0,
    fail: 0,
  })
  const [taskItemCounts, setTaskItemCounts] = useState<TaskItemCounts | null>(null)
  const [loading, setLoading] = useState(!initialCache)
  // P1-03A: Do not expose stale cached audit stream before live UID confirmation on this mount
  const [ops, setOps] = useState<OperationRecord[]>([])
  const [opsLoading, setOpsLoading] = useState(false)

  // Request sequence & mount guards prevent unmounted/stale responses from mutating global cacheEpoch
  const mountedRef = useRef(true)
  const statusSeqRef = useRef(0)
  const statusInFlightRef = useRef(false)
  const opsSeqRef = useRef(0)
  const clearOpsSeqRef = useRef(0)
  const quickSubmitSeqRef = useRef(0)
  const internalCacheWriteRef = useRef(false)
  const userEditedQuickPathRef = useRef(false)
  const quickDraftVerRef = useRef(0)
  // P1-03A: Require live api.status() resolution & UID confirmation on this mount before showing account-scoped data
  const [statusResolvedThisMount, setStatusResolvedThisMount] = useState(false)
  const [identityConfirmedThisMount, setIdentityConfirmedThisMount] = useState(false)
  const identityConfirmedThisMountRef = useRef(false)
  identityConfirmedThisMountRef.current = identityConfirmedThisMount
  // P1-03B: Persist last verified UID across A -> unknown -> B transitions so quick-submit state never crosses accounts
  const lastVerifiedScopeRef = useRef<string>('')

  // Inline Quick Dispatch state (P1-03A: wait for live UID confirmation on mount before hydrating default_save_path)
  const [quickLinks, setQuickLinks] = useState('')
  const [quickPath, setQuickPath] = useState('')
  const [quickSubmitting, setQuickSubmitting] = useState(false)

  // QR modal state (recursive setTimeout + monotonic pollGenRef prevents overlapping polls)
  const [qrOpen, setQrOpen] = useState(false)
  const [qrSession, setQrSession] = useState<QrSession | null>(null)
  const [qrLoading, setQrLoading] = useState(false)
  const [qrError, setQrError] = useState<string | null>(null)
  const pollTimerRef = useRef<number | null>(null)
  const pollGenRef = useRef(0)
  const qrDialogRef = useRef<HTMLDivElement | null>(null)

  // Structured confirmations (P1-03A: bind clear-ops confirm dialog to exact live identity snapshot)
  type ClearOpsConfirmCtx = {
    statusSeq: number
    authGen: number
    epoch: number
    scope: string
  }
  const [confirmClearOpsCtx, setConfirmClearOpsCtx] = useState<ClearOpsConfirmCtx | null>(null)
  const confirmClearOpsCtxRef = useRef<ClearOpsConfirmCtx | null>(null)
  confirmClearOpsCtxRef.current = confirmClearOpsCtx
  const [clearingOps, setClearingOps] = useState(false)
  const [confirmReauth, setConfirmReauth] = useState(false)

  const invalidateClearOpsConfirm = () => {
    clearOpsSeqRef.current += 1
    confirmClearOpsCtxRef.current = null
    setConfirmClearOpsCtx(null)
    setClearingOps(false)
  }

  const openClearOpsConfirm = () => {
    const scope = getCurrentAccountScope()
    if (
      loading ||
      !statusResolvedThisMount ||
      !identityConfirmedThisMountRef.current ||
      !isKnownAccountScope(scope)
    ) {
      return
    }
    const ctx: ClearOpsConfirmCtx = {
      statusSeq: statusSeqRef.current,
      authGen: getAuthSessionGen(),
      epoch: getClientCacheEpoch(),
      scope,
    }
    confirmClearOpsCtxRef.current = ctx
    setConfirmClearOpsCtx(ctx)
  }

  const goConfigureAppId = () => {
    onNavigate('settings', 'core')
    scrollToSettingAnchor('app-id-115')
  }

  const loadTelemetry = async (force = false, retryDepth = 0) => {
    // P2-03: Shared single-flight guard across RefreshControlBar, LockedControlGuard, error & account cards
    if (retryDepth === 0 && statusInFlightRef.current) {
      return
    }
    statusInFlightRef.current = true
    const seq = ++statusSeqRef.current
    // P1-03A: Invalidate any in-flight background ops/tasks refresh, clear-ops modal & quick-submit callbacks
    opsSeqRef.current += 1
    setOpsLoading(false)
    invalidateClearOpsConfirm()
    quickSubmitSeqRef.current += 1
    setQuickSubmitting(false)
    const startEpoch = getClientCacheEpoch()
    // P1-03A: Revoke live status resolution & quick-dispatch authorization immediately while live status refresh is in-flight
    identityConfirmedThisMountRef.current = false
    setIdentityConfirmedThisMount(false)
    setStatusResolvedThisMount(false)
    setLoading(true)
    setLoadError(null)
    try {
      // P1-03A: Always await live api.status() FIRST (never delay account-switch cleanup behind parallel listTasks!)
      const statusRes = await api.status(force)
      if (!mountedRef.current || seq !== statusSeqRef.current) return
      if (startEpoch !== getClientCacheEpoch()) {
        if (retryDepth < 1) {
          void loadTelemetry(force, retryDepth + 1)
        }
        return
      }

      const prev = getCachedStatus()
      const prevScope = resolveAccountScope(prev)
      const incomingScope = resolveAccountScope(statusRes)
      const hasVerifiedScope = isKnownAccountScope(incomingScope)
      const lastVerified = lastVerifiedScopeRef.current
      const identityLost = !hasVerifiedScope
      const accountSwitched = Boolean(
        hasVerifiedScope && lastVerified && incomingScope !== lastVerified,
      )
      const firstVerifiedScope = Boolean(hasVerifiedScope && !lastVerified)
      if (identityLost || accountSwitched || firstVerifiedScope) {
        // P1-03A/B: Unconditionally wipe unverified/cross-account quick-submit links, path & edit flag
        // on identity loss, A -> unknown -> B switch, AND unknown -> first verified UID B!
        userEditedQuickPathRef.current = false
        quickDraftVerRef.current += 1
        setQuickLinks('')
        setQuickPath(hasVerifiedScope ? statusRes.default_save_path || '' : '')
      }
      if (hasVerifiedScope) {
        lastVerifiedScopeRef.current = incomingScope
        identityConfirmedThisMountRef.current = true
        setIdentityConfirmedThisMount(true)
      } else {
        identityConfirmedThisMountRef.current = false
        setIdentityConfirmedThisMount(false)
      }

      let postStatusEpoch = startEpoch
      if (statusRes.rate_limited) {
        // P1-03B: Reuse cached account/storage/quota ONLY when incoming & cached snapshots carry the SAME verified UID scope
        const canReusePrev = Boolean(
          prev &&
            incomingScope &&
            isKnownAccountScope(prevScope) &&
            incomingScope === prevScope,
        )
        setRateLimitedNotice(
          statusRes.error ||
            (canReusePrev
              ? '115 开放平台触发接口限流，当前保留上次缓存快照，建议稍后再手动刷新。'
              : '115 开放平台触发接口限流，暂未获取到完整账号资料，建议稍后再手动刷新。'),
        )
        const merged: StatusResponse =
          canReusePrev && prev
            ? {
                ...prev,
                ...statusRes,
                authorized: statusRes.account ? statusRes.authorized : prev.authorized,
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
            : { ...statusRes, cached: false }
        let nextEp = -1
        internalCacheWriteRef.current = true
        try {
          nextEp = setCachedStatus(merged, startEpoch)
        } finally {
          internalCacheWriteRef.current = false
        }
        if (nextEp >= 0) postStatusEpoch = nextEp
        setData(merged)
        setStatusResolvedThisMount(true)
      } else {
        setRateLimitedNotice(null)
        let nextEp = -1
        internalCacheWriteRef.current = true
        try {
          nextEp = setCachedStatus(statusRes, startEpoch)
        } finally {
          internalCacheWriteRef.current = false
        }
        if (nextEp >= 0) postStatusEpoch = nextEp
        setData(statusRes)
        setStatusResolvedThisMount(true)
      }

      if (
        hasVerifiedScope &&
        !accountSwitched &&
        !firstVerifiedScope &&
        !userEditedQuickPathRef.current &&
        !quickPath &&
        statusRes.default_save_path
      ) {
        setQuickPath(statusRes.default_save_path)
      }
      if (statusRes.tg_status) {
        setTgStatus(statusRes.tg_status)
      } else {
        api
          .tgStatus()
          .then((t) => {
            if (
              mountedRef.current &&
              seq === statusSeqRef.current &&
              postStatusEpoch === getClientCacheEpoch()
            ) {
              setTgStatus(t)
            }
          })
          .catch(() => {})
      }
      if (hasVerifiedScope && Array.isArray(statusRes.recent_operations)) {
        setOps(statusRes.recent_operations)
      } else if (identityLost || accountSwitched || firstVerifiedScope) {
        // P1-03C: Never retain previous account's audit operations when new account omits optional field
        setOps([])
      }

      if (identityLost || accountSwitched || firstVerifiedScope) {
        setTaskCounts({ all: 0, run: 0, retry: 0, done: 0, fail: 0 })
        setTaskItemCounts(null)
      }
      if (hasVerifiedScope) {
        // Fetch tasks strictly bound to the newly verified account & postStatusEpoch
        api
          .listTasks('all', { page: 1, pageSize: 20 })
          .then((freshTasks) => {
            if (
              !mountedRef.current ||
              seq !== statusSeqRef.current ||
              postStatusEpoch !== getClientCacheEpoch() ||
              getCurrentAccountScope() !== incomingScope
            ) {
              return
            }
            setCachedTasks(freshTasks, postStatusEpoch)
            setTaskCounts(freshTasks.counts)
            setTaskItemCounts(freshTasks.item_counts || null)
          })
          .catch(() => {})
      }
    } catch (err: any) {
      if (!mountedRef.current || seq !== statusSeqRef.current || startEpoch !== getClientCacheEpoch()) {
        return
      }
      // P1-03A: Keep quick-dispatch locked and hide stale cached profile/storage/quota/task counts/audit stream when status refresh fails
      identityConfirmedThisMountRef.current = false
      setIdentityConfirmedThisMount(false)
      setStatusResolvedThisMount(false)
      invalidateClearOpsConfirm()
      quickSubmitSeqRef.current += 1
      setQuickSubmitting(false)
      setConfirmReauth(false)
      setTaskCounts({ all: 0, run: 0, retry: 0, done: 0, fail: 0 })
      setTaskItemCounts(null)
      setOps([])
      if (!getCachedStatus()) {
        setData(null)
      }
      const msg = err?.message || '获取控制台状态失败'
      setLoadError(msg)
      toastPrivacyError(err, '获取控制台状态失败')
    } finally {
      if (seq === statusSeqRef.current) {
        statusInFlightRef.current = false
        if (mountedRef.current) {
          setLoading(false)
        }
      }
    }
  }

  const loadOpsOnly = async () => {
    // P1-03A: Never fetch or write operations / task counts when current account identity is unverified
    const startScope = getCurrentAccountScope()
    if (!identityConfirmedThisMountRef.current || !isKnownAccountScope(startScope)) {
      return
    }
    const seq = ++opsSeqRef.current
    const startStatusSeq = statusSeqRef.current
    const startAuthGen = getAuthSessionGen()
    const startEpoch = getClientCacheEpoch()
    setOpsLoading(true)
    try {
      const [opsRes, tasksRes] = await Promise.all([
        api.operations(15),
        api.listTasks('all', { page: 1, pageSize: 20 }).catch(() => null),
      ])
      if (
        !mountedRef.current ||
        seq !== opsSeqRef.current ||
        startStatusSeq !== statusSeqRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        !identityConfirmedThisMountRef.current ||
        startEpoch !== getClientCacheEpoch() ||
        getCurrentAccountScope() !== startScope
      ) {
        return
      }
      const items = opsRes.items || []
      setOps(items)
      const cur = getCachedStatus()
      if (cur && resolveAccountScope(cur) === startScope) {
        internalCacheWriteRef.current = true
        try {
          setCachedStatus({ ...cur, recent_operations: items }, startEpoch)
        } finally {
          internalCacheWriteRef.current = false
        }
      }
      if (tasksRes) {
        setCachedTasks(tasksRes, startEpoch)
        setTaskCounts(tasksRes.counts)
        setTaskItemCounts(tasksRes.item_counts || null)
      }
    } catch {
      // silent background refresh
    } finally {
      if (
        mountedRef.current &&
        seq === opsSeqRef.current &&
        startStatusSeq === statusSeqRef.current &&
        startAuthGen === getAuthSessionGen() &&
        identityConfirmedThisMountRef.current &&
        startEpoch === getClientCacheEpoch() &&
        getCurrentAccountScope() === startScope
      ) {
        setOpsLoading(false)
      }
    }
  }

  const handleRestartTg = async () => {
    if (restartingTg) return
    const startEpoch = getClientCacheEpoch()
    setRestartingTg(true)
    try {
      const next = await api.tgRestart()
      setTgStatus(next)
      const cur = getCachedStatus()
      if (cur) {
        internalCacheWriteRef.current = true
        try {
          setCachedStatus({ ...cur, tg_status: next }, startEpoch)
        } finally {
          internalCacheWriteRef.current = false
        }
      }
      toast.success(`Telegram Bot 热重启已提交（当前状态：${formatSafeTgState(next.state)}）`)
    } catch (err: any) {
      toastPrivacyError(err, '热重启 Telegram Bot 失败')
    } finally {
      setRestartingTg(false)
    }
  }

  const executeClearOps = async () => {
    // P1-03A: Strictly verify bound confirmation context BEFORE sending DELETE request
    const ctx = confirmClearOpsCtxRef.current
    const isCtxStillValid = () =>
      Boolean(ctx) &&
      mountedRef.current &&
      !loading &&
      identityConfirmedThisMountRef.current &&
      ctx!.statusSeq === statusSeqRef.current &&
      ctx!.authGen === getAuthSessionGen() &&
      ctx!.epoch === getClientCacheEpoch() &&
      isKnownAccountScope(ctx!.scope) &&
      ctx!.scope === getCurrentAccountScope()

    if (!isCtxStillValid() || clearingOps) {
      invalidateClearOpsConfirm()
      return
    }
    const clearSeq = ++clearOpsSeqRef.current
    // P2-01: Invalidate any in-flight GET /operations so late responses cannot resurrect cleared rows
    opsSeqRef.current += 1
    setOpsLoading(false)
    const isClearResponseValid = () =>
      isCtxStillValid() && clearSeq === clearOpsSeqRef.current
    setClearingOps(true)
    try {
      await api.clearOperations()
      if (!isClearResponseValid()) return
      // Re-invalidate any concurrent ops poll before writing empty list
      opsSeqRef.current += 1
      setOpsLoading(false)
      setOps([])
      const cur = getCachedStatus()
      if (cur && resolveAccountScope(cur) === ctx!.scope) {
        internalCacheWriteRef.current = true
        try {
          setCachedStatus({ ...cur, recent_operations: [] }, ctx!.epoch)
        } finally {
          internalCacheWriteRef.current = false
        }
      }
      confirmClearOpsCtxRef.current = null
      setConfirmClearOpsCtx(null)
      toast.success('已清空近期操作审计记录')
    } catch (err: any) {
      if (!isClearResponseValid()) return
      toastPrivacyError(err, '清空失败')
    } finally {
      if (mountedRef.current && clearSeq === clearOpsSeqRef.current) {
        setClearingOps(false)
      }
    }
  }

  const identityVerified =
    !loading &&
    statusResolvedThisMount &&
    identityConfirmedThisMount &&
    isKnownAccountScope(resolveAccountScope(data))
  // P1-03A: Never render stale cached account profile, auth badge, storage, quota, reset_packages,
  // task counts, or audit summaries while refreshing, after 503, on remount before live status, or after switch/revoke
  const resolvedStatus = statusResolvedThisMount && !loading ? data : null
  const verifiedData = identityVerified ? data : null
  const verifiedAccount =
    verifiedData?.authorized && verifiedData.account ? verifiedData.account : null
  const visibleStorage = verifiedData?.storage ?? null
  const visibleQuota = verifiedData?.quota ?? null
  const visibleTaskCounts: TaskCounts = identityVerified
    ? taskCounts
    : { all: 0, run: 0, retry: 0, done: 0, fail: 0 }
  const visibleTaskItemCounts: TaskItemCounts | null = identityVerified ? taskItemCounts : null
  const visibleOps: OperationRecord[] = identityVerified ? ops : []

  const handleQuickSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (quickSubmitting || loading) return
    if (resolvedStatus && !resolvedStatus.authorized) {
      toast.error('请先完成 115 开放平台授权后再投递任务')
      return
    }
    if (!identityVerified || !isKnownAccountScope(getCurrentAccountScope())) {
      toast.error('当前 115 账号身份尚未确认，请先刷新获取最新账号状态后再投递')
      return
    }
    if (!quickLinks.trim()) {
      toast.error('请先粘贴 magnet / ed2k / 迅雷链接')
      return
    }
    const submitSeq = ++quickSubmitSeqRef.current
    const startDraftVer = quickDraftVerRef.current
    const startStatusSeq = statusSeqRef.current
    const startAuthGen = getAuthSessionGen()
    const startEpoch = getClientCacheEpoch()
    const startScope = getCurrentAccountScope()
    const isSubmitStillValid = () =>
      mountedRef.current &&
      submitSeq === quickSubmitSeqRef.current &&
      startStatusSeq === statusSeqRef.current &&
      identityConfirmedThisMountRef.current &&
      startAuthGen === getAuthSessionGen() &&
      startEpoch === getClientCacheEpoch() &&
      startScope === getCurrentAccountScope()
    setQuickSubmitting(true)
    try {
      const res = await api.submitDownload({
        raw_text: quickLinks.trim(),
        save_path: quickPath.trim() || undefined,
        notify_tg: Boolean(data?.notify_tg_on_web_download),
        remember_path: true,
      })
      // P1-03A/B: Discard late submit toast & side effects after unmount, status refresh/503, logout/relogin, or account switch
      if (!isSubmitStillValid()) {
        return
      }
      const livePrivacy = readStoredPrivacyMode()
      toast.success(`已投递 ${res.accepted_count} 条任务至 ${maskPath(res.target_display_path, livePrivacy)}`)
      // P2-R03: Only clear quickLinks if user has not mutated the draft while submission was in flight
      if (quickDraftVerRef.current === startDraftVer) {
        setQuickLinks('')
      }
      void loadOpsOnly()
    } catch (err: any) {
      if (!isSubmitStillValid()) {
        return
      }
      toastPrivacyError(err, '快速投递失败')
    } finally {
      if (mountedRef.current && submitSeq === quickSubmitSeqRef.current) {
        setQuickSubmitting(false)
      }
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
          clearAccountScopedCaches()
          // P1-03B: Immediately clear previous 115 account/quota/storage UI, verified UID & quick-submit inputs
          lastVerifiedScopeRef.current = ''
          identityConfirmedThisMountRef.current = false
          setIdentityConfirmedThisMount(false)
          setStatusResolvedThisMount(false)
          invalidateClearOpsConfirm()
          setConfirmReauth(false)
          userEditedQuickPathRef.current = false
          quickDraftVerRef.current += 1
          setQuickPath('')
          setQuickLinks('')
          setData(null)
          setOps([])
          setRateLimitedNotice(null)
          setTaskCounts({ all: 0, run: 0, retry: 0, done: 0, fail: 0 })
          setTaskItemCounts(null)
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
      toastPrivacyError(err, '生成二维码失败，请检查 115 AppID 配置与网络')
    } finally {
      if (gen === pollGenRef.current) {
        setQrLoading(false)
      }
    }
  }

  const requestQrAuth = () => {
    // P2-07 & P1-03A: Do not launch QR while live status is loading; when unconfirmed (e.g. 503 or post-revoke),
    // allow neutral confirmation recovery without displaying stale cached account identity
    if (loading) {
      toast.info('正在确认 115 授权状态，请稍候再试…')
      return
    }
    if (resolvedStatus && !resolvedStatus.authorized && resolvedStatus.can_qr_auth === false) {
      toast.info('尚未配置 115 AppID，正在前往核心凭证设置…')
      goConfigureAppId()
      return
    }
    if (!statusResolvedThisMount) {
      if (data?.can_qr_auth === false) {
        toast.info('尚未配置 115 AppID，正在前往核心凭证设置…')
        goConfigureAppId()
        return
      }
      setConfirmReauth(true)
      return
    }
    if (resolvedStatus?.authorized) {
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

  // P2-07 & P2-02: Wait for first live status snapshot before consuming autoOpenQr; on cold-start failure allow neutral QR recovery
  useEffect(() => {
    if (!autoOpenQr) return
    if (loading) return
    if (!statusResolvedThisMount || !data) {
      if (loadError) {
        onAutoOpenQrConsumed?.()
        requestQrAuth()
      }
      return
    }
    onAutoOpenQrConsumed?.()
    requestQrAuth()
  }, [autoOpenQr, statusResolvedThisMount, data, loading, loadError, onAutoOpenQrConsumed])

  useOverlayLayer(qrOpen, closeQr, {
    priority: OVERLAY_PRIORITY.MODAL,
    containerRef: qrDialogRef,
  })

  useEffect(() => {
    mountedRef.current = true
    statusInFlightRef.current = false
    identityConfirmedThisMountRef.current = false
    setIdentityConfirmedThisMount(false)
    setStatusResolvedThisMount(false)
    // P1-03A: Always confirm current 115 account UID via live api.status() on mount
    // (never blindly trust cached Account A status or run loadOpsOnly() before UID verification!)
    void loadTelemetry(false)
    const unsubscribe = subscribeClientCacheEpoch(({ accountScope }) => {
      if (!mountedRef.current || internalCacheWriteRef.current) return
      const curKnown = isKnownAccountScope(accountScope)
      if (!curKnown || !lastVerifiedScopeRef.current || accountScope !== lastVerifiedScopeRef.current) {
        statusSeqRef.current += 1
        statusInFlightRef.current = false
        opsSeqRef.current += 1
        quickSubmitSeqRef.current += 1
        lastVerifiedScopeRef.current = ''
        identityConfirmedThisMountRef.current = false
        setIdentityConfirmedThisMount(false)
        setStatusResolvedThisMount(false)
        invalidateClearOpsConfirm()
        setLoading(false)
        setOpsLoading(false)
        setQuickSubmitting(false)
        setConfirmReauth(false)
        setData(null)
        setLoadError(null)
        setRateLimitedNotice(null)
        userEditedQuickPathRef.current = false
        quickDraftVerRef.current += 1
        setQuickLinks('')
        setQuickPath('')
        setOps([])
        setTaskCounts({ all: 0, run: 0, retry: 0, done: 0, fail: 0 })
        setTaskItemCounts(null)
      }
    })
    return () => {
      mountedRef.current = false
      statusSeqRef.current += 1
      statusInFlightRef.current = false
      opsSeqRef.current += 1
      clearOpsSeqRef.current += 1
      quickSubmitSeqRef.current += 1
      unsubscribe()
      stopQrPolling()
    }
  }, [])

  const storagePct =
    visibleStorage && visibleStorage.total_bytes > 0
      ? Math.min(100, Math.round((visibleStorage.used_bytes / visibleStorage.total_bytes) * 100))
      : 0

  const quotaPct =
    visibleQuota && visibleQuota.total > 0
      ? Math.min(100, Math.round((visibleQuota.surplus / visibleQuota.total) * 100))
      : 0

  const flatCategories = (verifiedData?.categories || []).flatMap((cat) =>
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
  const isUnauthorized = Boolean(resolvedStatus && !resolvedStatus.authorized)
  const isAuthorizedPendingProfile = Boolean(resolvedStatus?.authorized && !verifiedAccount)
  const canQrAuth = (resolvedStatus ?? data)?.can_qr_auth !== false

  const qrFrameState: 'loading' | 'ready' | 'error' = qrLoading
    ? 'loading'
    : qrError || qrSession?.status === 'expired' || qrSession?.status === 'error'
    ? 'error'
    : qrSession?.qr_data_url
    ? 'ready'
    : 'loading'

  const isColdStartLoading = !data && loading
  const isColdStartError = !data && !loading && Boolean(loadError)

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.16, ease: [0.23, 1, 0.32, 1] }}
      className="space-y-4"
    >
      {isColdStartLoading ? (
        <DashboardSkeleton />
      ) : isColdStartError ? (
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
              {getPrivacySafeErrorMessage(loadError, '获取控制台状态失败', privacyMode)}
            </p>
          </div>
          <div className="flex flex-wrap justify-center gap-2">
            <button
              type="button"
              disabled={loading}
              onClick={() => void loadTelemetry(true)}
              className="em-btn-primary h-9 min-w-[116px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
              立即重试
            </button>
            <button
              type="button"
              disabled={loading}
              onClick={requestQrAuth}
              className="em-btn-secondary h-9 min-w-[116px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
            >
              <QrCode className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
              115 扫码授权
            </button>
          </div>
        </div>
      ) : (
        <>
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
                  {getPrivacySafeMessage(
                    'Telegram Bot 运行异常，请前往核心凭证检查配置或点击热重启。',
                    activeTg.last_error,
                    privacyMode,
                  )}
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
      {resolvedStatus && rateLimitedNotice && (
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
              {getPrivacySafeMessage(
                resolvedStatus.cached
                  ? '115 开放平台触发接口限流，当前保留上次缓存快照，建议稍后再手动刷新。'
                  : '115 开放平台触发接口限流，暂未获取到完整账号资料，建议稍后再手动刷新。',
                rateLimitedNotice,
                privacyMode,
              )}
            </span>
          </div>
          <span className="text-xs font-medium shrink-0">
            {resolvedStatus.cached ? '已沿用上次缓存' : '限流待刷新'}
          </span>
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
          {visibleStorage ? (
            <>
              <div className="flex items-baseline justify-between gap-2">
                <span className="text-xl font-bold tracking-tight tabular-nums" style={{ color: 'var(--text-primary)' }}>
                  {visibleStorage.remain}
                </span>
                <span className="text-xs tabular-nums" style={{ color: 'var(--text-muted)' }}>
                  {visibleStorage.used} / {visibleStorage.total}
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
              {loading ? '正在确认…' : identityVerified ? '暂无容量数据' : '待确认'}
            </div>
          )}
        </div>

        {/* KPI 2: Offline Quota */}
        <div className="p-3.5 sm:p-4 space-y-2" style={{ backgroundColor: 'var(--bg-surface)' }}>
          <div className="flex items-center justify-between text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
            <span>离线下载配额余量</span>
            <Ticket className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--info)' }} />
          </div>
          {visibleQuota ? (
            <>
              <div className="flex items-baseline justify-between gap-2">
                <span className="text-xl font-bold tracking-tight tabular-nums" style={{ color: 'var(--accent-ink)' }}>
                  {visibleQuota.surplus}
                </span>
                <span className="text-xs tabular-nums" style={{ color: 'var(--text-muted)' }}>
                  已用 {visibleQuota.used} / 共 {visibleQuota.total}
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
              {loading ? '正在确认…' : identityVerified ? '暂无配额数据' : '待确认'}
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
            <span
              className="truncate"
              title={
                data?.retry_budget
                  ? `每轮 ${data.retry_budget.per_round} 条 · 每日 ${data.retry_budget.daily_used}/${data.retry_budget.daily_limit} 条 · ${data.retry_budget.backlog_strategy_label}`
                  : undefined
              }
            >
              重试：
              {data?.auto_retry_enabled
                ? data.retry_budget
                  ? `今日 ${data.retry_budget.daily_used}/${data.retry_budget.daily_limit}`
                  : data.retry_max_wait_label || '开启'
                : '关闭'}
            </span>
            <button
              type="button"
              onClick={() => onNavigate('settings', 'general')}
              className="hover:underline font-medium shrink-0"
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
              <div className="text-xs font-bold">{identityVerified ? (visibleTaskCounts.run ?? 0).toLocaleString() : '—'}</div>
              <div className="text-xs">进行</div>
            </button>
            <button
              type="button"
              onClick={() => onNavigate('tasks', undefined, false, 'retry')}
              className="rounded-lg px-1.5 py-1 text-center transition-transform active:scale-[0.96] cursor-pointer"
              style={{ backgroundColor: 'var(--warning-soft)', color: 'var(--warning)', border: '1px solid var(--warning-border)' }}
              title={
                visibleTaskItemCounts && visibleTaskItemCounts.failed_items > 0
                  ? `待重试 ${visibleTaskCounts.retry ?? 0} 组 · 共 ${visibleTaskItemCounts.failed_items.toLocaleString()} 条未完成链接`
                  : '筛选待重试的任务'
              }
            >
              <div className="text-xs font-bold">{identityVerified ? (visibleTaskCounts.retry ?? 0).toLocaleString() : '—'}</div>
              <div className="text-xs">重试</div>
            </button>
            <button
              type="button"
              onClick={() => onNavigate('tasks', undefined, false, 'done')}
              className="rounded-lg px-1.5 py-1 text-center transition-transform active:scale-[0.96] cursor-pointer"
              style={{ backgroundColor: 'var(--success-soft)', color: 'var(--success)', border: '1px solid var(--success-border)' }}
              title="筛选已完成的任务"
            >
              <div className="text-xs font-bold">{identityVerified ? (visibleTaskCounts.done ?? 0).toLocaleString() : '—'}</div>
              <div className="text-xs">完成</div>
            </button>
            <button
              type="button"
              onClick={() => onNavigate('tasks', undefined, false, 'fail')}
              className="rounded-lg px-1.5 py-1 text-center transition-transform active:scale-[0.96] cursor-pointer"
              style={{ backgroundColor: 'var(--danger-soft)', color: 'var(--danger)', border: '1px solid var(--danger-border)' }}
              title="直达已失败任务列表 (?tab=tasks&filter=fail)"
            >
              <div className="text-xs font-bold">{identityVerified ? (visibleTaskCounts.fail ?? 0).toLocaleString() : '—'}</div>
              <div className="text-xs">失败</div>
            </button>
          </div>
          {identityVerified && visibleTaskItemCounts && visibleTaskItemCounts.failed_items > 0 && (
            <button
              type="button"
              onClick={() => onNavigate('tasks', undefined, false, 'retry')}
              className="block w-full min-w-0 text-left text-xs tabular-nums hover:underline truncate cursor-pointer"
              style={{ color: 'var(--warning)' }}
              title="点击进入待重试任务列表"
            >
              待重试未完成链接：{visibleTaskItemCounts.failed_items.toLocaleString()} 条
              {visibleTaskItemCounts.due_retry_items > 0
                ? `（${visibleTaskItemCounts.due_retry_items.toLocaleString()} 条已到期）`
                : ''}
            </button>
          )}
        </div>
      </section>

      {/* Refresh Control Bar (Manual Default, Absolute Timestamp Countdown, 5s Cooldown) */}
      <RefreshControlBar
        storageKey="tg115_refresh_dashboard"
        defaultIntervalSec={0}
        updatedText={resolvedStatus?.updated_text || resolvedStatus?.server_time}
        cached={resolvedStatus?.cached}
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
            locked={isUnauthorized || !identityVerified}
            reason={
              isUnauthorized
                ? canQrAuth
                  ? '115 开放平台尚未授权，快速磁力投递暂不可用；请先完成扫码绑定。'
                  : '尚未配置 115 开放平台 AppID 且未授权，请先前往核心凭证填写 AppID。'
                : '当前 115 账号身份尚未确认（可能处于限流或切换加载中），快速投递已暂锁；请刷新获取最新账号状态后再投递。'
            }
            actionLabel={
              isUnauthorized
                ? canQrAuth
                  ? '115 扫码授权'
                  : '配置 115 AppID'
                : loading
                ? '正在确认…'
                : '刷新账号状态'
            }
            actionDisabled={!isUnauthorized && loading}
            onAction={
              isUnauthorized
                ? canQrAuth
                  ? requestQrAuth
                  : goConfigureAppId
                : () => void loadTelemetry(true)
            }
          >
            <form onSubmit={handleQuickSubmit} className="space-y-3">
              <textarea
                rows={3}
                aria-label="快速粘贴下载链接"
                value={!identityVerified ? '' : privacyMode ? (quickLinks.trim() ? maskText(quickLinks) : '') : quickLinks}
                readOnly={privacyMode || quickSubmitting || !identityVerified}
                disabled={quickSubmitting || !identityVerified}
                onChange={(e) => {
                  if (!privacyMode && !quickSubmitting && identityVerified) {
                    quickDraftVerRef.current += 1
                    setQuickLinks(e.target.value)
                  }
                }}
                placeholder={
                  privacyMode
                    ? '隐私脱敏模式已开启：链接输入已隐藏并锁定编辑（关闭顶栏隐私开关后可输入）'
                    : !identityVerified
                    ? '115 账号身份确认后可输入下载链接…'
                    : '直接粘贴 magnet:? / ed2k:// / thunder:// 链接（支持多行），点击右侧立即投递入队…'
                }
                className="em-input p-3 text-base sm:text-xs font-mono leading-relaxed resize-y disabled:opacity-65"
              />

              <div className="flex flex-wrap items-center gap-2">
                <div className="flex-1 min-w-[180px] flex items-center gap-1.5">
                  <FolderOpen className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                  <input
                    type="text"
                    aria-label="投递目标路径"
                    value={!identityVerified ? '' : privacyMode ? maskPath(quickPath) : quickPath}
                    readOnly={privacyMode || quickSubmitting || !identityVerified}
                    disabled={quickSubmitting || !identityVerified}
                    onChange={(e) => {
                      if (!privacyMode && !quickSubmitting && identityVerified) {
                        userEditedQuickPathRef.current = true
                        quickDraftVerRef.current += 1
                        setQuickPath(e.target.value)
                      }
                    }}
                    placeholder={
                      privacyMode
                        ? '/•••/•••（隐私脱敏模式已锁定）'
                        : !identityVerified
                        ? '等待确认当前账号默认目录…'
                        : verifiedData?.default_save_path || '/115BotDownload'
                    }
                    className="em-input h-8 px-2.5 text-base sm:text-xs font-mono disabled:opacity-65"
                  />
                </div>
                <button
                  type="submit"
                  disabled={quickSubmitting || !quickLinks.trim() || privacyMode || !identityVerified}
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

              {identityVerified && flatCategories.length > 0 && (
                <div className="flex flex-wrap items-center gap-1.5 pt-1">
                  <span className="text-xs" style={{ color: 'var(--text-muted)' }}>快捷目录：</span>
                  {flatCategories.slice(0, 6).map((cat) => {
                    const active = quickPath === cat.path
                    return (
                      <button
                        key={cat.key}
                        type="button"
                        disabled={quickSubmitting || privacyMode || !identityVerified}
                        onClick={() => {
                          if (quickSubmitting || privacyMode || !identityVerified) return
                          userEditedQuickPathRef.current = true
                          quickDraftVerRef.current += 1
                          setQuickPath(cat.path)
                        }}
                        className="h-7 px-2.5 rounded-md text-xs font-medium transition-colors active:scale-[0.97] disabled:opacity-55"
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
                  {verifiedAccount
                    ? privacyMode
                      ? maskAccount(verifiedAccount.user_name)
                      : verifiedAccount.user_name
                    : isAuthorizedPendingProfile
                    ? '115 已授权 · 账号资料待刷新'
                    : isUnauthorized
                    ? '115 开放平台未授权'
                    : loading
                    ? '正在确认 115 账号状态…'
                    : '115 账号状态待确认'}
                </h2>
                {verifiedAccount || isAuthorizedPendingProfile ? (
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
                ) : isUnauthorized ? (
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
                ) : (
                  <span
                    className="inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full shrink-0"
                    style={{
                      backgroundColor: 'var(--bg-subtle)',
                      color: 'var(--text-secondary)',
                      border: '1px solid var(--border-control)',
                    }}
                  >
                    待确认
                  </span>
                )}
              </div>
              <p className="text-xs mt-1 font-mono tabular-nums" style={{ color: 'var(--text-muted)' }}>
                {data?.version || 'Telegram-115Bot'} · 默认目录{' '}
                {!identityVerified
                  ? '待确认'
                  : verifiedData?.default_save_path
                  ? privacyMode
                    ? maskPath(verifiedData.default_save_path)
                    : verifiedData.default_save_path
                  : '未设置'}
              </p>
            </div>
            {isUnauthorized && !canQrAuth ? (
              <button
                type="button"
                onClick={goConfigureAppId}
                className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 shrink-0"
              >
                <Settings className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                配置 AppID
              </button>
            ) : (
              <button
                type="button"
                disabled={loading}
                onClick={requestQrAuth}
                className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 shrink-0 disabled:opacity-55"
              >
                <QrCode className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                {verifiedAccount || isAuthorizedPendingProfile ? '重新扫码' : '扫码授权'}
              </button>
            )}
          </div>

          {verifiedAccount ? (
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
                  {String(verifiedAccount.user_id ?? '').trim()
                    ? privacyMode
                      ? maskUid(verifiedAccount.user_id)
                      : String(verifiedAccount.user_id).trim()
                    : '—'}
                </div>
              </div>
              <div>
                <div className="text-xs" style={{ color: 'var(--text-muted)' }}>会员等级</div>
                <div className="font-semibold mt-0.5 truncate" style={{ color: 'var(--accent-ink)' }}>
                  {verifiedAccount.vip_level}
                </div>
              </div>
              <div>
                <div className="text-xs" style={{ color: 'var(--text-muted)' }}>到期时间</div>
                <div className="font-mono mt-0.5 truncate" style={{ color: 'var(--text-primary)' }}>
                  {verifiedAccount.vip_expire}
                </div>
              </div>
            </div>
          ) : isAuthorizedPendingProfile ? (
            <div
              className="rounded-lg px-3.5 py-2.5 space-y-2 text-xs leading-relaxed"
              style={{
                backgroundColor: 'var(--info-soft)',
                border: '1px solid var(--info-border)',
                color: 'var(--text-primary)',
              }}
            >
              <div>115 开放平台已授权，但账号资料因接口限流暂未返回，请稍后手动刷新获取完整信息。</div>
              <button
                type="button"
                disabled={loading}
                onClick={() => void loadTelemetry(true)}
                className="em-btn-secondary h-7 px-2.5 rounded-lg text-xs inline-flex items-center gap-1.5 disabled:opacity-55"
              >
                <RefreshCw className={`w-3 h-3 ${loading ? 'animate-spin' : ''}`} style={{ color: 'var(--accent)' }} />
                <span>立即刷新资料</span>
              </button>
            </div>
          ) : isUnauthorized ? (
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
          ) : (
            <div
              className="rounded-lg px-3.5 py-2.5 space-y-2 text-xs leading-relaxed"
              style={{
                backgroundColor: 'var(--bg-subtle)',
                border: '1px solid var(--border-control)',
                color: 'var(--text-secondary)',
              }}
            >
              <div>
                {loading
                  ? '正在向服务端确认当前 115 账号身份、容量与配额，期间已隐藏旧快照以避免跨账号混淆。'
                  : '尚未确认当前 115 账号状态，可刷新获取最新快照，或点击右上角「扫码授权」恢复授权。'}
              </div>
              <button
                type="button"
                disabled={loading}
                onClick={() => void loadTelemetry(true)}
                className="em-btn-secondary h-7 px-2.5 rounded-lg text-xs inline-flex items-center gap-1.5 disabled:opacity-55"
              >
                <RefreshCw className={`w-3 h-3 ${loading ? 'animate-spin' : ''}`} style={{ color: 'var(--accent)' }} />
                <span>{loading ? '确认中…' : '刷新账号状态'}</span>
              </button>
            </div>
          )}

          {visibleQuota?.reset_packages && visibleQuota.reset_packages.length > 0 && (
            <div className="space-y-1 text-xs tabular-nums" style={{ color: 'var(--text-secondary)' }}>
              {visibleQuota.reset_packages.slice(0, 2).map((pkg, idx) => (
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
              ({visibleOps.length} 条 · Web / API / TG)
            </span>
          </h2>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => void loadOpsOnly()}
              disabled={opsLoading || !identityVerified}
              className="em-btn-secondary h-8 min-w-[82px] px-2.5 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
            >
              <RefreshCw
                data-loading-spinner={opsLoading ? 'true' : undefined}
                className={`w-3.5 h-3.5 shrink-0 ${opsLoading ? 'animate-spin' : ''}`}
                style={{ color: 'var(--accent)' }}
              />
              <span>{opsLoading ? '刷新中…' : '刷新'}</span>
            </button>
            {visibleOps.length > 0 && (
              <button
                type="button"
                onClick={openClearOpsConfirm}
                className="em-btn-danger h-8 px-2.5 rounded-lg text-xs inline-flex items-center gap-1.5"
              >
                <Trash2 className="w-3.5 h-3.5 shrink-0" />
                清空记录
              </button>
            )}
          </div>
        </div>

        {visibleOps.length === 0 ? (
          <div className="py-10 px-4 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
            {identityVerified
              ? '暂无操作记录，投递下载、修改系统配置或清理云端任务后会在此实时沉淀'
              : loading
              ? '正在确认当前 115 账号身份，确认后将展示本账号近期操作审计流水'
              : '尚未确认当前 115 账号身份，刷新确认后将展示本账号近期操作审计流水'}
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
                {visibleOps.map((op) => {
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
        </>
      )}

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
                  errorMessage={getPrivacySafeMessage(
                    '二维码已过期或加载失败，请重新生成',
                    qrError || qrSession?.message,
                    privacyMode,
                  )}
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
                  {qrLoading
                    ? '正在生成二维码…'
                    : qrFrameState === 'error'
                    ? getPrivacySafeMessage(
                        '二维码生成失败或已过期，请重新生成',
                        qrError || qrSession?.message,
                        privacyMode,
                      )
                    : getPrivacySafeMessage(
                        qrSession?.status === 'authorized'
                          ? '扫码授权成功'
                          : qrSession?.status === 'scanned'
                          ? '已扫码，请在手机 115 App 确认'
                          : '请使用手机 115 App 扫一扫确认授权',
                        qrSession?.message,
                        privacyMode,
                      )}
                </div>
              </div>
            </div>
          </div>,
          document.body,
        )}

      <DangerConfirmModal
        open={Boolean(confirmClearOpsCtx) && identityVerified}
        title="清空近期操作审计记录"
        description="将清空本地 SQLite 中保存的 Web / API / TG 操作审计流水，不影响已下载文件或任务队列。"
        confirmLabel="确认清空记录"
        tone="warning"
        loading={clearingOps}
        onConfirm={executeClearOps}
        onCancel={invalidateClearOpsConfirm}
      />

      <DangerConfirmModal
        open={confirmReauth}
        title="重新扫码授权 115 账号"
        description={
          verifiedAccount || isAuthorizedPendingProfile
            ? '当前 115 账号已处于有效授权状态。生成新二维码仅用于切换账号或刷新 Token，未扫码直接关闭不会影响当前会话。'
            : '当前 115 账号身份尚未确认。生成新二维码可用于恢复授权或切换账号，未扫码直接关闭不会影响现有会话。'
        }
        targetLabel={
          verifiedAccount
            ? `${privacyMode ? maskAccount(verifiedAccount.user_name) : verifiedAccount.user_name} (UID: ${
                String(verifiedAccount.user_id ?? '').trim()
                  ? privacyMode
                    ? maskUid(verifiedAccount.user_id)
                    : String(verifiedAccount.user_id).trim()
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
